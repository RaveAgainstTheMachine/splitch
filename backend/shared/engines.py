"""
Splitch Hardware-Aware Inference Engine Manager (`llama.cpp` / `ollama`).

Powers:
  - `splitch engine status | install | update`
  - `splitch doctor [--check-updates] [--fix]`
  - `splitch update --with-engine`
  - `install.sh --engine ...` & `install.ps1 -Engine ...`
  - `GET /api/system/engine`
"""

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
import tarfile
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Literal

import httpx
from pydantic import BaseModel, Field

from backend.router.config import default_data_root
from backend.shared.archive import safe_extract_archive
from backend.shared.gpu_probe import detect_gpus_sync, recommend_backend_from_gpus
from backend.shared.models import GpuDevice
from backend.shared.progress import TerminalProgress, null_download, null_step
from backend.shared.runtime_manifest import (
    TESTED_ENGINE_VERSIONS,
    ComponentUpdateInfo,
    EngineChannel,
    detect_managed_runtimes,
    is_semver_older,
    resolve_engine_channel,
    resolve_target_engine_version,
)
from backend.shared.subproc import run_hidden

EngineBackend = Literal["auto", "cuda", "rocm", "vulkan", "sycl", "metal", "cpu"]
EngineTarget = Literal["llama.cpp", "ollama", "sd.cpp", "mlx-lm", "strata"]

LLAMA_RELEASES_API = "https://api.github.com/repos/ggml-org/llama.cpp/releases"
SD_RELEASES_API = "https://api.github.com/repos/leejet/stable-diffusion.cpp/releases"
MLX_LM_PYPI_API = "https://pypi.org/pypi/mlx-lm/json"


class EngineBinaryInfo(BaseModel):
    engine: str
    path: str
    version: str = ""
    build_tag: str = ""
    managed: bool = False
    backend: str = ""


class EngineStatus(BaseModel):
    platform: str
    arch: str
    recommended_backend: str
    installed_backend: str = ""
    backend_mismatch: bool = False
    supported_backends: list[str] = Field(default_factory=list)
    cuda_version: str | None = None
    gpu_vendors: list[str] = Field(default_factory=list)
    detected_gpus: list[GpuDevice] = Field(default_factory=list)
    installed: list[EngineBinaryInfo] = Field(default_factory=list)
    managed_meta: dict = Field(default_factory=dict)
    latest_llama_tag: str | None = None
    matched_asset: str | None = None
    matched_cudart_asset: str | None = None
    channel: EngineChannel = "tested"
    update_available: bool = False
    runtime_update_available: bool = False
    components: list[ComponentUpdateInfo] = Field(default_factory=list)
    error: str | None = None


class EngineActionResult(BaseModel):
    ok: bool = True
    engine: str
    action: Literal["install", "update", "noop", "dry-run"] = "install"
    previous_tag: str = ""
    current_tag: str = ""
    backend: str = ""
    binary_path: str = ""
    shim_path: str = ""
    steps: list[str] = Field(default_factory=list)
    error: str | None = None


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


