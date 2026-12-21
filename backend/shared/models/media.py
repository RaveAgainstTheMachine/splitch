"""Media generation, Jeveration, and SD/ComfyUI engine schemas."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from .telemetry import (
    DownloadJob,
    JeverationTask,
    LocalModelFile,
    MediaEngineKind,
    MediaKind,
    NodeRole,
)


class MediaOutputArtifact(BaseModel):
    label: str
    filename: str
    file_url: str
    mime_type: str = "image/png"


class MediaGenerateRequest(BaseModel):
    kind: MediaKind = "image"
    prompt: str = Field(..., min_length=1, max_length=8000)
    negative_prompt: str = Field(default="", max_length=4000)
    node_id: str = "auto"
    model: str = ""
    engine: MediaEngineKind | None = None
    jeveration_task: JeverationTask | None = None
    from_photo: bool = False
    width: int = Field(default=1024, ge=128, le=2048)
    height: int = Field(default=1024, ge=128, le=2048)
    steps: int = Field(default=20, ge=1, le=150)
    cfg_scale: float = Field(default=7.0, ge=0.0, le=30.0)
    seed: int | None = None
    frames: int = Field(default=16, ge=2, le=240)
    fps: int = Field(default=8, ge=1, le=60)
    init_image: str | None = None
    strength: float = Field(default=0.7, ge=0.05, le=1.0)
    evict_llm_vram: bool = True
    workflow_json: str | None = None


class MediaJob(BaseModel):
    id: str
    kind: MediaKind = "image"
    status: Literal["queued", "evicting_vram", "running", "completed", "error"] = "queued"
    progress: int = 0
    stage: str = ""
    prompt: str = ""
    negative_prompt: str = ""
    node_id: str = ""
    media_engine: MediaEngineKind = "none"
    model: str = ""
    width: int = 1024
    height: int = 1024
    steps: int = 20
    cfg_scale: float = 7.0
    seed: int | None = None
    frames: int = 16
    fps: int = 8
    filename: str | None = None
    file_url: str | None = None
    mime_type: str | None = None
    extra_outputs: list[MediaOutputArtifact] = Field(default_factory=list)
    duration_ms: float | None = None
    error: str | None = None
    created_at: float
    completed_at: float | None = None


class NodeJeverationStatus(BaseModel):
    node_id: str
    cuda_available: bool = False
    installed: bool = False
    weights_ready: bool = False
    running: bool = False
    healthy: bool = False
    port: int = 8084
    install_in_progress: bool = False
    install_step: str = ""
    weights_downloading: bool = False
    error: str | None = None
    vram_used_mb: float = 0.0
    active_downloads: list[DownloadJob] = Field(default_factory=list)


class StartJeverationRequest(BaseModel):
    port: int = Field(default=8084, ge=1024, le=65535)
    load_source_decoder: bool = True
    evict_primary_models: bool = True


class MediaBackendNode(BaseModel):
    node_id: str
    display_name: str
    role: NodeRole
    online: bool
    media_engine: MediaEngineKind
    media_healthy: bool
    media_url: str
    media_models: list[str] = Field(default_factory=list)
    vram_free_mb: float = 0.0
    vram_total_mb: float = 0.0
    busy_reason: str | None = None


class NodeMediaEngineStatus(BaseModel):
    node_id: str
    sd_installed: bool = False
    sd_binary: str = ""
    sd_version: str = ""
    sd_backend: str = ""
    sd_managed_running: bool = False
    sd_running_model: str = ""
    sd_error: str | None = None
    install_in_progress: bool = False
    install_step: str = ""
    media_engine: MediaEngineKind = "none"
    media_healthy: bool = False
    media_url: str = ""
    local_media_models: list[LocalModelFile] = Field(default_factory=list)
    active_downloads: list[DownloadJob] = Field(default_factory=list)


class StartMediaEngineRequest(BaseModel):
    model_file: str = Field(..., min_length=1, max_length=256)
    port: int = Field(default=8082, ge=1024, le=65535)
    vae: str = Field(default="", max_length=256)
    t5xxl: str = Field(default="", max_length=256)
    clip_l: str = Field(default="", max_length=256)
    llm: str = Field(default="", max_length=256)


class SdCliVideoRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=8000)
    negative_prompt: str = ""
    model_file: str = Field(default="", max_length=256)
    width: int = Field(default=832, ge=128, le=1920)
    height: int = Field(default=480, ge=128, le=1920)
    steps: int = Field(default=20, ge=1, le=100)
    cfg_scale: float = Field(default=6.0, ge=0.0, le=30.0)
    seed: int = 42
    frames: int = Field(default=17, ge=5, le=241)
    fps: int = Field(default=16, ge=1, le=60)


class MediaHfFile(BaseModel):
    filename: str
    size_gb: float = 0.0
    format: Literal["gguf", "safetensors"] = "safetensors"


class MediaHfRepoResult(BaseModel):
    repo_id: str
    downloads: int = 0
    likes: int = 0
    pipeline_tag: str = ""
    last_modified: str | None = None
    gated: bool = False
    file_count: int = 0


class InstallMediaEngineRequest(BaseModel):
    backend: Literal["auto", "cuda", "rocm", "vulkan", "sycl", "metal", "cpu"] = "auto"
    force: bool = False


class OpenAIImageRequest(BaseModel):
    model: str = "auto"
    prompt: str = Field(..., min_length=1, max_length=8000)
    n: int = Field(default=1, ge=1, le=4)
    size: str = "1024x1024"
    response_format: Literal["url", "b64_json"] = "b64_json"
    negative_prompt: str = ""
    steps: int = Field(default=20, ge=1, le=150)
    cfg_scale: float = Field(default=7.0, ge=0.0, le=30.0)
    seed: int | None = None
    node_id: str = "auto"
    evict_llm_vram: bool = True


class OpenAIVideoRequest(BaseModel):
    model: str = "auto"
    prompt: str = Field(..., min_length=1, max_length=8000)
    negative_prompt: str = ""
    size: str = "768x512"
    frames: int = Field(default=16, ge=2, le=240)
    fps: int = Field(default=8, ge=1, le=60)
    steps: int = Field(default=20, ge=1, le=150)
    cfg_scale: float = Field(default=6.0, ge=0.0, le=30.0)
    seed: int | None = None
    init_image: str | None = None
    node_id: str = "auto"
    evict_llm_vram: bool = True
    workflow_json: str | None = None


# ── Runtime Settings, Client Connect & Node Provisioning Schemas ─────────────

