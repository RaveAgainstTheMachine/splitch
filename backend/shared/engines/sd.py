"""stable-diffusion.cpp release resolution, asset selection, smoke verification, and archive install."""

from __future__ import annotations

import os
import shutil
import stat
import sys
import tarfile
import tempfile
import time
import zipfile
from pathlib import Path

import httpx

from backend.router.config import default_data_root
from backend.shared.archive import safe_extract_archive
from backend.shared.engines.common import (
    _engine_lib_env,
    _find_binary_in_dir,
    _managed_sd_dir,
    _norm_arch,
    _norm_os,
    _reset_windows_dir_acls,
    _run_cmd,
    _stop_windows_managed_engine_procs,
    _write_named_shim,
    read_sd_engine_meta,
    sha256_file,
    write_sd_engine_meta,
)
from backend.shared.engines.models import (
    _LOADER_ERROR_MARKERS,
    SD_RELEASES_API,
    EngineActionResult,
)


def smoke_check_sd_binary(binary: Path) -> tuple[bool, str]:
    """Verify swapped ``sd-server``/``sd-cli`` launches cleanly without missing shared libraries."""
    env = _engine_lib_env(binary)
    rc, out, err = _run_cmd([str(binary), "--help"], timeout=10.0, env=env)
    combined = f"{out}\n{err}".strip()
    if rc != 0 or any(m in combined.lower() for m in _LOADER_ERROR_MARKERS):
        return False, f"{binary.name} --help exited {rc}: {combined[:240]}"
    return True, ""


def select_sd_assets(
    assets: list[dict],
    *,
    os_name: str,
    arch: str,
    backend: str,
) -> tuple[dict | None, dict | None]:
    """Choose `(sd_asset, cudart_asset)` from `leejet/stable-diffusion.cpp` GitHub releases."""
    os_key = _norm_os(os_name)
    arch_key = _norm_arch(arch)
    arch_tokens = ("x86_64", "x64") if arch_key == "x64" else ("arm64", "aarch64")
    os_tokens = {
        "macos": ("darwin", "macos"),
        "linux": ("linux", "ubuntu"),
        "win": ("win",),
    }[os_key]

    def _is_main(name: str) -> bool:
        lo = name.lower()
        if not lo.startswith("sd-") or not lo.endswith((".zip", ".tar.gz")):
            return False
        if "-bin-" not in lo:
            return False
        if not any(tok in lo for tok in os_tokens):
            return False
        return any(tok in lo for tok in arch_tokens)

    mains = [a for a in assets if _is_main(str(a.get("name", "")))]
    if not mains:
        return None, None

    cudarts = [
        a
        for a in assets
        if str(a.get("name", "")).lower().startswith("cudart-sd-")
        and any(tok in str(a.get("name", "")).lower() for tok in os_tokens)
        and any(tok in str(a.get("name", "")).lower() for tok in arch_tokens)
    ]

    def _pick_token(token: str) -> dict | None:
        hits = [a for a in mains if token in str(a["name"]).lower()]
        return hits[0] if hits else None

    def _pick_cpu() -> dict | None:
        gpu_markers = ("-cuda", "-rocm", "-vulkan", "-sycl", "-opencl")
        plain = [a for a in mains if not any(g in str(a["name"]).lower() for g in gpu_markers)]
        if plain:
            return plain[0]
        return _pick_token("-cpu")

    if os_key == "macos":
        return mains[0], None
    if backend == "cuda":
        cu = _pick_token("-cuda")
        if cu:
            return cu, (cudarts[0] if cudarts else None)
        # Linux prebuilts ship Vulkan (full NVIDIA GPU acceleration) when no Linux CUDA zip exists
        return _pick_token("-vulkan") or _pick_cpu() or mains[0], None
    if backend == "rocm":
        return _pick_token("-rocm") or _pick_token("-hip") or _pick_token("-vulkan") or _pick_cpu(), None
    if backend == "sycl":
        return _pick_token("-sycl") or _pick_token("-vulkan") or _pick_cpu(), None
    if backend == "vulkan":
        return _pick_token("-vulkan") or _pick_cpu(), None
    return _pick_cpu() or mains[0], None


def fetch_latest_sd_release(version: str = "latest") -> tuple[str, list[dict]]:
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "splitch-updater"}
    gh_tok = os.getenv("GITHUB_TOKEN", "").strip()
    if gh_tok:
        headers["Authorization"] = f"Bearer {gh_tok}"

    with httpx.Client(timeout=15.0, headers=headers, follow_redirects=True) as client:
        if version and version != "latest":
            r = client.get(f"{SD_RELEASES_API}/tags/{version}")
            r.raise_for_status()
            rel = r.json()
            return str(rel["tag_name"]), list(rel.get("assets") or [])
        r = client.get(SD_RELEASES_API, params={"per_page": 10})
        r.raise_for_status()
        for rel in r.json():
            assets = list(rel.get("assets") or [])
            if any(str(a.get("name", "")).startswith("sd-") and "-bin-" in str(a.get("name", "")) for a in assets):
                return str(rel["tag_name"]), assets
        raise RuntimeError("No prebuilt stable-diffusion.cpp release found on GitHub")


