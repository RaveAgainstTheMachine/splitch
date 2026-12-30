"""Shared engine metadata, hardware detection, download, digest, and OS helpers."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import httpx

from backend.router.config import default_data_root
from backend.shared.gpu_probe import detect_gpus_sync, recommend_backend_from_gpus
from backend.shared.models import GpuDevice
from backend.shared.progress import TerminalProgress, null_download
from backend.shared.subproc import run_hidden


def _engine_meta_path() -> Path:
    return default_data_root() / "engine_meta.json"


def _managed_llama_dir() -> Path:
    return default_data_root() / "engines" / "llama.cpp"


def _managed_sd_dir() -> Path:
    return default_data_root() / "engines" / "sd.cpp"


def _sd_meta_path() -> Path:
    return default_data_root() / "sd_engine_meta.json"


def _managed_mlx_dir() -> Path:
    return default_data_root() / "engines" / "mlx-lm"


def _mlx_meta_path() -> Path:
    return default_data_root() / "mlx_engine_meta.json"


def read_mlx_engine_meta() -> dict:
    p = _mlx_meta_path()
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_mlx_engine_meta(meta: dict) -> None:
    p = _mlx_meta_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")


def read_sd_engine_meta() -> dict:
    p = _sd_meta_path()
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_sd_engine_meta(meta: dict) -> None:
    p = _sd_meta_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(meta, indent=2), encoding="utf-8")


def read_engine_meta() -> dict:
    p = _engine_meta_path()
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_engine_meta(meta: dict) -> None:
    p = _engine_meta_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(meta, indent=2), encoding="utf-8")


def _run_cmd(
    cmd: list[str],
    *,
    timeout: float = 15.0,
    env: dict[str, str] | None = None,
) -> tuple[int, str, str]:
    try:
        proc = run_hidden(
            cmd,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
    except FileNotFoundError:
        return 127, "", f"{cmd[0]}: command not found"
    except subprocess.TimeoutExpired:
        return 124, "", f"Timed out after {timeout:.0f}s"
    except OSError as exc:
        return 126, "", str(exc)


def _norm_os(raw: str | None = None) -> str:
    s = (raw or platform.system()).lower()
    if s.startswith("darwin") or s == "macos":
        return "macos"
    if s.startswith("win"):
        return "win"
    return "linux"


def _norm_arch(raw: str | None = None) -> str:
    m = (raw or platform.machine()).lower()
    if m in ("x86_64", "amd64", "x64"):
        return "x64"
    if m in ("arm64", "aarch64"):
        return "arm64"
    return m


def list_supported_backends_for_host() -> list[str]:
    """Return valid llama.cpp / sd.cpp backend options for the current OS and architecture."""
    os_name = _norm_os()
    arch = _norm_arch()
    if os_name == "macos":
        return ["auto", "metal", "cpu"] if arch == "arm64" else ["auto", "cpu"]
    if os_name in ("win", "windows"):
        return ["auto", "cuda", "vulkan", "sycl", "cpu"]
    return ["auto", "cuda", "rocm", "vulkan", "sycl", "cpu"]


def detect_engine_hardware(
    *,
    gpus: list[GpuDevice] | None = None,
    cuda_ver: str | None = None,
) -> tuple[str, str | None]:
    """Return (recommended_backend, cuda_version_or_none) across single & multi-vendor GPUs."""
    os_name = _norm_os()
    arch = _norm_arch()

    if os_name == "macos":
        return ("metal" if arch == "arm64" else "cpu"), None

    if gpus is None:
        gpus, probed_cuda = detect_gpus_sync()
        cuda_ver = cuda_ver or probed_cuda
    if gpus:
        return recommend_backend_from_gpus(gpus, os_name=os_name, arch=arch), cuda_ver

    if shutil.which("nvidia-smi"):
        rc, out, _ = _run_cmd(["nvidia-smi"], timeout=5.0)
        if rc == 0 and out:
            m = re.search(r"CUDA(?:\s+\w+)?\s+Version:\s*(\d+\.\d+)", out, re.IGNORECASE)
            if m:
                cuda_ver = m.group(1)
        return "cuda", cuda_ver

    if shutil.which("amd-smi") or shutil.which("rocm-smi") or Path("/dev/kfd").exists():
        return "rocm", None

    if shutil.which("vulkaninfo") or Path("/usr/lib/libvulkan.so.1").exists():
        return "vulkan", None

    return "cpu", None


def parse_llama_build_tag(version_output: str) -> str:
    """Extract canonical `bNNNNN` tag from `llama-server --version` output."""
    if not version_output:
        return ""
    m = re.search(r"build\s+(\d+)", version_output, re.IGNORECASE)
    if m:
        return f"b{m.group(1)}"
    m2 = re.search(r"version:\s*(\d+)\s*\(", version_output, re.IGNORECASE)
    if m2:
        return f"b{m2.group(1)}"
    m3 = re.search(r"\b(b\d{3,})\b", version_output)
    return m3.group(1) if m3 else ""


def _parse_ver_tuple(raw: str) -> tuple[int, ...]:
    nums = re.findall(r"\d+", raw)
    return tuple(int(x) for x in nums) if nums else (0,)


def _find_binary_in_dir(root: Path, names: tuple[str, ...]) -> Path | None:
    if not root.exists():
        return None
    for name in names:
        direct = root / name
        if direct.is_file():
            return direct
    for candidate in sorted(root.rglob("*")):
        if candidate.is_file() and candidate.name in names:
            return candidate
    return None


def _compare_build_tags(current: str, latest: str) -> bool:
    """Return True if `latest` represents a newer build than `current`."""
    if not latest:
        return False
    if not current:
        return True
    cur_nums = re.findall(r"\d+", current)
    lat_nums = re.findall(r"\d+", latest)
    if cur_nums and lat_nums:
        return int(lat_nums[0]) > int(cur_nums[0])
    return current != latest


def _engine_lib_env(binary: Path) -> dict[str, str]:
    env = os.environ.copy()
    lib_dir = str(binary.parent)
    if sys.platform == "win32":
        env["PATH"] = f"{lib_dir}{os.pathsep}{env.get('PATH', '')}"
    elif sys.platform == "darwin":
        env["DYLD_LIBRARY_PATH"] = f"{lib_dir}:{env.get('DYLD_LIBRARY_PATH', '')}"
    else:
        env["LD_LIBRARY_PATH"] = f"{lib_dir}:{env.get('LD_LIBRARY_PATH', '')}"
    return env


def _stop_windows_managed_engine_procs(exe_names: tuple[str, ...], managed_dir: Path) -> None:
    """Stop running managed Windows engine executables before swapping `managed_dir`.

    Windows locks open `.exe`/`.dll` handles, causing `managed_dir.rename(backup)` to fail
    with `WinError 5`/`32` if `llama-server.exe` or `sd-server.exe` is still running.
    """
    if sys.platform != "win32":
        return
    try:
        import psutil
    except ImportError:
        return
    names_lo = {n.lower() for n in exe_names}
    dir_norm = os.path.normcase(str(managed_dir.resolve()))
    targets: list[psutil.Process] = []
    for proc in psutil.process_iter(["name", "exe"]):
        try:
            pname = (proc.info.get("name") or "").lower()
            pexe = proc.info.get("exe") or ""
            if pname in names_lo or (pexe and os.path.normcase(pexe).startswith(dir_norm)):
                targets.append(proc)
        except (psutil.Error, OSError):
            continue
    for proc in targets:
        with contextlib.suppress(psutil.Error, OSError):
            proc.terminate()
    for proc in targets:
        try:
            proc.wait(timeout=4.0)
        except (psutil.TimeoutExpired, psutil.Error, OSError):
            with contextlib.suppress(psutil.Error, OSError):
                proc.kill()
                proc.wait(timeout=2.0)


def _reset_windows_dir_acls(target_dir: Path) -> None:
    """Reset NTFS ACLs so extracted engine binaries inherit parent `engines\\` permissions.

    Python's `tempfile.TemporaryDirectory()` creates a restricted `0700` ACL directory on Windows
    (missing the non-elevated user's SID when installed from an elevated/SSH session). Moving it
    into `engines\\` preserves that restricted ACL and causes `WinError 5 Access is denied`.
    """
    if sys.platform != "win32":
        return
    icacls = shutil.which("icacls")
    if not icacls:
        return
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        run_hidden(
            [icacls, str(target_dir), "/reset", "/T", "/C", "/Q"],
            capture_output=True,
            timeout=15.0,
            check=False,
        )


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 256), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def _extract_asset_sha256(asset: dict) -> str | None:
    raw = str(asset.get("digest") or "").strip().lower().removeprefix("sha256:")
    return raw if re.fullmatch(r"[0-9a-f]{64}", raw) else None


def _download_file(
    url: str,
    dest: Path,
    *,
    progress: TerminalProgress | None = None,
    label: str | None = None,
    expected_sha256: str | None = None,
) -> str:
    headers = {"User-Agent": "splitch-updater"}
    hasher = hashlib.sha256()
    with (
        httpx.Client(timeout=300.0, headers=headers, follow_redirects=True) as client,
        client.stream("GET", url) as resp,
    ):
        resp.raise_for_status()
        raw_len = resp.headers.get("content-length")
        total = int(raw_len) if (raw_len and raw_len.isdigit()) else None
        bar_ctx = (
            progress.download(label or dest.name, total)
            if progress is not None
            else null_download(label or dest.name, total)
        )
        with bar_ctx as bar, dest.open("wb") as fh:
            for chunk in resp.iter_bytes(chunk_size=1024 * 256):
                fh.write(chunk)
                hasher.update(chunk)
                bar.advance(len(chunk))
    actual = hasher.hexdigest().lower()
    if expected_sha256 and actual != expected_sha256.lower():
        dest.unlink(missing_ok=True)
        raise ValueError(
            f"SHA-256 digest mismatch for {dest.name}: expected {expected_sha256.lower()}, got {actual}"
        )
    return actual


def _write_named_shim(bin_dir: Path, name: str, binary_path: Path) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    lib_dir = binary_path.parent
    if sys.platform == "win32":
        shim = bin_dir / f"{name}.cmd"
        shim.write_text(
            f'@echo off\r\nset "PATH={lib_dir};%PATH%"\r\n"{binary_path}" %*\r\n',
            encoding="utf-8",
        )
        return shim
    shim = bin_dir / name
    lib_var = "DYLD_LIBRARY_PATH" if sys.platform == "darwin" else "LD_LIBRARY_PATH"
    shim.write_text(
        "#!/usr/bin/env sh\n"
        f'export {lib_var}="{lib_dir}:${{{lib_var}:-}}"\n'
        f'exec "{binary_path}" "$@"\n',
        encoding="utf-8",
    )
    shim.chmod(shim.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return shim
