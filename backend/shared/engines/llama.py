"""llama.cpp release resolution, asset selection, smoke verification, and atomic archive install."""

from __future__ import annotations

import os
import re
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
    _managed_llama_dir,
    _norm_arch,
    _norm_os,
    _parse_ver_tuple,
    _reset_windows_dir_acls,
    _run_cmd,
    _stop_windows_managed_engine_procs,
    read_engine_meta,
    sha256_file,
    write_engine_meta,
)
from backend.shared.engines.models import (
    _LOADER_ERROR_MARKERS,
    LLAMA_RELEASES_API,
    LLAMA_REQUIRED_FLAGS,
    EngineActionResult,
)


def select_llama_assets(
    assets: list[dict],
    *,
    os_name: str,
    arch: str,
    backend: str,
    cuda_version: str | None = None,
) -> tuple[dict | None, dict | None]:
    """
    Choose the best `(llama_asset, cudart_asset)` pair from a `ggml-org/llama.cpp` release.
    Returns `(None, None)` if no compatible prebuilt binary exists.
    """
    os_key = _norm_os(os_name)
    arch_key = _norm_arch(arch)
    ext = ".zip" if os_key == "win" else ".tar.gz"

    os_tokens = {
        "macos": ("-macos-",),
        "linux": ("-ubuntu-", "-linux-"),
        "win": ("-win-",),
    }[os_key]

    def _is_main_candidate(name: str) -> bool:
        lo = name.lower()
        if not lo.startswith("llama-") or not lo.endswith(ext):
            return False
        if "-bin-" not in lo or "android" in lo or "snapdragon" in lo:
            return False
        if not any(tok in lo for tok in os_tokens):
            return False
        return f"-{arch_key}{ext}" in lo

    mains = [a for a in assets if _is_main_candidate(str(a.get("name", "")))]
    if not mains:
        return None, None

    cudarts = [
        a
        for a in assets
        if str(a.get("name", "")).lower().startswith("cudart-")
        and str(a.get("name", "")).lower().endswith(ext)
        and any(tok in str(a.get("name", "")).lower() for tok in os_tokens)
        and f"-{arch_key}{ext}" in str(a.get("name", "")).lower()
    ]

    def _extract_cuda_ver(name: str) -> tuple[int, ...]:
        m = re.search(r"cuda-(\d+(?:\.\d+)?)", name.lower())
        return _parse_ver_tuple(m.group(1)) if m else (0,)

    def _pick_cuda() -> tuple[dict | None, dict | None]:
        cuda_mains = [a for a in mains if "-cuda-" in str(a["name"]).lower()]
        if not cuda_mains:
            return None, None
        target_v = _parse_ver_tuple(cuda_version) if cuda_version else None
        if target_v:
            compatible = [a for a in cuda_mains if _extract_cuda_ver(a["name"]) <= target_v]
            chosen = (
                max(compatible, key=lambda a: _extract_cuda_ver(a["name"]))
                if compatible
                else min(cuda_mains, key=lambda a: _extract_cuda_ver(a["name"]))
            )
        else:
            chosen = max(cuda_mains, key=lambda a: _extract_cuda_ver(a["name"]))
        chosen_ver = _extract_cuda_ver(chosen["name"])
        matching_rt = next(
            (c for c in cudarts if _extract_cuda_ver(c["name"]) == chosen_ver),
            cudarts[0] if cudarts else None,
        )
        return chosen, matching_rt

    def _pick_token(token: str) -> dict | None:
        hits = [a for a in mains if token in str(a["name"]).lower()]
        return hits[0] if hits else None

    def _pick_cpu() -> dict | None:
        gpu_markers = ("-cuda-", "-rocm-", "-hip-", "-vulkan-", "-sycl-", "-openvino-", "-opencl-", "-zdnn-")
        plain = [a for a in mains if not any(g in str(a["name"]).lower() for g in gpu_markers)]
        if plain:
            return plain[0]
        return _pick_token("-cpu-")

    if os_key == "macos":
        return mains[0], None

    if backend == "cuda":
        main, rt = _pick_cuda()
        if main:
            return main, rt
        return _pick_token("-vulkan-") or _pick_cpu(), None

    if backend == "rocm":
        return _pick_token("-rocm-") or _pick_token("-hip-") or _pick_token("-vulkan-") or _pick_cpu(), None

    if backend == "sycl":
        return _pick_token("-sycl-") or _pick_token("-vulkan-") or _pick_cpu(), None

    if backend == "vulkan":
        return _pick_token("-vulkan-") or _pick_cpu(), None

    return _pick_cpu() or mains[0], None


