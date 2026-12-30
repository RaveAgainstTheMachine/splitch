"""
Splitch Hardware-Aware Inference Engine Manager (`llama.cpp` / `sd.cpp` / `mlx-lm` / `ollama`).

Re-exports the complete public and internal engine manager API for backward compatibility
across CLI, router, agent, desktop, and test callers.
"""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys

import httpx

from backend.shared.runtime_manifest import (
    TESTED_ENGINE_VERSIONS,
    ComponentUpdateInfo,
    EngineChannel,
)

from .common import (
    _compare_build_tags,
    _download_file,
    _engine_lib_env,
    _engine_meta_path,
    _extract_asset_sha256,
    _find_binary_in_dir,
    _managed_llama_dir,
    _managed_mlx_dir,
    _managed_sd_dir,
    _mlx_meta_path,
    _norm_arch,
    _norm_os,
    _parse_ver_tuple,
    _reset_windows_dir_acls,
    _run_cmd,
    _sd_meta_path,
    _stop_windows_managed_engine_procs,
    _write_named_shim,
    detect_engine_hardware,
    list_supported_backends_for_host,
    parse_llama_build_tag,
    read_engine_meta,
    read_mlx_engine_meta,
    read_sd_engine_meta,
    sha256_file,
    write_engine_meta,
    write_mlx_engine_meta,
    write_sd_engine_meta,
)
from .detect import detect_installed_engines, get_engine_status
from .install import install_or_update_engine
from .llama import (
    _write_llama_shim,
    fetch_latest_llama_release,
    install_llama_from_archives,
    select_llama_assets,
    smoke_check_llama_binary,
)
from .mlx_ollama import (
    _install_or_update_mlx,
    _install_or_update_ollama,
    _write_mlx_shim,
    fetch_latest_mlx_version,
)
from .models import (
    _LOADER_ERROR_MARKERS,
    LLAMA_RELEASES_API,
    LLAMA_REQUIRED_FLAGS,
    MLX_LM_PYPI_API,
    SD_RELEASES_API,
    EngineActionResult,
    EngineBackend,
    EngineBinaryInfo,
    EngineStatus,
    EngineTarget,
)
from .sd import (
    fetch_latest_sd_release,
    install_sd_from_archives,
    select_sd_assets,
    smoke_check_sd_binary,
)
from .service import install_llama_service

__all__ = [
    "LLAMA_RELEASES_API",
    "LLAMA_REQUIRED_FLAGS",
    "MLX_LM_PYPI_API",
    "SD_RELEASES_API",
    "TESTED_ENGINE_VERSIONS",
    "_LOADER_ERROR_MARKERS",
    "ComponentUpdateInfo",
    "EngineActionResult",
    "EngineBackend",
    "EngineBinaryInfo",
    "EngineChannel",
    "EngineStatus",
    "EngineTarget",
    "_compare_build_tags",
    "_download_file",
    "_engine_lib_env",
    "_engine_meta_path",
    "_extract_asset_sha256",
    "_find_binary_in_dir",
    "_install_or_update_mlx",
    "_install_or_update_ollama",
    "_managed_llama_dir",
    "_managed_mlx_dir",
    "_managed_sd_dir",
    "_mlx_meta_path",
    "_norm_arch",
    "_norm_os",
    "_parse_ver_tuple",
    "_reset_windows_dir_acls",
    "_run_cmd",
    "_sd_meta_path",
    "_stop_windows_managed_engine_procs",
    "_write_llama_shim",
    "_write_mlx_shim",
    "_write_named_shim",
    "detect_engine_hardware",
    "detect_installed_engines",
    "fetch_latest_llama_release",
    "fetch_latest_mlx_version",
    "fetch_latest_sd_release",
    "get_engine_status",
    "httpx",
    "install_llama_from_archives",
    "install_llama_service",
    "install_or_update_engine",
    "install_sd_from_archives",
    "list_supported_backends_for_host",
    "os",
    "parse_llama_build_tag",
    "platform",
    "read_engine_meta",
    "read_mlx_engine_meta",
    "read_sd_engine_meta",
    "select_llama_assets",
    "select_sd_assets",
    "sha256_file",
    "shutil",
    "smoke_check_llama_binary",
    "smoke_check_sd_binary",
    "subprocess",
    "sys",
    "write_engine_meta",
    "write_mlx_engine_meta",
    "write_sd_engine_meta",
]
