"""Pinned SHA-256 manifest for Splitch-managed runtimes (`uv`, `Node.js`) across OSes.

Mirrors the verified upstream digests embedded in `install.sh` and `install.ps1` so
`splitch doctor`, `get_engine_status()`, and the Settings Update UI share one source of
truth without overwriting system-managed runtimes (Homebrew, pacman, apt, winget).
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Literal

import httpx
from pydantic import BaseModel, Field

from backend.router.config import default_data_root
from backend.shared.archive import safe_extract_archive
from backend.shared.subproc import run_hidden

PINNED_UV_VERSION = "0.13.5"
PINNED_NODE_VERSION = "22.24.0"

EngineChannel = Literal["tested", "latest"]

# CI-verified known-good upstream engine versions (default "tested" channel ceiling).
# Users opting into the "latest" channel pull upstream latest with post-swap smoke checks.
TESTED_ENGINE_VERSIONS: dict[str, str] = {
    "llama.cpp": "b13581",
    "sd.cpp": "master-1281-b76a6c3",
    "strata": "0.1.89",
    "mlx-lm": "0.32.2",
}


def resolve_engine_channel(explicit: str | None = None) -> EngineChannel:
    """Return effective engine update channel (`tested` default, or `latest`)."""
    raw = (explicit or os.getenv("SPLITCH_ENGINE_CHANNEL", "")).strip().lower()
    return "latest" if raw == "latest" else "tested"


def resolve_target_engine_version(
    engine: str,
    *,
    channel: EngineChannel | None = None,
    explicit_version: str = "auto",
) -> str:
    """Resolve target tag/version for an engine given explicit version or update channel."""
    ver = (explicit_version or "").strip()
    if ver and ver != "auto":
        return ver
    eff_channel = resolve_engine_channel(channel)
    if eff_channel == "tested" and engine in TESTED_ENGINE_VERSIONS:
        return TESTED_ENGINE_VERSIONS[engine]
    return "latest"

UV_RELEASES_URL = f"https://github.com/astral-sh/uv/releases/tag/{PINNED_UV_VERSION}"
NODE_RELEASES_URL = f"https://nodejs.org/en/blog/release/v{PINNED_NODE_VERSION}"

PINNED_UV_SHA256: dict[str, str] = {
    "uv-x86_64-unknown-linux-gnu.tar.gz": "f68d291c75783122dad58ab77def0e13f3233f358731db5d6d7e8715603b928f",
    "uv-aarch64-unknown-linux-gnu.tar.gz": "4bb69cf95ed13f23713bb7bc09f241896ea0c75b7c557e615a20604b82f9c403",
    "uv-x86_64-apple-darwin.tar.gz": "b0f52b0e3945b4107d89024ea38e625683011fbfc05a0d98f9fa2d6dcee28c66",
    "uv-aarch64-apple-darwin.tar.gz": "743f85035a1996ecb350659e01cd9faea9709829be09b1b4b03c73eaf3c9cd73",
    "uv-x86_64-pc-windows-msvc.zip": "a38b8d1902b7cfbc76b423ba1bb456f623f42064cdc72628b6075b89afd1019a",
    "uv-aarch64-pc-windows-msvc.zip": "09f47edf90726084a70f9426f6e3ca4f46e9bf7cbf23b1716ec64d60b055fae3",
}

PINNED_NODE_SHA256: dict[str, str] = {
    "node-v22.24.0-linux-x64.tar.xz": "d97f6cf3dcda8aac8401ffc168b0e6b6debb387a10816752e40e4bc88de33fa2",
    "node-v22.24.0-linux-arm64.tar.xz": "2c80687029b236cb3db838be270e061391b6cee0bf32ac9aa303a3f15c405152",
    "node-v22.24.0-darwin-x64.tar.gz": "c31d8e8e0312aa534472f9bbc08745cc00df11ec32038a29a52c34a486478741",
    "node-v22.24.0-darwin-arm64.tar.gz": "3c50870c74752340f1413be9b5005f1b1d71dbbe8e1a890a9425568614a75b5b",
    "node-v22.24.0-win-x64.zip": "4263b6f719b291ceec663d4416100e745429f3981e76eb97d362409e635e3366",
    "node-v22.24.0-win-arm64.zip": "05f458a6f16a9f035b1ee8e007416892b081fc3e3ce89f8f60feba99a8efae61",
}

_SEMVER_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)")


class ComponentUpdateInfo(BaseModel):
    id: str
    name: str
    kind: Literal["engine", "runtime"]
    current_version: str = ""
    latest_version: str = ""
    update_available: bool = False
    managed: bool = False
    release_url: str = ""


def _parse_semver_tuple(raw: str) -> tuple[int, int, int] | None:
    m = _SEMVER_RE.search(raw or "")
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


def is_semver_older(current: str, target: str) -> bool:
    cur = _parse_semver_tuple(current)
    tgt = _parse_semver_tuple(target)
    if cur is None or tgt is None:
        return False
    return cur < tgt


def _probe_binary_version(path: Path) -> str:
    if not path.is_file():
        return ""
    try:
        proc = run_hidden(
            [str(path), "--version"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        out = (proc.stdout or proc.stderr or "").strip()
        m = _SEMVER_RE.search(out)
        return m.group(0) if m else out.splitlines()[0][:40] if out else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _managed_uv_candidates() -> list[Path]:
    data_root = default_data_root()
    exe = "uv.exe" if sys.platform == "win32" else "uv"
    cands = [data_root / "bin" / exe]
    if sys.platform != "win32":
        cands.append(Path.home() / ".local" / "bin" / exe)
    else:
        local_app = os.environ.get("LOCALAPPDATA", "")
        if local_app:
            cands.append(Path(local_app) / "Splitch" / "bin" / exe)
    return cands


def _managed_node_candidates() -> list[Path]:
    data_root = default_data_root()
    if sys.platform == "win32":
        return [data_root / "node" / "node.exe"]
    return [data_root / "node" / "bin" / "node"]


def detect_managed_runtimes() -> list[ComponentUpdateInfo]:
    """Return update info for Splitch-managed `uv` and `Node.js` installations."""
    out: list[ComponentUpdateInfo] = []

    uv_path = next((p for p in _managed_uv_candidates() if p.is_file()), None)
    if uv_path is not None:
        uv_ver = _probe_binary_version(uv_path)
        out.append(
            ComponentUpdateInfo(
                id="uv",
                name="uv",
                kind="runtime",
                current_version=uv_ver,
                latest_version=PINNED_UV_VERSION,
                update_available=is_semver_older(uv_ver, PINNED_UV_VERSION),
                managed=True,
                release_url=UV_RELEASES_URL,
            )
        )

    node_path = next((p for p in _managed_node_candidates() if p.is_file()), None)
    if node_path is not None:
        node_ver = _probe_binary_version(node_path)
        out.append(
            ComponentUpdateInfo(
                id="node",
                name="Node.js",
                kind="runtime",
                current_version=node_ver,
                latest_version=PINNED_NODE_VERSION,
                update_available=is_semver_older(node_ver, PINNED_NODE_VERSION),
                managed=True,
                release_url=NODE_RELEASES_URL,
            )
        )

    return out


class RuntimeUpdateResult(BaseModel):
    id: Literal["uv", "node"]
    name: str
    ok: bool = True
    action: Literal["skip", "update", "error"] = "skip"
    updated: bool = False
    previous_version: str = ""
    current_version: str = ""
    target_version: str = ""
    install_path: str = ""
    steps: list[str] = Field(default_factory=list)
    error: str | None = None


def _runtime_os_arch() -> tuple[str, str]:
    if sys.platform == "win32":
        os_key = "windows"
    elif sys.platform == "darwin":
        os_key = "darwin"
    elif sys.platform.startswith("linux"):
        os_key = "linux"
    else:
        os_key = sys.platform

    raw_arch = platform.machine().lower()
    if raw_arch in ("arm64", "aarch64"):
        arch_key = "arm64"
    elif raw_arch in ("x86_64", "amd64", "x64"):
        arch_key = "x64"
    else:
        arch_key = raw_arch
    return os_key, arch_key


def select_uv_archive(os_key: str | None = None, arch_key: str | None = None) -> tuple[str, str, str]:
    """Return ``(archive_name, download_url, expected_sha256)`` for pinned ``uv``."""
    cur_os, cur_arch = _runtime_os_arch()
    os_name = os_key or cur_os
    arch = arch_key or cur_arch
    table: dict[tuple[str, str], str] = {
        ("linux", "x64"): "uv-x86_64-unknown-linux-gnu.tar.gz",
        ("linux", "arm64"): "uv-aarch64-unknown-linux-gnu.tar.gz",
        ("darwin", "x64"): "uv-x86_64-apple-darwin.tar.gz",
        ("darwin", "arm64"): "uv-aarch64-apple-darwin.tar.gz",
        ("windows", "x64"): "uv-x86_64-pc-windows-msvc.zip",
        ("windows", "arm64"): "uv-aarch64-pc-windows-msvc.zip",
    }
    archive = table.get((os_name, arch))
    if not archive:
        raise ValueError(f"Unsupported platform for managed uv update: {os_name}/{arch}")
    expected_sha = PINNED_UV_SHA256.get(archive, "")
    if not expected_sha:
        raise ValueError(f"No pinned SHA-256 digest found for {archive}")
    url = f"https://github.com/astral-sh/uv/releases/download/{PINNED_UV_VERSION}/{archive}"
    return archive, url, expected_sha


def select_node_archive(os_key: str | None = None, arch_key: str | None = None) -> tuple[str, str, str]:
    """Return ``(archive_name, download_url, expected_sha256)`` for pinned ``Node.js``."""
    cur_os, cur_arch = _runtime_os_arch()
    os_name = os_key or cur_os
    arch = arch_key or cur_arch
    table: dict[tuple[str, str], str] = {
        ("linux", "x64"): f"node-v{PINNED_NODE_VERSION}-linux-x64.tar.xz",
        ("linux", "arm64"): f"node-v{PINNED_NODE_VERSION}-linux-arm64.tar.xz",
        ("darwin", "x64"): f"node-v{PINNED_NODE_VERSION}-darwin-x64.tar.gz",
        ("darwin", "arm64"): f"node-v{PINNED_NODE_VERSION}-darwin-arm64.tar.gz",
        ("windows", "x64"): f"node-v{PINNED_NODE_VERSION}-win-x64.zip",
        ("windows", "arm64"): f"node-v{PINNED_NODE_VERSION}-win-arm64.zip",
    }
    archive = table.get((os_name, arch))
    if not archive:
        raise ValueError(f"Unsupported platform for managed Node.js update: {os_name}/{arch}")
    expected_sha = PINNED_NODE_SHA256.get(archive, "")
    if not expected_sha:
        raise ValueError(f"No pinned SHA-256 digest found for {archive}")
    url = f"https://nodejs.org/dist/v{PINNED_NODE_VERSION}/{archive}"
    return archive, url, expected_sha


def _download_verified_archive(url: str, dest: Path, expected_sha256: str) -> None:
    hasher = hashlib.sha256()
    with (
        httpx.stream(
            "GET",
            url,
            follow_redirects=True,
            timeout=httpx.Timeout(120.0, connect=15.0),
            headers={"User-Agent": "splitch-updater"},
        ) as resp,
        dest.open("wb") as fh,
    ):
        resp.raise_for_status()
        for chunk in resp.iter_bytes(chunk_size=65536):
            if chunk:
                hasher.update(chunk)
                fh.write(chunk)
    actual = hasher.hexdigest().lower()
    if actual != expected_sha256.lower():
        with contextlib.suppress(OSError):
            dest.unlink(missing_ok=True)
        raise ValueError(
            f"SHA-256 mismatch for {dest.name}: expected {expected_sha256}, got {actual}"
        )


def _atomic_replace_binary(src: Path, dest: Path) -> None:
    """Replace ``dest`` with ``src`` safely on Linux, macOS, and Windows (even if locked)."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    staged = dest.parent / f".{dest.name}.new"
    backup = dest.parent / f".{dest.name}.old"
    with contextlib.suppress(OSError):
        staged.unlink(missing_ok=True)
    shutil.copy2(src, staged)
    if sys.platform != "win32":
        staged.chmod(staged.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        os.replace(staged, dest)
        return

    with contextlib.suppress(OSError):
        backup.unlink(missing_ok=True)
    moved_old = False
    try:
        if dest.exists():
            os.replace(dest, backup)
            moved_old = True
        os.replace(staged, dest)
    except OSError:
        if moved_old and backup.exists() and not dest.exists():
            with contextlib.suppress(OSError):
                os.replace(backup, dest)
        with contextlib.suppress(OSError):
            staged.unlink(missing_ok=True)
        raise
    with contextlib.suppress(OSError):
        backup.unlink(missing_ok=True)


def _find_extracted_file(root: Path, filename: str) -> Path | None:
    target_lower = filename.lower()
    for p in root.rglob("*"):
        if p.is_file() and p.name.lower() == target_lower:
            return p
    return None


def update_managed_runtime(
    target: Literal["uv", "node"],
    *,
    force: bool = False,
) -> RuntimeUpdateResult:
    """Update a Splitch-managed ``uv`` or ``Node.js`` runtime in-place with SHA-256 verification.

    Never modifies system-managed installations (Homebrew, apt, pacman, winget).
    """
    if target == "uv":
        name = "uv"
        pinned_ver = PINNED_UV_VERSION
        existing = next((p for p in _managed_uv_candidates() if p.is_file()), None)
    else:
        name = "Node.js"
        pinned_ver = PINNED_NODE_VERSION
        existing = next((p for p in _managed_node_candidates() if p.is_file()), None)

    if existing is None:
        return RuntimeUpdateResult(
            id=target,
            name=name,
            ok=True,
            action="skip",
            target_version=pinned_ver,
            steps=[f"Skipped {name} update (no Splitch-managed {name} installation found)"],
        )

    current_ver = _probe_binary_version(existing)
    if not force and not is_semver_older(current_ver, pinned_ver):
        return RuntimeUpdateResult(
            id=target,
            name=name,
            ok=True,
            action="skip",
            previous_version=current_ver,
            current_version=current_ver,
            target_version=pinned_ver,
            install_path=str(existing),
            steps=[f"Managed {name} already up to date ({current_ver or pinned_ver})"],
        )

    try:
        if target == "uv":
            archive_name, url, expected_sha = select_uv_archive()
        else:
            archive_name, url, expected_sha = select_node_archive()

        with tempfile.TemporaryDirectory(prefix=f"splitch-{target}-upd-") as td:
            td_path = Path(td)
            archive_path = td_path / archive_name
            extract_dir = td_path / "extract"
            extract_dir.mkdir(parents=True, exist_ok=True)

            _download_verified_archive(url, archive_path, expected_sha)
            safe_extract_archive(archive_path, extract_dir)

            if target == "uv":
                uv_exe = "uv.exe" if sys.platform == "win32" else "uv"
                uvx_exe = "uvx.exe" if sys.platform == "win32" else "uvx"
                extracted_uv = _find_extracted_file(extract_dir, uv_exe)
                if extracted_uv is None:
                    raise RuntimeError(f"Archive {archive_name} did not contain {uv_exe}")
                _atomic_replace_binary(extracted_uv, existing)
                extracted_uvx = _find_extracted_file(extract_dir, uvx_exe)
                if extracted_uvx is not None:
                    _atomic_replace_binary(extracted_uvx, existing.parent / uvx_exe)
            else:
                node_root = existing.parent if sys.platform == "win32" else existing.parent.parent
                top_entries = [p for p in extract_dir.iterdir() if p.is_dir()]
                src_root = top_entries[0] if len(top_entries) == 1 else extract_dir
                expected_rel = Path("node.exe") if sys.platform == "win32" else Path("bin") / "node"
                if not (src_root / expected_rel).is_file():
                    raise RuntimeError(f"Archive {archive_name} did not contain {expected_rel}")
                staging_dir = node_root.parent / ".node.new"
                backup_dir = node_root.parent / ".node.old"
                if staging_dir.exists():
                    shutil.rmtree(staging_dir, ignore_errors=True)
                if backup_dir.exists():
                    shutil.rmtree(backup_dir, ignore_errors=True)
                shutil.copytree(src_root, staging_dir, symlinks=True)
                moved_old = False
                try:
                    if node_root.exists():
                        os.replace(node_root, backup_dir)
                        moved_old = True
                    os.replace(staging_dir, node_root)
                except OSError:
                    if moved_old and backup_dir.exists() and not node_root.exists():
                        with contextlib.suppress(OSError):
                            os.replace(backup_dir, node_root)
                    shutil.rmtree(staging_dir, ignore_errors=True)
                    raise
                shutil.rmtree(backup_dir, ignore_errors=True)

        new_ver = _probe_binary_version(existing) or pinned_ver
        return RuntimeUpdateResult(
            id=target,
            name=name,
            ok=True,
            action="update",
            updated=True,
            previous_version=current_ver,
            current_version=new_ver,
            target_version=pinned_ver,
            install_path=str(existing),
            steps=[
                f"Updated managed {name}: {current_ver or 'unknown'} -> {new_ver} ({existing})"
            ],
        )
    except (httpx.HTTPError, OSError, RuntimeError, ValueError) as exc:
        return RuntimeUpdateResult(
            id=target,
            name=name,
            ok=False,
            action="error",
            updated=False,
            previous_version=current_ver,
            current_version=current_ver,
            target_version=pinned_ver,
            install_path=str(existing),
            steps=[f"Failed to update managed {name}: {exc}"],
            error=str(exc),
        )


def update_managed_runtimes(*, force: bool = False) -> list[RuntimeUpdateResult]:
    """Update all detected Splitch-managed runtimes (``uv``, ``Node.js``) to their pinned versions."""
    return [
        update_managed_runtime("uv", force=force),
        update_managed_runtime("node", force=force),
    ]
