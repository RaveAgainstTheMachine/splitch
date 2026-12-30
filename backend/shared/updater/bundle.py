"""SHA-256 verification, Windows bundle updater, and detached Windows venv update helpers."""

from __future__ import annotations

import os
import re
import shutil
import sys
from pathlib import Path

import httpx

from backend.router.config import default_data_root
from backend.shared.updater.models import UpdateResult, UpdateStatus

_SAFE_BUNDLE_TAG_RE = re.compile(r"^v\d+\.\d+\.\d+(?:[-+][A-Za-z0-9._-]+)?$")
_MAX_BUNDLE_ZIP_BYTES = 512 * 1024 * 1024
_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")


def verify_sha256_file(path: Path, expected_sha256: str) -> bool:
    """Return True iff `path`'s SHA-256 hex digest matches `expected_sha256` (case-insensitive)."""
    import hashlib

    exp = (expected_sha256 or "").strip().lower()
    if len(exp) != 64:
        return False
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(256 * 1024), b""):
            h.update(chunk)
    return h.hexdigest().lower() == exp


def parse_sha256sums(text: str, filename: str) -> str | None:
    """Extract the 64-hex SHA-256 digest for `filename` from a `SHA256SUMS` file."""
    target = filename.strip().lower()
    for line in (text or "").splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and parts[1].lstrip("*").strip().lower() == target:
            cand = parts[0].strip().lower()
            if len(cand) == 64 and all(c in "0123456789abcdef" for c in cand):
                return cand
    return None


def write_windows_update_helper(
    app_dir: Path,
    caller_pid: int,
    uv_cmd: list[str],
    *,
    helper_path: Path | None = None,
) -> Path:
    """Write a detached PowerShell helper that waits for `caller_pid`, runs `uv sync`, and restarts services.

    Prevents Windows `WinError 5`/`32` failures when updating `.venv` while running inside `.venv\\Scripts\\python.exe`.
    """
    logs_dir = default_data_root() / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    out_path = helper_path or (logs_dir / "update-helper.ps1")

    def _esc(s: str) -> str:
        return s.replace("'", "''")

    uv_args = ", ".join(f"'{_esc(a)}'" for a in uv_cmd[1:])
    py_exe = str(app_dir / ".venv" / "Scripts" / "python.exe")
    script = (
        f"$ErrorActionPreference = 'Continue'\r\n"
        f"try {{ Wait-Process -Id {int(caller_pid)} -Timeout 20 -ErrorAction SilentlyContinue }} catch {{}}\r\n"
        f"Start-Sleep -Milliseconds 500\r\n"
        f"Set-Location '{_esc(str(app_dir))}'\r\n"
        f"& '{_esc(uv_cmd[0])}' @({uv_args})\r\n"
        f"if (Test-Path '{_esc(py_exe)}') {{\r\n"
        f"  & '{_esc(py_exe)}' -c \"from backend.shared.updater import _restart_active_services; _restart_active_services()\"\r\n"
        f"}}\r\n"
    )
    out_path.write_text(script, encoding="utf-8")
    return out_path


def _has_other_venv_python_procs(app_dir: Path) -> bool:
    if sys.platform != "win32":
        return False
    try:
        import psutil
    except ImportError:
        return False
    venv_prefix = os.path.normcase(str((app_dir / ".venv").resolve()))
    me = os.getpid()
    for p in psutil.process_iter(["pid", "exe"]):
        try:
            if p.info.get("pid") == me:
                continue
            pexe = p.info.get("exe") or ""
            if pexe and os.path.normcase(pexe).startswith(venv_prefix):
                return True
        except (psutil.Error, OSError):
            continue
    return False


def _perform_bundle_update(
    resolved: Path,
    status: UpdateStatus,
    result: UpdateResult,
    *,
    release_zip_url: str | None = None,
    sha256sums_url: str | None = None,
) -> UpdateResult:
    """Download, SHA-256-verify, and stage a Windows PyInstaller bundle update (fail closed)."""
    import tempfile

    from backend.shared.archive import safe_extract_archive

    raw_tag = (status.remote_sha or "").strip()
    tag = raw_tag if raw_tag.startswith("v") else f"v{raw_tag}"
    if (
        not raw_tag
        or ".." in raw_tag
        or "/" in raw_tag
        or "\\" in raw_tag
        or not _SAFE_BUNDLE_TAG_RE.fullmatch(tag)
    ):
        result.ok = False
        result.error = f"Bundle update aborted: invalid release tag {raw_tag!r}"
        return result

    data_root_res = default_data_root().resolve()
    stage_dir = (data_root_res / f".bundle-stage-{tag}").resolve()
    if not stage_dir.is_relative_to(data_root_res):
        result.ok = False
        result.error = f"Bundle update aborted: stage directory escapes data root for tag {tag!r}"
        return result

    zip_name = f"splitch-{tag}-win-x64.zip"
    sums_name = "SHA256SUMS-win-x64.txt"
    base_url = f"https://github.com/RaveAgainstTheMachine/splitch/releases/download/{tag}"
    eff_zip_url = release_zip_url or f"{base_url}/{zip_name}"
    eff_sums_url = sha256sums_url or f"{base_url}/{sums_name}"

    with tempfile.TemporaryDirectory(prefix="splitch-bundle-upd-") as tmp_s:
        tmp_dir = Path(tmp_s)
        zip_path = tmp_dir / zip_name
        try:
            with httpx.Client(timeout=120.0, follow_redirects=True) as client:
                rs = client.get(eff_sums_url)
                rs.raise_for_status()
                expected = parse_sha256sums(rs.text, zip_name)
                if not expected:
                    result.ok = False
                    result.error = f"Bundle update aborted: {sums_name} missing digest for {zip_name}"
                    return result
                total_dl = 0
                with client.stream("GET", eff_zip_url) as rz:
                    rz.raise_for_status()
                    with zip_path.open("wb") as fh:
                        for chunk in rz.iter_bytes(chunk_size=256 * 1024):
                            total_dl += len(chunk)
                            if total_dl > _MAX_BUNDLE_ZIP_BYTES:
                                result.ok = False
                                result.error = (
                                    f"Bundle download exceeded {_MAX_BUNDLE_ZIP_BYTES} byte limit"
                                )
                                return result
                            fh.write(chunk)
        except (httpx.HTTPError, OSError) as exc:
            result.ok = False
            result.error = f"Bundle download failed: {exc}"
            return result

        if not verify_sha256_file(zip_path, expected):
            result.ok = False
            result.error = f"Bundle update aborted: SHA-256 mismatch for {zip_name}"
            return result

        shutil.rmtree(stage_dir, ignore_errors=True)
        stage_dir.mkdir(parents=True, exist_ok=True)
        try:
            safe_extract_archive(zip_path, stage_dir)
        except Exception as exc:  # noqa: BLE001 — fail closed on any archive error
            shutil.rmtree(stage_dir, ignore_errors=True)
            result.ok = False
            result.error = f"Bundle extraction failed: {exc}"
            return result

        result.ok = True
        result.updated = True
        result.current_sha = tag
        result.steps.append(f"Verified SHA-256 and staged bundle update {zip_name} -> {stage_dir}")
        return result


def _is_benign_uv_lock_error(err: str) -> bool:
    lo = (err or "").lower()
    return any(
        tok in lo
        for tok in ("access is denied", "winerror 5", "winerror 32", "being used by another process")
    )