def install_sd_from_archives(
    *,
    tag: str,
    main_archive: Path,
    cudart_archive: Path | None = None,
    backend: str = "cpu",
    bin_dir: Path | None = None,
    source_url: str = "",
    platform_str: str = "",
    asset_sha256: str = "",
    verified_upstream_digest: bool = False,
) -> EngineActionResult:
    """Install/replace Splitch's managed stable-diffusion.cpp directory atomically."""
    managed_dir = _managed_sd_dir()
    managed_dir.parent.mkdir(parents=True, exist_ok=True)
    prev_meta = read_sd_engine_meta()
    prev_tag = str(prev_meta.get("tag") or "")

    staging = Path(tempfile.mkdtemp(prefix=".sd-staging-", dir=managed_dir.parent))
    backup: Path | None = None
    try:
        safe_extract_archive(main_archive, staging)
        if cudart_archive is not None:
            safe_extract_archive(cudart_archive, staging)

        srv_bin = _find_binary_in_dir(staging, ("sd-server", "sd-server.exe"))
        cli_bin = _find_binary_in_dir(staging, ("sd-cli", "sd-cli.exe", "sd", "sd.exe"))
        primary = srv_bin or cli_bin
        if not primary:
            raise RuntimeError(f"No sd-server or sd-cli binary found inside {main_archive.name}")
        for b in (srv_bin, cli_bin):
            if b and sys.platform != "win32":
                b.chmod(b.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

        if cudart_archive is not None:
            for lib in staging.rglob("*"):
                if lib.is_file() and (
                    ".so" in lib.name or lib.name.lower().endswith((".dll", ".dylib"))
                ):
                    dst = primary.parent / lib.name
                    if not dst.exists():
                        shutil.copy2(lib, dst)

        rel_srv = srv_bin.relative_to(staging) if srv_bin else None
        rel_cli = cli_bin.relative_to(staging) if cli_bin else None
        if managed_dir.exists():
            if sys.platform == "win32":
                _stop_windows_managed_engine_procs(("sd-server.exe", "sd-cli.exe"), managed_dir)
            backup = managed_dir.parent / f".sd-backup-{int(time.time())}"
            if backup.exists():
                shutil.rmtree(backup, ignore_errors=True)
            managed_dir.rename(backup)
        staging.rename(managed_dir)
        _reset_windows_dir_acls(managed_dir)

        final_srv = (managed_dir / rel_srv) if rel_srv else None
        final_cli = (managed_dir / rel_cli) if rel_cli else None
        final_primary = final_srv or final_cli
        assert final_primary is not None
        smoke_ok, smoke_err = smoke_check_sd_binary(final_primary)
        if not smoke_ok:
            shutil.rmtree(managed_dir, ignore_errors=True)
            rolled_back_note = ""
            if backup and backup.exists():
                backup.rename(managed_dir)
                rolled_back_note = f" (rolled back to {prev_tag or 'previous build'})"
            raise RuntimeError(f"Post-swap smoke check failed{rolled_back_note}: {smoke_err}")

        if backup and backup.exists():
            shutil.rmtree(backup, ignore_errors=True)

        target_bin_dir = bin_dir or (
            default_data_root() / "bin"
            if sys.platform == "win32"
            else Path.home() / ".local" / "bin"
        )
        shims: list[str] = []
        primary_shim = ""
        if final_srv:
            s = _write_named_shim(target_bin_dir, "sd-server", final_srv)
            primary_shim = str(s)
            shims.append(str(s))
        if final_cli:
            s = _write_named_shim(target_bin_dir, "sd-cli", final_cli)
            if not primary_shim:
                primary_shim = str(s)
            shims.append(str(s))

        now = time.time()
        write_sd_engine_meta(
            {
                "engine": "sd.cpp",
                "tag": tag,
                "backend": backend,
                "asset": main_archive.name,
                "cudart_asset": cudart_archive.name if cudart_archive else None,
                "binary_path": str(final_primary),
                "binary_sha256": sha256_file(final_primary),
                "source_url": source_url,
                "platform": platform_str or f"{_norm_os()}/{_norm_arch()}",
                "asset_sha256": asset_sha256,
                "verified_upstream_digest": bool(verified_upstream_digest),
                "shim_path": primary_shim,
                "installed_at": prev_meta.get("installed_at", now),
                "updated_at": now,
            }
        )
        return EngineActionResult(
            ok=True,
            engine="sd.cpp",
            action="update" if prev_tag else "install",
            previous_tag=prev_tag,
            current_tag=tag,
            backend=backend,
            binary_path=str(final_primary),
            shim_path=primary_shim,
            steps=[
                f"Extracted {main_archive.name}"
                + (f" + {cudart_archive.name}" if cudart_archive else ""),
                f"Installed managed stable-diffusion.cpp ({tag}, {backend}) -> {final_primary}",
                f"Installed CLI shim(s) -> {', '.join(shims)}",
            ],
        )
    except (OSError, RuntimeError, ValueError, tarfile.TarError, zipfile.BadZipFile) as exc:
        if backup and backup.exists() and not managed_dir.exists():
            backup.rename(managed_dir)
        shutil.rmtree(staging, ignore_errors=True)
        return EngineActionResult(
            ok=False,
            engine="sd.cpp",
            action="update" if prev_tag else "install",
            previous_tag=prev_tag,
            backend=backend,
            error=str(exc),
        )
