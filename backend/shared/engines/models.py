"""Engine manager constants, Pydantic schemas, and smoke-check markers."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from backend.shared.models import GpuDevice
from backend.shared.runtime_manifest import ComponentUpdateInfo, EngineChannel

EngineBackend = Literal["auto", "cuda", "rocm", "vulkan", "sycl", "metal", "cpu"]
EngineTarget = Literal["llama.cpp", "ollama", "sd.cpp", "mlx-lm", "strata"]

LLAMA_RELEASES_API = "https://api.github.com/repos/ggml-org/llama.cpp/releases"
SD_RELEASES_API = "https://api.github.com/repos/leejet/stable-diffusion.cpp/releases"
MLX_LM_PYPI_API = "https://pypi.org/pypi/mlx-lm/json"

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