def detect_installed_engines() -> list[EngineBinaryInfo]:
    found: list[EngineBinaryInfo] = []
    meta = read_engine_meta()
    managed_dir = _managed_llama_dir()
    seen_paths: set[str] = set()

    # 1. Managed llama-server first
    managed_bin = _find_binary_in_dir(managed_dir, ("llama-server", "llama-server.exe"))
    if managed_bin:
        env = os.environ.copy()
        lib_dir = str(managed_bin.parent)
        if sys.platform == "darwin":
            env["DYLD_LIBRARY_PATH"] = f"{lib_dir}:{env.get('DYLD_LIBRARY_PATH', '')}"
        elif sys.platform.startswith("linux"):
            env["LD_LIBRARY_PATH"] = f"{lib_dir}:{env.get('LD_LIBRARY_PATH', '')}"
        _, out, err = _run_cmd([str(managed_bin), "--version"], timeout=5.0, env=env)
        text = out or err
        first_line = text.splitlines()[0] if text else ""
        tag = parse_llama_build_tag(text) or str(meta.get("tag") or "")
        seen_paths.add(os.path.normcase(str(managed_bin.resolve())))
        found.append(
            EngineBinaryInfo(
                engine="llama.cpp",
                path=str(managed_bin),
                version=first_line,
                build_tag=tag,
                managed=True,
                backend=str(meta.get("backend") or ""),
            )
        )

    # 2. System PATH llama-server
    sys_llama = shutil.which("llama-server")
    if sys_llama:
        resolved = os.path.normcase(str(Path(sys_llama).resolve()))
        shim_raw = str(meta.get("shim_path") or "")
        norm_shim = os.path.normcase(str(Path(shim_raw).resolve())) if shim_raw else ""
        # Avoid duplicating if PATH shim simply points to managed binary (case-insensitive on Windows)
        is_managed_shim = bool(norm_shim) and resolved == norm_shim
        if resolved not in seen_paths and not is_managed_shim:
            _, out, err = _run_cmd([sys_llama, "--version"], timeout=5.0)
            text = out or err
            first_line = text.splitlines()[0] if text else ""
            seen_paths.add(resolved)
            found.append(
                EngineBinaryInfo(
                    engine="llama.cpp",
                    path=sys_llama,
                    version=first_line,
                    build_tag=parse_llama_build_tag(text),
                    managed=False,
                )
            )

    # 3. Ollama
    ollama_bin = shutil.which("ollama")
    if ollama_bin:
        _, out, err = _run_cmd([ollama_bin, "--version"], timeout=5.0)
        text = out or err
        first_line = text.splitlines()[0] if text else ""
        found.append(
            EngineBinaryInfo(
                engine="ollama",
                path=ollama_bin,
                version=first_line,
                managed=False,
            )
        )

    # 4. Managed or system stable-diffusion.cpp (`sd-server`)
    sd_meta = read_sd_engine_meta()
    managed_sd = _find_binary_in_dir(_managed_sd_dir(), ("sd-server", "sd-server.exe", "sd-cli", "sd-cli.exe"))
    if managed_sd:
        seen_paths.add(str(managed_sd.resolve()))
        found.append(
            EngineBinaryInfo(
                engine="sd.cpp",
                path=str(managed_sd),
                version=str(sd_meta.get("tag") or "managed"),
                build_tag=str(sd_meta.get("tag") or ""),
                managed=True,
                backend=str(sd_meta.get("backend") or ""),
            )
        )
    else:
        sys_sd = shutil.which("sd-server")
        if sys_sd and str(Path(sys_sd).resolve()) not in seen_paths:
            found.append(
                EngineBinaryInfo(
                    engine="sd.cpp",
                    path=sys_sd,
                    version="system",
                    managed=False,
                )
            )

    # 5. Managed or system Apple Silicon MLX (`mlx-lm`)
    mlx_meta = read_mlx_engine_meta()
    managed_mlx_py = _managed_mlx_dir() / ".venv" / "bin" / "python"
    if managed_mlx_py.is_file():
        found.append(
            EngineBinaryInfo(
                engine="mlx-lm",
                path=str(mlx_meta.get("shim_path") or managed_mlx_py),
                version=str(mlx_meta.get("version") or "managed"),
                build_tag=str(mlx_meta.get("version") or ""),
                managed=True,
                backend="metal",
            )
        )
    else:
        sys_mlx = shutil.which("mlx_lm.server") or shutil.which("splitch-mlx-server")
        if sys_mlx:
            found.append(
                EngineBinaryInfo(
                    engine="mlx-lm",
                    path=sys_mlx,
                    version="system",
                    managed=False,
                    backend="metal",
                )
            )

    # 6. Managed or system Strata (`strata`)
    from backend.shared.strata_manager import read_strata_engine_meta, resolve_strata_bin

    strata_meta = read_strata_engine_meta()
    strata_bin = resolve_strata_bin()
    if strata_bin is not None:
        is_managed_strata = bool(strata_meta.get("install_dir")) and str(strata_bin).startswith(
            str(default_data_root() / "engines" / "strata")
        )
        found.append(
            EngineBinaryInfo(
                engine="strata",
                path=str(strata_bin),
                version=str(strata_meta.get("version") or ("managed" if is_managed_strata else "system")),
                build_tag=str(strata_meta.get("version") or ""),
                managed=is_managed_strata,
                backend="strata",
            )
        )

    return found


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