def fetch_latest_llama_release(version: str = "latest") -> tuple[str, list[dict]]:
    """Fetch release `(tag_name, assets)` from `ggml-org/llama.cpp` GitHub API."""
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "splitch-updater"}
    gh_tok = os.getenv("GITHUB_TOKEN", "").strip()
    if gh_tok:
        headers["Authorization"] = f"Bearer {gh_tok}"

    with httpx.Client(timeout=15.0, headers=headers, follow_redirects=True) as client:
        if version and version != "latest":
            r = client.get(f"{LLAMA_RELEASES_API}/tags/{version}")
            r.raise_for_status()
            rel = r.json()
            return str(rel["tag_name"]), list(rel.get("assets") or [])

        r = client.get(LLAMA_RELEASES_API, params={"per_page": 10})
        r.raise_for_status()
        for rel in r.json():
            assets = list(rel.get("assets") or [])
            if any(str(a.get("name", "")).startswith("llama-") and "-bin-" in str(a.get("name", "")) for a in assets):
                return str(rel["tag_name"]), assets
        raise RuntimeError("No prebuilt llama.cpp binary release found in recent GitHub releases")


def smoke_check_llama_binary(binary: Path) -> tuple[bool, str]:
    """Verify swapped ``llama-server`` executes cleanly and retains managed CLI flags."""
    env = _engine_lib_env(binary)
    rc_v, out_v, err_v = _run_cmd([str(binary), "--version"], timeout=10.0, env=env)
    combined_v = f"{out_v}\n{err_v}".strip()
    if rc_v != 0 or any(m in combined_v.lower() for m in _LOADER_ERROR_MARKERS):
        return False, f"llama-server --version exited {rc_v}: {combined_v[:240]}"

    rc_h, out_h, err_h = _run_cmd([str(binary), "--help"], timeout=10.0, env=env)
    combined_h = f"{out_h}\n{err_h}"
    if rc_h != 0 or any(m in combined_h.lower() for m in _LOADER_ERROR_MARKERS):
        return False, f"llama-server --help exited {rc_h}: {combined_h.strip()[:240]}"

    # When help output is a real llama-server CLI reference, assert all managed flags still exist.
    if "--host" in combined_h or "--port" in combined_h or "usage:" in combined_h.lower():
        missing = [flag for flag in LLAMA_REQUIRED_FLAGS if flag not in combined_h]
        if missing:
            return (
                False,
                f"Breaking upstream CLI change: llama-server --help missing required flag(s): {', '.join(missing)}",
            )
    return True, ""


