"""Node telemetry, model inventory, KV cache, and storage schemas."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

NodeRole = Literal["gpu", "unified", "cpu"]
EngineKind = Literal["llama-server", "ollama", "mlx-lm", "strata", "openai", "unknown"]
MediaEngineKind = Literal["sd-server", "comfyui", "openai-images", "jeveration", "none"]
MediaKind = Literal["image", "video"]
JeverationTask = Literal[
    "t2i", "hed", "depth", "colorize", "anime", "ghibli", "watercolor", "dense"
]
GpuVendor = Literal["nvidia", "amd", "intel", "apple", "other"]


ModelKind = Literal["llm", "embed", "image-gen", "video-gen", "audio", "component"]


class LoadedModel(BaseModel):
    id: str
    status: Literal["loaded", "loading", "unloaded"] = "unloaded"
    capabilities: list[str] = Field(default_factory=list)
    verified_capabilities: list[str] = Field(default_factory=list)
    capability_source: Literal["discovered", "verified"] = "discovered"
    size_bytes: int | None = None
    params_b: float | None = None
    quant: str | None = None
    model_kind: ModelKind = "llm"
    is_component: bool = False
    loading_since_ts: float | None = None
    loading_stalled: bool = False
    last_load_ms: float | None = None
    last_load_kind: Literal["cold", "warm"] | None = None
    downloaded_at: float | None = None


class GpuProcess(BaseModel):
    pid: int
    name: str
    vram_mb: float
    is_llm: bool = False
    gpu_index: int = 0
    gpu_bus_id: str | None = None


class GpuDevice(BaseModel):
    index: int = 0
    vendor: GpuVendor = "other"
    name: str
    bus_id: str | None = None
    vram_total_mb: float = 0.0
    vram_used_mb: float = 0.0
    vram_free_mb: float = 0.0
    util_percent: float = 0.0
    temp_c: float | None = None
    non_llm_vram_mb: float = 0.0
    is_unified: bool = False
    backend_hint: str = ""


class NodeTelemetry(BaseModel):
    node_id: str
    role: NodeRole = "gpu"
    platform: str
    timestamp: float
    online: bool = True
    version: str = ""
    cpu_percent: float = 0.0
    ram_total_mb: float = 0.0
    ram_used_mb: float = 0.0
    ram_available_mb: float = 0.0
    gpu_name: str | None = None
    vram_total_mb: float = 0.0
    vram_used_mb: float = 0.0
    vram_free_mb: float = 0.0
    gpu_util_percent: float = 0.0
    gpu_temp_c: float | None = None
    gpu_processes: list[GpuProcess] = Field(default_factory=list)
    non_llm_vram_mb: float = 0.0
    gpus: list[GpuDevice] = Field(default_factory=list)
    gpu_count: int = 0
    gpu_vendors: list[str] = Field(default_factory=list)
    recommended_backend: str = ""
    storage_path: str = ""
    storage_mounted: bool = True
    storage_total_gb: float = 0.0
    storage_free_gb: float = 0.0
    engine: EngineKind = "unknown"
    engine_healthy: bool = False
    engine_url: str = ""
    engine_error: str = ""
    media_engine: MediaEngineKind = "none"
    media_healthy: bool = False
    media_url: str = ""
    media_models: list[str] = Field(default_factory=list)
    context_length: int | None = None
    tools_enabled: bool = False
    workspace_root: str = ""
    cmd_sandbox: str = ""
    models: list[LoadedModel] = Field(default_factory=list)
    strata_installed: bool = False
    strata_healthy: bool = False
    strata_active_model: str = ""
    strata_models: list[LoadedModel] = Field(default_factory=list)
    mlx_installed: bool = False
    mlx_healthy: bool = False
    mlx_active_model: str = ""
    mlx_models: list[LoadedModel] = Field(default_factory=list)
    jeveration_healthy: bool = False
    colibri_healthy: bool = False
    kv_cache_keys: list[str] = Field(default_factory=list)
    kv_slots_total: int = 1
    engine_build: str = ""


class NodeStatus(BaseModel):
    node_id: str
    display_name: str
    role: NodeRole = "gpu"
    yield_on_gaming: bool = False
    yield_gpu_indices: list[int] = Field(default_factory=list)
    agent_url: str
    engine_url: str
    media_url: str = ""
    online: bool = False
    poll_failures: int = 0
    poll_successes: int = 0
    ever_online: bool = Field(default=False, exclude=True)
    latency_ms: float = 0.0
    in_flight: int = 0
    last_splitch_work_ts: float = Field(default=0.0, exclude=True)
    yield_until_ts: float = 0.0
    consecutive_failures: int = 0
    circuit_open_until: float = 0.0
    reserved_vram_mb: float = 0.0
    active_model_slots: dict[str, int] = Field(default_factory=dict)
    busy_reason: str | None = None
    telemetry: NodeTelemetry | None = None


class NodeRegisterRequest(BaseModel):
    id: str
    display_name: str
    role: NodeRole = "gpu"
    yield_on_gaming: bool = False
    yield_gpu_indices: list[int] = Field(default_factory=list)
    agent_url: str
    engine_url: str
    media_url: str = ""
    storage_path: str = ""
    csr_pem: str = ""


class NodeRegisterResponse(NodeStatus):
    """Returned only by POST /api/nodes so CA-signed certs are never stored in ClusterState."""

    agent_cert_pem: str | None = None
    ca_bundle_pem: str | None = None


class NodeUpdateRequest(BaseModel):
    display_name: str | None = None
    role: NodeRole | None = None
    yield_on_gaming: bool | None = None
    yield_gpu_indices: list[int] | None = None
    agent_url: str | None = None
    engine_url: str | None = None
    media_url: str | None = None


class AliasConfig(BaseModel):
    alias: str
    task_kind: Literal["chat", "code", "fim", "embed", "vision", "image", "video"] = "chat"
    primary_node: str
    primary_model: str
    fallback_node: str | None = None
    fallback_model: str | None = None
    managed_by: Literal["auto", "manual"] = "manual"
    auto_score: float | None = None
    auto_reason: str | None = None


class ControlState(BaseModel):
    gaming_mode: bool = False
    force_node: str = "auto"


class UiThemeConfig(BaseModel):
    scheme: Literal["system", "dark", "light"] = "system"
    accent: str = ""
    surface: Literal["default", "oled", "slate", "charcoal"] = "default"
    resolved_light: bool = False
    updated_at: float = 0.0


class UiThemeUpdate(BaseModel):
    scheme: Literal["system", "dark", "light"] | None = None
    accent: str | None = None
    surface: Literal["default", "oled", "slate", "charcoal"] | None = None
    resolved_light: bool | None = None


class TraceEntry(BaseModel):
    id: str
    timestamp: float
    endpoint: str
    requested_model: str
    resolved_node: str
    resolved_model: str
    fallback_reason: str | None = None
    status_code: int
    stream: bool = False
    ttft_ms: float | None = None
    duration_ms: float
    prompt_tokens: int = 0
    completion_tokens: int = 0
    tokens_per_sec: float | None = None
    attempts: int = 1
    est_vram_mb: float | None = None
    route_latency_ms: float | None = None
    skip_reasons: dict[str, str] = Field(default_factory=dict)
    owner: str = "local"
    error: str | None = None


class ClusterEvent(BaseModel):
    id: str
    timestamp: float
    kind: Literal[
        "gaming_yield",
        "circuit_open",
        "failover",
        "node_offline",
        "node_online",
        "auto_aliases_updated",
        "model_load",
    ]
    node_id: str
    detail: str = ""


class TraceSummary(BaseModel):
    window_s: int
    total_requests: int = 0
    error_count: int = 0
    error_rate: float = 0.0
    failover_count: int = 0
    failover_rate: float = 0.0
    ttft_p50_ms: float | None = None
    ttft_p95_ms: float | None = None
    avg_tps: float | None = None
    total_completion_tokens: int = 0
    total_prompt_tokens: int = 0
    by_node: dict[str, dict[str, Any]] = Field(default_factory=dict)
    by_model: dict[str, dict[str, Any]] = Field(default_factory=dict)
    recent_events: list[ClusterEvent] = Field(default_factory=list)


class UpdateSummary(BaseModel):
    update_available: bool = False
    behind_count: int = 0
    local_sha: str = ""
    remote_sha: str = ""
    remote_version: str = ""
    checked_at: float = 0.0
    engine_update_available: bool = False
    runtime_update_available: bool = False
    engine_backend_mismatch: bool = False
    installed_engine_backend: str = ""
    recommended_engine_backend: str = ""
    latest_llama_tag: str = ""
    component_updates: list[dict[str, Any]] = Field(default_factory=list)


class DashboardSnapshot(BaseModel):
    version: str
    uptime_s: float
    control: ControlState
    theme: UiThemeConfig = Field(default_factory=UiThemeConfig)
    nodes: list[NodeStatus]
    aliases: list[AliasConfig]
    deleted_aliases: list[str] = Field(default_factory=list)
    traces: list[TraceEntry]
    update_summary: UpdateSummary | None = None


class ControlUpdate(BaseModel):
    gaming_mode: bool | None = None
    force_node: str | None = None


class ModelActionRequest(BaseModel):
    model: str


# ── Models Management Schemas ────────────────────────────────────────────────


class ModelShardInfo(BaseModel):
    filename: str
    size_gb: float = 0.0


class LocalModelFile(BaseModel):
    filename: str
    path: str
    size_gb: float
    managed: bool = True
    format: Literal["gguf", "mlx"] = "gguf"
    shard_count: int = 1
    shards_present: int = 1
    incomplete_shards: bool = False
    shard_files: list[str] = Field(default_factory=list)
    shards: list[ModelShardInfo] = Field(default_factory=list)
    capabilities: list[str] = Field(default_factory=list)
    verified_capabilities: list[str] = Field(default_factory=list)
    capability_source: Literal["discovered", "verified"] = "discovered"
    model_kind: ModelKind = "llm"
    is_component: bool = False
    params_b: float | None = None
    quant: str | None = None
    source_label: str | None = None


class DownloadJob(BaseModel):
    id: str
    node_id: str
    repo_id: str
    filename: str
    status: Literal["downloading", "completed", "failed"] = "downloading"
    downloaded_bytes: int = 0
    total_bytes: int = 0
    percent: float = 0.0
    speed_bytes_per_sec: float = 0.0
    protocol: str = ""
    error: str | None = None


class NodeModelInventory(BaseModel):
    node_id: str
    storage_path: str
    files: list[LocalModelFile] = Field(default_factory=list)
    downloads: list[DownloadJob] = Field(default_factory=list)


class PullModelRequest(BaseModel):
    node_id: str = ""
    repo_id: str
    filename: str = ""
    format: Literal["gguf", "mlx", "strata"] = "gguf"
    shard_files: list[str] = Field(default_factory=list)
    mmproj_filename: str = ""


class HfRepoResult(BaseModel):
    repo_id: str
    downloads: int = 0
    likes: int = 0
    trending_score: float = 0.0
    last_modified: str | None = None
    created_at: str | None = None
    pipeline_tag: str | None = None
    license: str | None = None
    param_size: str | None = None
    parameters_b: float | None = None
    architecture: str | None = None
    context_length: int | None = None
    est_min_gb: float | None = None
    est_q4_gb: float | None = None
    fits_nodes: list[str] = Field(default_factory=list)
    gguf_count: int = 0
    gated: bool = False
    capabilities: list[str] = Field(default_factory=list)


class HfGgufFile(BaseModel):
    filename: str
    size_bytes: int
    size_gb: float
    quant: str
    fits_nodes: list[str] = Field(default_factory=list)
    fits_single_gpu_nodes: list[str] = Field(default_factory=list)
    fits_multi_gpu_nodes: list[str] = Field(default_factory=list)
    shard_count: int = 1
    shard_files: list[str] = Field(default_factory=list)
    shards: list[ModelShardInfo] = Field(default_factory=list)
    mmproj_filename: str | None = None
    mmproj_size_gb: float | None = None


class HfRepoDetails(BaseModel):
    repo_id: str
    description: str = ""
    description_truncated: bool = False
    base_model: str | None = None
    architecture: str | None = None
    context_length: int | None = None
    parameters_b: float | None = None
    license: str | None = None
    tags: list[str] = Field(default_factory=list)
    files: list[HfGgufFile] = Field(default_factory=list)


# ── Skills Management Schemas ────────────────────────────────────────────────



LlamaKvCacheType = Literal[
    "f16", "bf16", "f8_e4m3", "q8_0", "q5_0", "q5_1", "q4_0", "q4_1", "iq4_nl"
]


class EngineRuntimeConfig(BaseModel):
    ctx_size: int = Field(default=32768, ge=1024, le=1048576)
    cache_type_k: LlamaKvCacheType = "q8_0"
    cache_type_v: LlamaKvCacheType = "q8_0"
    flash_attn: bool = True
    fit_mode: bool = True
    kv_offload: Literal["vram", "ram"] = "vram"
    mlx_kv_bits: Literal[0, 4, 8] = 0
    mlx_quantized_kv_start: int = Field(default=512, ge=0, le=65536)
    models_max: int = Field(default=1, ge=1, le=16)
    sleep_idle_seconds: int = Field(default=600, ge=0, le=86400)
    parallel: int = Field(default=1, ge=1, le=32)
    kv_paging_enabled: bool = True
    cache_ram_mib: int = Field(default=8192, ge=0, le=262144)
    slot_save_path: str = ""
    apply_restart: bool = False
    supported: bool = True
    unit_name: str = ""
    override_path: str = ""


KvCacheEntryKind = Literal["conv", "prefix", "branch", "evict", "other"]


class KvCacheEntry(BaseModel):
    key: str
    model: str = ""
    filename: str
    size_bytes: int = 0
    n_tokens: int = 0
    updated_at: float = 0.0
    kind: KvCacheEntryKind = "other"
    prefix_hash: str = ""


class NodeKvCacheStatus(BaseModel):
    node_id: str
    enabled: bool = True
    engine: str = ""
    engine_build: str = ""
    context_length: int = 0
    slots_total: int = 1
    mlx_prompt_cache: bool = False
    strata_kv_supported: bool = False
    cache_dir: str = ""
    budget_bytes: int = 16 * 1024 * 1024 * 1024
    total_bytes: int = 0
    total_files: int = 0
    hits: int = 0
    saves: int = 0
    restores: int = 0
    last_save_ms: float | None = None
    last_restore_ms: float | None = None
    entries: list[KvCacheEntry] = Field(default_factory=list)


class KvSlotSaveRequest(BaseModel):
    key: str = Field(min_length=1, max_length=128)
    model: str = ""
    slot_id: int = Field(default=0, ge=0, le=64)
    kind: KvCacheEntryKind | None = None
    prefix_hash: str = ""


class KvSlotRestoreRequest(BaseModel):
    key: str = Field(min_length=1, max_length=128)
    model: str = ""
    slot_id: int = Field(default=0, ge=0, le=64)
    cold_disk: bool = False


class KvSlotForkRequest(BaseModel):
    source_key: str = Field(min_length=1, max_length=128)
    target_key: str = Field(min_length=1, max_length=128)
    model: str = ""
    kind: KvCacheEntryKind = "branch"


class KvMigrateRequest(BaseModel):
    source_node_id: str = Field(min_length=1, max_length=64)
    target_node_id: str = Field(min_length=1, max_length=64)
    key: str = Field(min_length=1, max_length=128)
    target_key: str = ""
    model: str = ""


class KvMigrateResponse(BaseModel):
    ok: bool
    source_node_id: str
    target_node_id: str
    key: str
    target_key: str = ""
    model: str = ""
    size_bytes: int = 0
    n_tokens: int = 0
    elapsed_ms: float = 0.0
    detail: str = ""


class KvSlotActionResponse(BaseModel):
    ok: bool
    action: Literal["save", "restore", "fork", "import", "migrate", "delete", "clear"]
    key: str = ""
    model: str = ""
    filename: str = ""
    size_bytes: int = 0
    n_tokens: int = 0
    elapsed_ms: float = 0.0
    cold_disk_applied: bool = False
    detail: str = ""


class KvRecipeSpec(BaseModel):
    label: str = ""
    cache_type_k: LlamaKvCacheType = "q8_0"
    cache_type_v: LlamaKvCacheType = "q8_0"
    kv_offload: Literal["vram", "ram"] = "vram"
    mlx_kv_bits: Literal[0, 4, 8] = 0


class KvBenchRequest(BaseModel):
    node_id: str = Field(min_length=1, max_length=64)
    models: list[str] = Field(default_factory=list)
    preset: Literal["ceiling", "compression-shootout", "multi-model"] = "ceiling"
    contexts: list[int] = Field(default_factory=lambda: [8192, 32768, 65536])
    kv_recipes: list[KvRecipeSpec] = Field(default_factory=list)
    cold_disk: bool = True
    allow_engine_reconfigure: bool = False
    keep_snapshots: bool = False
    needles_per_rung: int = Field(default=3, ge=1, le=5)


class KvNeedleCheck(BaseModel):
    depth_pct: int
    expected: str
    matched: bool


class KvVramSample(BaseModel):
    t_ms: float
    vram_used_mb: float
    gpu_util_pct: float = 0.0
    phase: str = ""


class KvBenchRungResult(BaseModel):
    node_id: str
    engine: str = ""
    model: str
    recipe_label: str = ""
    target_ctx: int
    exact_prompt_tokens: int = 0
    status: Literal[
        "ok",
        "oom",
        "spill",
        "truncated",
        "recall_collapse",
        "skipped_ctx_limit",
        "error",
    ] = "ok"
    cold_ttft_ms: float | None = None
    pp_tok_s: float | None = None
    tg_tok_s: float | None = None
    kv_supported: bool = False
    kv_save_ms: float | None = None
    kv_restore_ms: float | None = None
    warm_ttft_ms: float | None = None
    total_resume_ms: float | None = None
    speedup_x: float | None = None
    kv_blob_bytes: int = 0
    nvme_read_mb_s: float | None = None
    cold_disk_applied: bool = False
    vram_peak_mb: float = 0.0
    vram_floor_mb: float = 0.0
    vram_evicted_confirmed: bool = False
    needles: list[KvNeedleCheck] = Field(default_factory=list)
    needles_passed: int = 0
    needles_total: int = 0
    negative_ctrl_passed: bool | None = None
    error: str | None = None


class KvBenchProfileSummary(BaseModel):
    node_id: str
    engine: str = ""
    model: str
    recipe_label: str = ""
    max_fit_ctx: int = 0
    spill_ctx: int | None = None
    oom_ctx: int | None = None
    kv_mb_per_1k_tokens: float = 0.0
    break_even_ctx: int | None = None
    pp_tok_s: float = 0.0
    tg_tok_s: float = 0.0
    peak_vram_mb: float = 0.0
    recall_pct: float = 0.0
    updated_at: float = 0.0


class KvBenchReport(BaseModel):
    id: str
    timestamp: float
    node_id: str
    preset: str = "ceiling"
    run_nonce: str = ""
    splitch_version: str = ""
    engine_build: str = ""
    gpu_name: str = ""
    rungs: list[KvBenchRungResult] = Field(default_factory=list)
    profiles: list[KvBenchProfileSummary] = Field(default_factory=list)
    recommended_recipe: str = ""
    timeline: list[dict[str, Any]] = Field(default_factory=list)


class StorageUsageResponse(BaseModel):
    storage_path: str
    free_gb: float = 0.0
    models_gb: float = 0.0
    partial_gb: float = 0.0
    cache_gb: float = 0.0
    partial_count: int = 0
    cache_entries: int = 0


class StorageCleanResponse(BaseModel):
    removed_files: int = 0
    freed_gb: float = 0.0