def get_engine_status(
    *,
    check_remote: bool = False,
    backend_override: EngineBackend = "auto",
    channel: EngineChannel | None = None,
) -> EngineStatus:
    os_name = _norm_os()
    arch = _norm_arch()
    eff_channel = resolve_engine_channel(channel)
    detected_gpus, cuda_ver = detect_gpus_sync()
    rec_backend, fallback_cuda = detect_engine_hardware(gpus=detected_gpus, cuda_ver=cuda_ver)
    cuda_ver = cuda_ver or fallback_cuda
    eff_backend = rec_backend if backend_override == "auto" else backend_override
    installed = detect_installed_engines()
    meta = read_engine_meta()
    installed_backend = str(meta.get("backend") or "").strip().lower()
    backend_mismatch = bool(
        installed_backend and eff_backend and installed_backend != eff_backend
    )

    st = EngineStatus(
        platform=platform.system(),
        arch=platform.machine(),
        recommended_backend=eff_backend,
        installed_backend=installed_backend,
        backend_mismatch=backend_mismatch,
        supported_backends=list_supported_backends_for_host(),
        cuda_version=cuda_ver,
        gpu_vendors=sorted({g.vendor for g in detected_gpus}),
        detected_gpus=detected_gpus,
        installed=installed,
        managed_meta=meta,
        channel=eff_channel,
        update_available=backend_mismatch,
    )

    if check_remote:
        components: list[ComponentUpdateInfo] = []
        llama_inst = next((e for e in installed if e.engine == "llama.cpp"), None)
        llama_target_ver = resolve_target_engine_version("llama.cpp", channel=eff_channel)
        try:
            tag, assets = fetch_latest_llama_release(llama_target_ver)
            main_a, rt_a = select_llama_assets(
                assets,
                os_name=os_name,
                arch=arch,
                backend=eff_backend,
                cuda_version=cuda_ver,
            )
            st.latest_llama_tag = tag
            st.matched_asset = str(main_a["name"]) if main_a else None
            st.matched_cudart_asset = str(rt_a["name"]) if rt_a else None
            llama_upd = _compare_build_tags(llama_inst.build_tag, tag) if llama_inst else False
            if llama_inst:
                st.update_available = bool(llama_upd or backend_mismatch)
            if llama_inst or tag:
                components.append(
                    ComponentUpdateInfo(
                        id="llama.cpp",
                        name="llama.cpp",
                        kind="engine",
                        current_version=(llama_inst.build_tag or llama_inst.version) if llama_inst else "",
                        latest_version=tag or "",
                        update_available=bool(llama_upd or backend_mismatch),
                        managed=bool(llama_inst and llama_inst.managed),
                        release_url=(
                            f"https://github.com/ggml-org/llama.cpp/releases/tag/{tag}"
                            if tag
                            else "https://github.com/ggml-org/llama.cpp/releases"
                        ),
                    )
                )
        except (httpx.HTTPError, RuntimeError, ValueError) as exc:
            st.error = f"Failed to check upstream llama.cpp releases: {exc}"

        sd_inst = next((e for e in installed if e.engine == "sd.cpp"), None)
        if sd_inst is not None:
            sd_latest = ""
            sd_upd = False
            if eff_channel == "tested":
                sd_latest = TESTED_ENGINE_VERSIONS.get("sd.cpp", "")
                sd_upd = _compare_build_tags(sd_inst.build_tag, sd_latest)
            else:
                try:
                    sd_latest, _ = fetch_latest_sd_release("latest")
                    sd_upd = _compare_build_tags(sd_inst.build_tag, sd_latest)
                except (httpx.HTTPError, RuntimeError, ValueError):
                    pass
            components.append(
                ComponentUpdateInfo(
                    id="sd.cpp",
                    name="sd.cpp",
                    kind="engine",
                    current_version=sd_inst.build_tag or sd_inst.version,
                    latest_version=sd_latest,
                    update_available=sd_upd,
                    managed=sd_inst.managed,
                    release_url=(
                        f"https://github.com/leejet/stable-diffusion.cpp/releases/tag/{sd_latest}"
                        if sd_latest
                        else "https://github.com/leejet/stable-diffusion.cpp/releases"
                    ),
                )
            )

        strata_inst = next((e for e in installed if e.engine == "strata"), None)
        if strata_inst is not None:
            strata_latest = ""
            strata_upd = False
            try:
                from backend.shared.strata_manager import (
                    STRATA_RELEASES_BASE,
                    get_latest_strata_version,
                    is_strata_update_available,
                )

                strata_latest = (
                    TESTED_ENGINE_VERSIONS.get("strata", "")
                    if eff_channel == "tested"
                    else get_latest_strata_version()
                )
                strata_upd = bool(
                    strata_latest
                    and is_strata_update_available(
                        strata_inst.version or strata_inst.build_tag, strata_latest
                    )
                )
            except (OSError, ValueError, RuntimeError):
                STRATA_RELEASES_BASE = "https://github.com/Niko1221/Strata/releases"
            components.append(
                ComponentUpdateInfo(
                    id="strata",
                    name="Strata",
                    kind="engine",
                    current_version=strata_inst.version or strata_inst.build_tag,
                    latest_version=strata_latest,
                    update_available=strata_upd,
                    managed=strata_inst.managed,
                    release_url=(
                        f"{STRATA_RELEASES_BASE}/tag/v{strata_latest.lstrip('v')}"
                        if strata_latest
                        else STRATA_RELEASES_BASE
                    ),
                )
            )

        mlx_inst = next((e for e in installed if e.engine == "mlx-lm"), None)
        if mlx_inst is not None:
            mlx_latest = ""
            mlx_upd = False
            if eff_channel == "tested":
                mlx_latest = TESTED_ENGINE_VERSIONS.get("mlx-lm", "")
                mlx_upd = bool(
                    mlx_latest and is_semver_older(mlx_inst.version or mlx_inst.build_tag, mlx_latest)
                )
            else:
                try:
                    mlx_latest = fetch_latest_mlx_version()
                    mlx_upd = bool(
                        mlx_latest and is_semver_older(mlx_inst.version or mlx_inst.build_tag, mlx_latest)
                    )
                except (httpx.HTTPError, RuntimeError, ValueError):
                    pass
            components.append(
                ComponentUpdateInfo(
                    id="mlx-lm",
                    name="mlx-lm",
                    kind="engine",
                    current_version=mlx_inst.version or mlx_inst.build_tag,
                    latest_version=mlx_latest,
                    update_available=mlx_upd,
                    managed=mlx_inst.managed,
                    release_url=(
                        f"https://pypi.org/project/mlx-lm/{mlx_latest}/"
                        if mlx_latest
                        else "https://pypi.org/project/mlx-lm/"
                    ),
                )
            )

        runtimes = detect_managed_runtimes()
        components.extend(runtimes)
        st.components = components
        st.update_available = any(c.update_available for c in components if c.kind == "engine")
        st.runtime_update_available = any(
            c.update_available for c in components if c.kind == "runtime"
        )

    return st


LLAMA_REQUIRED_FLAGS: tuple[str, ...] = (
    "--ctx-size",
    "--cache-type-k",
    "--cache-type-v",
    "--flash-attn",
    "--models-dir",
    "--slot-save-path",
    "--parallel",
    "--cache-ram",
)

_LOADER_ERROR_MARKERS = (
    "error while loading shared libraries",
    "cannot open shared object",
    "dyld:",
    "image not found",
    "symbol not found",
)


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


def smoke_check_sd_binary(binary: Path) -> tuple[bool, str]:
    """Verify swapped ``sd-server``/``sd-cli`` launches cleanly without missing shared libraries."""
    env = _engine_lib_env(binary)
    rc, out, err = _run_cmd([str(binary), "--help"], timeout=10.0, env=env)
    combined = f"{out}\n{err}".strip()
    if rc != 0 or any(m in combined.lower() for m in _LOADER_ERROR_MARKERS):
        return False, f"{binary.name} --help exited {rc}: {combined[:240]}"
    return True, ""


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


