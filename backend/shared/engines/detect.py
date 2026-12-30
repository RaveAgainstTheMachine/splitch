"""Installed engine discovery and cross-engine status reporting."""

from __future__ import annotations

import os
import platform
import shutil
import sys
from pathlib import Path

import httpx

from backend.router.config import default_data_root
from backend.shared.engines.common import (
    _compare_build_tags,
    _find_binary_in_dir,
    _managed_llama_dir,
    _managed_mlx_dir,
    _managed_sd_dir,
    _norm_arch,
    _norm_os,
    _run_cmd,
    detect_engine_hardware,
    list_supported_backends_for_host,
    parse_llama_build_tag,
    read_engine_meta,
    read_mlx_engine_meta,
    read_sd_engine_meta,
)
from backend.shared.engines.llama import fetch_latest_llama_release, select_llama_assets
from backend.shared.engines.mlx_ollama import fetch_latest_mlx_version
from backend.shared.engines.models import EngineBackend, EngineBinaryInfo, EngineStatus
from backend.shared.engines.sd import fetch_latest_sd_release
from backend.shared.gpu_probe import detect_gpus_sync
from backend.shared.runtime_manifest import (
    TESTED_ENGINE_VERSIONS,
    ComponentUpdateInfo,
    EngineChannel,
    detect_managed_runtimes,
    is_semver_older,
    resolve_engine_channel,
    resolve_target_engine_version,
)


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