def _write_llama_shim(bin_dir: Path, binary_path: Path) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    lib_dir = binary_path.parent
    if sys.platform == "win32":
        shim = bin_dir / "llama-server.cmd"
        shim.write_text(
            f'@echo off\r\nset "PATH={lib_dir};%PATH%"\r\n"{binary_path}" %*\r\n',
            encoding="utf-8",
        )
        return shim

    shim = bin_dir / "llama-server"
    lib_var = "DYLD_LIBRARY_PATH" if sys.platform == "darwin" else "LD_LIBRARY_PATH"
    shim.write_text(
        "#!/usr/bin/env sh\n"
        f'export {lib_var}="{lib_dir}:${{{lib_var}:-}}"\n'
        f'exec "{binary_path}" "$@"\n',
        encoding="utf-8",
    )
    shim.chmod(shim.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return shim


def install_llama_from_archives(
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
    """Install/replace Splitch's managed llama.cpp directory atomically from local archives."""
    managed_dir = _managed_llama_dir()
    managed_dir.parent.mkdir(parents=True, exist_ok=True)
    prev_meta = read_engine_meta()
    prev_tag = str(prev_meta.get("tag") or "")

    staging = Path(tempfile.mkdtemp(prefix=".llama-staging-", dir=managed_dir.parent))
    backup: Path | None = None
    try:
        safe_extract_archive(main_archive, staging)
        if cudart_archive is not None:
            safe_extract_archive(cudart_archive, staging)

        bin_in_stage = _find_binary_in_dir(staging, ("llama-server", "llama-server.exe"))
        if not bin_in_stage:
            raise RuntimeError(f"No llama-server binary found inside {main_archive.name}")
        if sys.platform != "win32":
            bin_in_stage.chmod(bin_in_stage.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

        # If cudart libs unpacked into a sibling/root dir, copy them beside llama-server so rpath/LD_LIBRARY_PATH finds them
        if cudart_archive is not None:
            for lib in staging.rglob("*"):
                if lib.is_file() and (
                    ".so" in lib.name or lib.name.lower().endswith((".dll", ".dylib"))
                ):
                    dst = bin_in_stage.parent / lib.name
                    if not dst.exists():
                        shutil.copy2(lib, dst)

        rel_bin = bin_in_stage.relative_to(staging)
        # On macOS, stabilize the binary path under `<managed_dir>/current/`
        # so TCC Removable Volumes permissions persist across `bNNNNN` engine updates.
        if sys.platform == "darwin":
            cur_dir = staging / "current"
            if len(rel_bin.parts) == 1:
                # Flat archive layout: move all unpacked files/libs into staging/current/
                cur_dir.mkdir(parents=True, exist_ok=True)
                for item in list(staging.iterdir()):
                    if item == cur_dir:
                        continue
                    item.rename(cur_dir / item.name)
                rel_bin = Path("current") / bin_in_stage.name
            elif rel_bin.parts[0] != "current":
                # Versioned folder layout (e.g. llama-b10001/build/bin/llama-server):
                # rename top-level folder so sibling lib/*.dylib remain intact.
                top_dir = staging / rel_bin.parts[0]
                top_dir.rename(cur_dir)
                rel_bin = Path("current").joinpath(*rel_bin.parts[1:])
        if managed_dir.exists():
            if sys.platform == "win32":
                _stop_windows_managed_engine_procs(("llama-server.exe",), managed_dir)
            backup = managed_dir.parent / f".llama-backup-{int(time.time())}"
            if backup.exists():
                shutil.rmtree(backup, ignore_errors=True)
            managed_dir.rename(backup)
        staging.rename(managed_dir)
        _reset_windows_dir_acls(managed_dir)

        final_bin = managed_dir / rel_bin
        smoke_ok, smoke_err = smoke_check_llama_binary(final_bin)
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
        shim = _write_llama_shim(target_bin_dir, final_bin)

        now = time.time()
        write_engine_meta(
            {
                "engine": "llama.cpp",
                "tag": tag,
                "backend": backend,
                "asset": main_archive.name,
                "cudart_asset": cudart_archive.name if cudart_archive else None,
                "binary_path": str(final_bin),
                "binary_sha256": sha256_file(final_bin),
                "source_url": source_url,
                "platform": platform_str or f"{_norm_os()}/{_norm_arch()}",
                "asset_sha256": asset_sha256,
                "verified_upstream_digest": bool(verified_upstream_digest),
                "shim_path": str(shim),
                "installed_at": prev_meta.get("installed_at", now),
                "updated_at": now,
            }
        )
        return EngineActionResult(
            ok=True,
            engine="llama.cpp",
            action="update" if prev_tag else "install",
            previous_tag=prev_tag,
            current_tag=tag,
            backend=backend,
            binary_path=str(final_bin),
            shim_path=str(shim),
            steps=[
                f"Extracted {main_archive.name}"
                + (f" + {cudart_archive.name}" if cudart_archive else ""),
                f"Installed managed llama-server ({tag}, {backend}) -> {final_bin}",
                f"Installed CLI shim -> {shim}",
            ],
        )
    except (OSError, RuntimeError, ValueError, tarfile.TarError, zipfile.BadZipFile) as exc:
        if backup and backup.exists() and not managed_dir.exists():
            backup.rename(managed_dir)
        shutil.rmtree(staging, ignore_errors=True)
        return EngineActionResult(
            ok=False,
            engine="llama.cpp",
            action="update" if prev_tag else "install",
            previous_tag=prev_tag,
            backend=backend,
            error=str(exc),
        )