def install_llama_service(
    *,
    storage_path: str = "",
    host: str = "127.0.0.1",
    port: int = 8081,
    ctx_size: int = 32768,
    flash_attn: bool = True,
    models_max: int = 1,
    sleep_idle_seconds: int = 600,
    bin_dir: Path | None = None,
    start_now: bool = True,
) -> EngineActionResult:
    """Create/update a persistent llama-server user service (systemd on Linux, LaunchAgent on macOS)."""
    import plistlib
    import shlex

    data_root = default_data_root()
    meta = read_engine_meta()
    target_bin_dir = bin_dir or (
        data_root / "bin" if sys.platform == "win32" else Path.home() / ".local" / "bin"
    )
    default_shim = target_bin_dir / ("llama-server.cmd" if sys.platform == "win32" else "llama-server")
    meta_shim = str(meta.get("shim_path") or "").strip()
    if bin_dir is not None and default_shim.is_file():
        llama_bin = str(default_shim)
    elif meta_shim and Path(meta_shim).is_file():
        llama_bin = meta_shim
    elif default_shim.is_file():
        llama_bin = str(default_shim)
    else:
        llama_bin = shutil.which("llama-server") or ""
    if not llama_bin:
        return EngineActionResult(
            ok=False,
            engine="llama.cpp",
            action="install",
            error="No llama-server binary found. Run `splitch engine install llama.cpp` first.",
        )

    eff_storage = (
        storage_path.strip()
        or os.getenv("SPLITCH_STORAGE_PATH", "").strip()
        or str(data_root / "models")
    )
    storage_dir = Path(eff_storage).expanduser()
    kv_dir = storage_dir / ".splitch_kv_cache"
    cache_dir = data_root / "cache"
    log_dir = data_root / "logs"
    for d in (storage_dir, kv_dir, cache_dir, log_dir):
        d.mkdir(parents=True, exist_ok=True)

    exec_args = [
        llama_bin,
        "--host",
        host,
        "--port",
        str(port),
        "--models-dir",
        str(storage_dir),
        "--slot-save-path",
        str(kv_dir),
        "--models-max",
        str(models_max),
        "--sleep-idle-seconds",
        str(sleep_idle_seconds),
        "--ctx-size",
        str(ctx_size),
        "--cache-type-k",
        "q8_0",
        "--cache-type-v",
        "q8_0",
        "--fit",
        "on",
        "--flash-attn",
        "on" if flash_attn else "off",
    ]
    steps: list[str] = []

    if sys.platform.startswith("linux"):
        unit_dir = Path.home() / ".config" / "systemd" / "user"
        unit_dir.mkdir(parents=True, exist_ok=True)
        unit_file = unit_dir / "splitch-llama.service"
        mkdir_bin = shutil.which("mkdir") or "/usr/bin/mkdir"
        unit_txt = (
            "[Unit]\n"
            "Description=Splitch llama-server\n"
            "After=network-online.target\n\n"
            "[Service]\n"
            "Type=simple\n"
            f'Environment="LLAMA_CACHE={cache_dir}"\n'
            f"ExecStartPre={shlex.quote(mkdir_bin)} -p {shlex.quote(str(kv_dir))}\n"
            f"ExecStart={' '.join(shlex.quote(a) for a in exec_args)}\n"
            "Restart=on-failure\n"
            "RestartSec=5\n\n"
            "[Install]\n"
            "WantedBy=default.target\n"
        )
        unit_file.write_text(unit_txt, encoding="utf-8")
        steps.append(f"Wrote systemd user unit -> {unit_file}")
        if start_now and shutil.which("systemctl"):
            _run_cmd(["systemctl", "--user", "daemon-reload"], timeout=8.0)
            rc_en, _, err_en = _run_cmd(
                ["systemctl", "--user", "enable", "--now", "splitch-llama.service"],
                timeout=12.0,
            )
            if rc_en == 0:
                steps.append("Enabled and started splitch-llama.service")
            else:
                steps.append(f"systemctl enable --now returned {rc_en}: {err_en}")
        return EngineActionResult(
            ok=True,
            engine="llama.cpp",
            action="install",
            binary_path=llama_bin,
            shim_path=llama_bin,
            steps=steps,
        )

    if sys.platform == "darwin":
        agents_dir = Path.home() / "Library" / "LaunchAgents"
        agents_dir.mkdir(parents=True, exist_ok=True)
        plist_file = agents_dir / "com.splitch.llama.plist"
        plist_data = {
            "Label": "com.splitch.llama",
            "ProgramArguments": exec_args,
            "EnvironmentVariables": {
                "PATH": f"{target_bin_dir}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
                "LLAMA_CACHE": str(cache_dir),
            },
            "RunAtLoad": True,
            "KeepAlive": True,
            "StandardOutPath": str(log_dir / "com.splitch.llama.out.log"),
            "StandardErrorPath": str(log_dir / "com.splitch.llama.err.log"),
        }
        plist_file.write_bytes(plistlib.dumps(plist_data))
        with contextlib.suppress(OSError):
            plist_file.chmod(0o600)
        steps.append(f"Wrote LaunchAgent plist -> {plist_file}")
        if start_now and shutil.which("launchctl"):
            uid = os.getuid()
            _run_cmd(["launchctl", "bootout", f"gui/{uid}/com.splitch.llama"], timeout=6.0)
            rc_bs, _, err_bs = _run_cmd(
                ["launchctl", "bootstrap", f"gui/{uid}", str(plist_file)], timeout=8.0
            )
            if rc_bs == 0:
                _run_cmd(["launchctl", "kickstart", "-k", f"gui/{uid}/com.splitch.llama"], timeout=8.0)
                steps.append("Loaded and started com.splitch.llama")
            else:
                steps.append(f"launchctl bootstrap returned {rc_bs}: {err_bs}")
        return EngineActionResult(
            ok=True,
            engine="llama.cpp",
            action="install",
            binary_path=llama_bin,
            shim_path=llama_bin,
            steps=steps,
        )

    if sys.platform == "win32":
        task_name = "SplitchLlama"
        win_llama_log = log_dir / "llama-server.log"
        win_args = [*exec_args, "--log-file", str(win_llama_log)]
        # Resolve .cmd shim to concrete llama-server.exe so conhost --headless runs zero windows
        win_exe = win_args[0]
        if win_exe.lower().endswith(".cmd"):
            cand_exe = data_root / "engines" / "llama.cpp" / "llama-server.exe"
            if cand_exe.is_file():
                win_exe = str(cand_exe)
        conhost_exe = str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "conhost.exe")
        if Path(conhost_exe).is_file() and win_exe.lower().endswith(".exe"):
            task_exec = conhost_exe
            task_args_list = ["--headless", win_exe, *win_args[1:]]
        else:
            task_exec = win_exe
            task_args_list = win_args[1:]
        exec_cmd = " ".join(f'"{a}"' if " " in a else a for a in [task_exec, *task_args_list])
        ps_bin = shutil.which("powershell") or shutil.which("pwsh")
        if ps_bin:
            def _ps_esc(s: str) -> str:
                return s.replace("'", "''")

            args_str = " ".join(f'"{a}"' if " " in a else a for a in task_args_list)
            ps_script = (
                f"$action = New-ScheduledTaskAction -Execute '{_ps_esc(task_exec)}' "
                f"-Argument '{_ps_esc(args_str)}' -WorkingDirectory '{_ps_esc(str(default_data_root()))}'; "
                "$trigger = New-ScheduledTaskTrigger -AtLogOn; "
                "$settings = New-ScheduledTaskSettingsSet -Hidden -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries "
                "-RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit (New-TimeSpan -Seconds 0) "
                "-StartWhenAvailable; "
                f"Register-ScheduledTask -TaskName '{task_name}' -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null"
            )
            rc_t, _, err_t = _run_cmd(
                [ps_bin, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
                timeout=15.0,
            )
            if rc_t == 0:
                steps.append(f"Registered headless Windows Task Scheduler task '{task_name}' (ONLOGON + RestartCount=3)")
                if start_now:
                    rc_s, _, err_s = _run_cmd(["schtasks", "/Run", "/TN", task_name], timeout=8.0)
                    if rc_s == 0:
                        steps.append(f"Started scheduled task '{task_name}'")
                    else:
                        steps.append(f"schtasks /Run returned {rc_s}: {err_s}")
                return EngineActionResult(
                    ok=True,
                    engine="llama.cpp",
                    action="install",
                    binary_path=llama_bin,
                    shim_path=llama_bin,
                    steps=steps,
                )
            steps.append(f"PowerShell Register-ScheduledTask returned {rc_t}: {err_t}")
        # Fallback to schtasks.exe when PowerShell cmdlet is unavailable
        rc_fb, _, err_fb = _run_cmd(
            ["schtasks", "/Create", "/TN", task_name, "/TR", exec_cmd, "/SC", "ONLOGON", "/F"],
            timeout=10.0,
        )
        if rc_fb != 0:
            return EngineActionResult(
                ok=False,
                engine="llama.cpp",
                action="install",
                error=f"Failed to register Windows scheduled task '{task_name}': {err_fb}",
            )
        steps.append(f"Registered Windows Task Scheduler task '{task_name}' via schtasks")
        if start_now:
            _run_cmd(["schtasks", "/Run", "/TN", task_name], timeout=8.0)
        return EngineActionResult(
            ok=True,
            engine="llama.cpp",
            action="install",
            binary_path=llama_bin,
            shim_path=llama_bin,
            steps=steps,
        )

    return EngineActionResult(
        ok=False,
        engine="llama.cpp",
        action="install",
        error=f"install-service is not supported on platform '{sys.platform}' (use systemd on Linux, launchd on macOS, or Task Scheduler on Windows).",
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


def install_or_update_engine(
    engine: EngineTarget = "llama.cpp",
    *,
    backend: EngineBackend = "auto",
    version: str = "auto",
    channel: EngineChannel | None = None,
    bin_dir: Path | None = None,
    force: bool = False,
    dry_run: bool = False,
    progress: TerminalProgress | None = None,
) -> EngineActionResult:
    step_ctx = progress.step if progress is not None else null_step
    resolved_version = resolve_target_engine_version(
        engine, channel=channel, explicit_version=version
    )
    if engine == "ollama":
        return _install_or_update_ollama(dry_run=dry_run, progress=progress)
    if engine == "mlx-lm":
        return _install_or_update_mlx(
            version=resolved_version,
            bin_dir=bin_dir,
            force=force,
            dry_run=dry_run,
            progress=progress,
        )
    if engine == "strata":
        from backend.shared.strata_manager import install_or_update_strata

        return install_or_update_strata(
            version=resolved_version,
            bin_dir=bin_dir,
            force=force,
            dry_run=dry_run,
            progress=progress,
        )
    if engine == "sd.cpp":
        os_name = _norm_os()
        arch = _norm_arch()
        rec_backend, _ = detect_engine_hardware()
        eff_backend = rec_backend if backend == "auto" else backend
        prev_meta = read_sd_engine_meta()
        prev_tag = str(prev_meta.get("tag") or "")
        prev_backend = str(prev_meta.get("backend") or "").strip().lower()
        backend_changed = bool(prev_backend and eff_backend and prev_backend != eff_backend)
        try:
            with step_ctx("Resolving stable-diffusion.cpp release"):
                tag, assets = fetch_latest_sd_release(resolved_version)
        except (httpx.HTTPError, RuntimeError, ValueError) as exc:
            return EngineActionResult(
                ok=False,
                engine="sd.cpp",
                backend=eff_backend,
                previous_tag=prev_tag,
                error=f"Failed to resolve stable-diffusion.cpp release '{resolved_version}': {exc}",
            )
        if prev_tag and not force and not backend_changed and prev_tag == tag:
            if progress:
                progress.ok(f"stable-diffusion.cpp already up to date ({prev_tag})")
            return EngineActionResult(
                ok=True,
                engine="sd.cpp",
                action="noop",
                previous_tag=prev_tag,
                current_tag=prev_tag,
                backend=eff_backend,
                binary_path=str(prev_meta.get("binary_path") or ""),
                shim_path=str(prev_meta.get("shim_path") or ""),
                steps=[f"Managed stable-diffusion.cpp is already up to date ({prev_tag})"],
            )
        main_a, rt_a = select_sd_assets(
            assets, os_name=os_name, arch=arch, backend=eff_backend
        )
        if not main_a:
            return EngineActionResult(
                ok=False,
                engine="sd.cpp",
                backend=eff_backend,
                previous_tag=prev_tag,
                error=f"No prebuilt stable-diffusion.cpp binary found for {os_name}/{arch} ({eff_backend}) in {tag}",
            )
        if dry_run:
            steps = [
                f"Resolved stable-diffusion.cpp {tag} for {os_name}/{arch} (backend={eff_backend})",
                f"Would download: {main_a['name']}",
            ]
            if rt_a:
                steps.append(f"Would download CUDA runtime: {rt_a['name']}")
            return EngineActionResult(
                ok=True,
                engine="sd.cpp",
                action="dry-run",
                previous_tag=prev_tag,
                current_tag=tag,
                backend=eff_backend,
                steps=steps,
            )
        with tempfile.TemporaryDirectory(prefix="splitch-sd-dl-") as td:
            tmp_dir = Path(td)
            main_path = tmp_dir / str(main_a["name"])
            rt_path: Path | None = None
            try:
                _download_file(
                    str(main_a["browser_download_url"]),
                    main_path,
                    progress=progress,
                    label=str(main_a["name"]),
                    expected_sha256=_extract_asset_sha256(main_a),
                )
                if rt_a:
                    rt_path = tmp_dir / str(rt_a["name"])
                    _download_file(
                        str(rt_a["browser_download_url"]),
                        rt_path,
                        progress=progress,
                        label=str(rt_a["name"]),
                        expected_sha256=_extract_asset_sha256(rt_a),
                    )
            except (httpx.HTTPError, ValueError) as exc:
                return EngineActionResult(
                    ok=False,
                    engine="sd.cpp",
                    backend=eff_backend,
                    previous_tag=prev_tag,
                    error=f"Download failed: {exc}",
                )
            with step_ctx(
                f"Extracting stable-diffusion.cpp ({tag}, {eff_backend})",
                done_label=f"Installed stable-diffusion.cpp ({tag}, {eff_backend})",
            ):
                sd_digest = _extract_asset_sha256(main_a) or ""
                return install_sd_from_archives(
                    tag=tag,
                    main_archive=main_path,
                    cudart_archive=rt_path,
                    backend=eff_backend,
                    bin_dir=bin_dir,
                    source_url=str(main_a.get("browser_download_url") or ""),
                    platform_str=f"{os_name}/{arch}",
                    asset_sha256=sd_digest,
                    verified_upstream_digest=bool(sd_digest),
                )

    os_name = _norm_os()
    arch = _norm_arch()
    rec_backend, cuda_ver = detect_engine_hardware()
    eff_backend = rec_backend if backend == "auto" else backend
    prev_meta = read_engine_meta()
    prev_tag = str(prev_meta.get("tag") or "")
    prev_backend = str(prev_meta.get("backend") or "").strip().lower()
    backend_changed = bool(prev_backend and eff_backend and prev_backend != eff_backend)

    try:
        with step_ctx("Resolving llama.cpp release"):
            tag, assets = fetch_latest_llama_release(resolved_version)
    except (httpx.HTTPError, RuntimeError, ValueError) as exc:
        return EngineActionResult(
            ok=False,
            engine="llama.cpp",
            backend=eff_backend,
            previous_tag=prev_tag,
            error=f"Failed to resolve llama.cpp release '{resolved_version}': {exc}",
        )

    if prev_tag and not force and not backend_changed and not _compare_build_tags(prev_tag, tag):
        if progress:
            progress.ok(f"llama.cpp already up to date ({prev_tag})")
        return EngineActionResult(
            ok=True,
            engine="llama.cpp",
            action="noop",
            previous_tag=prev_tag,
            current_tag=prev_tag,
            backend=eff_backend,
            binary_path=str(prev_meta.get("binary_path") or ""),
            shim_path=str(prev_meta.get("shim_path") or ""),
            steps=[f"Managed llama.cpp is already up to date ({prev_tag})"],
        )

    main_a, rt_a = select_llama_assets(
        assets,
        os_name=os_name,
        arch=arch,
        backend=eff_backend,
        cuda_version=cuda_ver,
    )
    if not main_a:
        return EngineActionResult(
            ok=False,
            engine="llama.cpp",
            backend=eff_backend,
            previous_tag=prev_tag,
            error=f"No prebuilt llama.cpp binary found for {os_name}/{arch} ({eff_backend}) in {tag}",
        )

    if dry_run:
        steps = [
            f"Resolved llama.cpp {tag} for {os_name}/{arch} (backend={eff_backend})",
            f"Would download: {main_a['name']}",
        ]
        if rt_a:
            steps.append(f"Would download CUDA runtime: {rt_a['name']}")
        return EngineActionResult(
            ok=True,
            engine="llama.cpp",
            action="dry-run",
            previous_tag=prev_tag,
            current_tag=tag,
            backend=eff_backend,
            steps=steps,
        )

    with tempfile.TemporaryDirectory(prefix="splitch-llama-dl-") as td:
        tmp_dir = Path(td)
        main_path = tmp_dir / str(main_a["name"])
        rt_path: Path | None = None
        try:
            _download_file(
                str(main_a["browser_download_url"]),
                main_path,
                progress=progress,
                label=str(main_a["name"]),
                expected_sha256=_extract_asset_sha256(main_a),
            )
            if rt_a:
                rt_path = tmp_dir / str(rt_a["name"])
                _download_file(
                    str(rt_a["browser_download_url"]),
                    rt_path,
                    progress=progress,
                    label=str(rt_a["name"]),
                    expected_sha256=_extract_asset_sha256(rt_a),
                )
        except (httpx.HTTPError, ValueError) as exc:
            return EngineActionResult(
                ok=False,
                engine="llama.cpp",
                backend=eff_backend,
                previous_tag=prev_tag,
                error=f"Download failed: {exc}",
            )

        with step_ctx(
            f"Extracting llama.cpp ({tag}, {eff_backend})",
            done_label=f"Installed llama.cpp ({tag}, {eff_backend})",
        ):
            llama_digest = _extract_asset_sha256(main_a) or ""
            return install_llama_from_archives(
                tag=tag,
                main_archive=main_path,
                cudart_archive=rt_path,
                backend=eff_backend,
                bin_dir=bin_dir,
                source_url=str(main_a.get("browser_download_url") or ""),
                platform_str=f"{os_name}/{arch}",
                asset_sha256=llama_digest,
                verified_upstream_digest=bool(llama_digest),
            )


def fetch_latest_mlx_version() -> str:
    """Fetch the latest `mlx-lm` release version from PyPI."""
    with httpx.Client(timeout=15.0, follow_redirects=True) as client:
        r = client.get(MLX_LM_PYPI_API, headers={"Accept": "application/json"})
        r.raise_for_status()
        data = r.json()
    info = data.get("info") if isinstance(data, dict) else {}
    return str(info.get("version") or "").strip()


def _write_mlx_shim(venv_py: Path, bin_dir: Path) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    server_script = Path(__file__).resolve().parent / "mlx_server.py"
    shim = bin_dir / "splitch-mlx-server"
    content = (
        "#!/bin/sh\n"
        "# Managed by Splitch — runs Apple Silicon MLX OpenAI server in isolated venv\n"
        f'exec "{venv_py}" "{server_script}" "$@"\n'
    )
    shim.write_text(content, encoding="utf-8")
    shim.chmod(shim.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return shim


def _install_or_update_mlx(
    *,
    version: str = "latest",
    bin_dir: Path | None = None,
    force: bool = False,
    dry_run: bool = False,
    progress: TerminalProgress | None = None,
) -> EngineActionResult:
    step_ctx = progress.step if progress is not None else null_step
    os_name = _norm_os()
    arch = _norm_arch()
    if os_name != "macos" or arch != "arm64":
        return EngineActionResult(
            ok=False,
            engine="mlx-lm",
            backend="metal",
            error=f"mlx-lm requires Apple Silicon macOS (macos/arm64); detected {os_name}/{arch}",
        )

    prev_meta = read_mlx_engine_meta()
    prev_ver = str(prev_meta.get("version") or "")
    target_ver = ""
    if version and version != "latest":
        target_ver = version.lstrip("v")
    else:
        try:
            with step_ctx("Resolving latest mlx-lm release from PyPI"):
                target_ver = fetch_latest_mlx_version()
        except (httpx.HTTPError, ValueError) as exc:
            if not prev_ver:
                return EngineActionResult(
                    ok=False,
                    engine="mlx-lm",
                    backend="metal",
                    error=f"Failed to resolve mlx-lm version from PyPI: {exc}",
                )

    venv_dir = _managed_mlx_dir() / ".venv"
    venv_py = venv_dir / "bin" / "python"
    resolved_bin_dir = bin_dir or (Path.home() / ".local" / "bin")
    pkg_spec = f"mlx-lm=={target_ver}" if target_ver else "mlx-lm"

    if prev_ver and target_ver and prev_ver == target_ver and venv_py.is_file() and not force:
        return EngineActionResult(
            ok=True,
            engine="mlx-lm",
            action="noop",
            previous_tag=prev_ver,
            current_tag=prev_ver,
            backend="metal",
            binary_path=str(venv_py),
            shim_path=str(prev_meta.get("shim_path") or ""),
            steps=[f"Managed mlx-lm is already up to date ({prev_ver})"],
        )

    if dry_run:
        steps = [
            f"Resolved mlx-lm {target_ver or 'latest'} for macos/arm64 (backend=metal)",
            f"Would create/update isolated venv at {venv_dir}",
            f"Would install {pkg_spec}",
            f"Would write shim at {resolved_bin_dir / 'splitch-mlx-server'}",
        ]
        return EngineActionResult(
            ok=True,
            engine="mlx-lm",
            action="dry-run",
            previous_tag=prev_ver,
            current_tag=target_ver or "latest",
            backend="metal",
            steps=steps,
        )

    uv_bin = shutil.which("uv")
    steps: list[str] = []
    venv_dir.parent.mkdir(parents=True, exist_ok=True)
    if not venv_py.is_file():
        create_cmd = [uv_bin, "venv", str(venv_dir)] if uv_bin else [sys.executable, "-m", "venv", str(venv_dir)]
        with step_ctx("Creating isolated mlx-lm virtual environment"):
            rc, _, err = _run_cmd(create_cmd, timeout=120.0)
        if rc != 0:
            return EngineActionResult(
                ok=False,
                engine="mlx-lm",
                backend="metal",
                previous_tag=prev_ver,
                error=f"Failed to create mlx-lm venv: {err}",
            )
        steps.append(f"Created isolated venv at {venv_dir}")

    install_cmd = (
        [uv_bin, "pip", "install", "--python", str(venv_py), "--upgrade", pkg_spec]
        if uv_bin
        else [str(venv_py), "-m", "pip", "install", "--upgrade", pkg_spec]
    )
    with step_ctx(f"Installing {pkg_spec} into isolated venv"):
        rc, _, err = _run_cmd(install_cmd, timeout=600.0)
    if rc != 0:
        return EngineActionResult(
            ok=False,
            engine="mlx-lm",
            backend="metal",
            previous_tag=prev_ver,
            error=f"Failed to install {pkg_spec}: {err}",
        )
    steps.append(f"Installed {pkg_spec}")

    rc_smoke, _, err_smoke = _run_cmd(
        [str(venv_py), "-c", "import mlx_lm; import mlx_lm.server"],
        timeout=15.0,
    )
    if rc_smoke != 0:
        rb_note = ""
        if prev_ver:
            rb_spec = f"mlx-lm=={prev_ver}"
            rb_cmd = (
                [uv_bin, "pip", "install", "--python", str(venv_py), rb_spec]
                if uv_bin
                else [str(venv_py), "-m", "pip", "install", rb_spec]
            )
            rc_rb, _, _ = _run_cmd(rb_cmd, timeout=300.0)
            if rc_rb == 0:
                rb_note = f" (rolled back to {prev_ver})"
        return EngineActionResult(
            ok=False,
            engine="mlx-lm",
            backend="metal",
            previous_tag=prev_ver,
            error=f"mlx-lm post-install smoke check failed{rb_note}: {err_smoke[:240]}",
        )

    _, installed_ver, _ = _run_cmd(
        [str(venv_py), "-c", "import importlib.metadata as m; print(m.version('mlx-lm'))"],
        timeout=10.0,
    )
    cur_ver = installed_ver.strip() or target_ver or "installed"
    shim_path = _write_mlx_shim(venv_py, resolved_bin_dir)
    steps.append(f"Wrote shim: {shim_path}")

    write_mlx_engine_meta(
        {
            "engine": "mlx-lm",
            "version": cur_ver,
            "backend": "metal",
            "venv_path": str(venv_dir),
            "binary_path": str(venv_py),
            "shim_path": str(shim_path),
            "updated_at": time.time(),
        }
    )
    return EngineActionResult(
        ok=True,
        engine="mlx-lm",
        action="update" if prev_ver else "install",
        previous_tag=prev_ver,
        current_tag=cur_ver,
        backend="metal",
        binary_path=str(venv_py),
        shim_path=str(shim_path),
        steps=steps,
    )


def _install_or_update_ollama(
    *, dry_run: bool = False, progress: TerminalProgress | None = None
) -> EngineActionResult:
    step_ctx = progress.step if progress is not None else null_step
    os_name = _norm_os()
    existing = shutil.which("ollama")
    action: Literal["install", "update", "dry-run"] = (
        "dry-run" if dry_run else ("update" if existing else "install")
    )

    if os_name == "macos":
        if shutil.which("brew"):
            cmd = ["brew", "upgrade" if existing else "install", "ollama"]
            if dry_run:
                return EngineActionResult(
                    ok=True, engine="ollama", action="dry-run", steps=[f"Would run: {' '.join(cmd)}"]
                )
            with step_ctx(f"Running {' '.join(cmd)}"):
                rc, _, err = _run_cmd(cmd, timeout=300.0)
            if rc != 0:
                return EngineActionResult(ok=False, engine="ollama", action=action, error=err)
            return EngineActionResult(
                ok=True,
                engine="ollama",
                action=action,
                binary_path=shutil.which("ollama") or "",
                steps=[f"Completed: {' '.join(cmd)}"],
            )
        return EngineActionResult(
            ok=False,
            engine="ollama",
            action=action,
            error="Install Homebrew or download Ollama from https://ollama.com/download/mac",
        )

    if os_name == "win":
        if shutil.which("winget"):
            cmd = [
                "winget",
                "upgrade" if existing else "install",
                "--id",
                "Ollama.Ollama",
                "-e",
                "--accept-source-agreements",
                "--accept-package-agreements",
            ]
            if dry_run:
                return EngineActionResult(
                    ok=True, engine="ollama", action="dry-run", steps=[f"Would run: {' '.join(cmd)}"]
                )
            with step_ctx("Installing Ollama via winget"):
                rc, _, err = _run_cmd(cmd, timeout=300.0)
            if rc != 0:
                return EngineActionResult(ok=False, engine="ollama", action=action, error=err)
            return EngineActionResult(
                ok=True,
                engine="ollama",
                action=action,
                binary_path=shutil.which("ollama") or "",
                steps=[f"Completed: {' '.join(cmd)}"],
            )
        return EngineActionResult(
            ok=False,
            engine="ollama",
            action=action,
            error="winget not found; download Ollama from https://ollama.com/download/windows",
        )

    # Linux
    if dry_run:
        return EngineActionResult(
            ok=True,
            engine="ollama",
            action="dry-run",
            steps=["Would run: curl -fsSL https://ollama.com/install.sh | sh"],
        )
    with step_ctx("Installing Ollama"):
        rc, _, err = _run_cmd(["sh", "-c", "curl -fsSL https://ollama.com/install.sh | sh"], timeout=300.0)
    if rc != 0:
        return EngineActionResult(ok=False, engine="ollama", action=action, error=err)
    return EngineActionResult(
        ok=True,
        engine="ollama",
        action=action,
        binary_path=shutil.which("ollama") or "",
        steps=["Installed/updated Ollama via official install script"],
    )
