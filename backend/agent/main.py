"""
splitch-agent (:8090)
Cross-platform per-node hardware + inference engine telemetry, GGUF storage,
client config/skills sync, and opt-in workspace-sandboxed tool runner.
Strictly non-blocking on HTTP hot paths: background loop refreshes cached snapshot.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import os
import platform
import re
import shlex
import shutil
import subprocess  # noqa: F401
import sys
import time
import uuid
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

import httpx
import psutil
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from backend.agent.colibri_routes import build_colibri_agent_router, colibri_manager
from backend.agent.downloads import (
    DownloadSpeedTracker as _DownloadSpeedTracker,  # noqa: F401
)
from backend.agent.downloads import (
    download_xet_mlx as _download_xet_mlx,  # noqa: F401
)
from backend.agent.downloads import (
    download_xet_single as _download_xet_single,  # noqa: F401
)
from backend.agent.downloads import (
    make_job_tqdm as _make_job_tqdm,  # noqa: F401
)
from backend.agent.downloads import (
    resolve_hf_protocol as _resolve_hf_protocol,  # noqa: F401
)
from backend.agent.downloads import (
    run_hf_download as _run_hf_download_impl,
)
from backend.agent.downloads import (
    run_hf_mlx_download as _run_hf_mlx_download_impl,
)
from backend.agent.engine_config_routes import (
    apply_engine_runtime_config as _apply_engine_runtime_config_impl,
)
from backend.agent.engine_config_routes import (
    build_engine_config_router,
)
from backend.agent.engine_config_routes import (
    read_engine_runtime_config as _read_engine_runtime_config_impl,
)
from backend.agent.engine_config_routes import (
    scan_storage_usage as _scan_storage_usage_impl,
)
from backend.agent.engine_config_routes import (
    strip_llama_managed_flags as _strip_llama_managed_flags,  # noqa: F401
)
from backend.agent.jeveration_routes import (
    build_jeveration_agent_router,
    probe_jeveration_health,
)
from backend.agent.kv_routes import (
    build_kv_agent_router,
    configured_kv_slots,
    detected_engine_build,
    kv_cache_dir,
)
from backend.agent.media_routes import (
    build_media_agent_router,
)
from backend.agent.media_routes import (
    build_media_status_snapshot as _build_media_status_snapshot,
)
from backend.agent.media_routes import (
    build_sd_model_args as _build_sd_model_args,  # noqa: F401
)
from backend.agent.media_routes import (
    find_first_media_match as _find_first_media_match,  # noqa: F401
)
from backend.agent.media_routes import (
    resolve_media_file as _resolve_media_file,  # noqa: F401
)
from backend.agent.media_routes import (
    scan_local_media_models as _scan_local_media_models_impl,
)
from backend.agent.mlx_routes import (
    build_mlx_agent_router,
    mlx_model_action,
    resolve_mlx_python,
    stop_mlx_sidecar,
)
from backend.agent.model_files import (
    GGUF_SHARD_RE as _GGUF_SHARD_RE,
)
from backend.agent.model_files import (
    ModelInventoryCache,
)
from backend.agent.model_files import (
    collapse_gguf_shards as _collapse_gguf_shards,  # noqa: F401
)
from backend.agent.model_files import (
    resolve_hf_hub_cache_dirs as _resolve_hf_hub_cache_dirs,  # noqa: F401
)
from backend.agent.model_files import (
    scan_local_ggufs as _scan_local_ggufs_impl,
)
from backend.agent.model_files import (
    scan_local_mlx_models as _scan_local_mlx_models_impl,
)
from backend.agent.strata_routes import (
    build_strata_agent_router,
)
from backend.agent.strata_routes import (
    build_strata_status_snapshot as _build_strata_status_snapshot,
)
from backend.agent.sync import (
    merge_client_config as _merge_client_config,
)
from backend.agent.sync import (
    sync_skills_to_dir as _sync_skills_to_dir,
)
from backend.agent.sync import (
    write_mcp_script,
)
from backend.agent.system_ops_routes import build_system_ops_agent_router
from backend.agent.tools import (
    MUTATING_WORKSPACE_TOOLS as _MUTATING_WORKSPACE_TOOLS,
)
from backend.agent.tools import (
    detect_effective_sandbox,
    exec_fs_tool,
    list_workspace_dirs,
    resolve_workspace_path,
    run_post_edit_verification,
    run_sandboxed_shell_command,
)
from backend.agent.workspace_acl import require_workspace_acl, required_level_for_tool
from backend.agent.workspace_git import (
    create_git_checkpoint,
    create_git_worktree,
    get_git_commit_detail,
    get_git_diff,
    get_git_graph,
    get_git_status,
    get_worktree_diff,
    git_commit,
    git_discard_paths,
    git_stage_paths,
    git_unstage_paths,
    list_workspace_tree,
    merge_git_worktree,
    read_workspace_file,
    remove_git_worktree,
    restore_git_checkpoint,
    run_git_sync,
    search_workspace_files,
)
from backend.router.config import default_data_root
from backend.shared.engines import (
    detect_installed_engines,  # noqa: F401
    install_or_update_engine,  # noqa: F401
)
from backend.shared.gpu_probe import (
    LLM_PROCESS_TOKENS,  # noqa: F401
    collect_all_gpus,
    summarize_gpus,
)
from backend.shared.gpu_probe import (
    parse_nvidia_pmon as _parse_pmon,  # noqa: F401
)
from backend.shared.mcp_stdio import (
    build_stdio_mcp_env,
    run_stdio_mcp_call,
    run_stdio_mcp_list_tools,
)
from backend.shared.model_capabilities import (
    classify_model_kind,  # noqa: F401
    infer_model_capabilities,  # noqa: F401
    is_mmproj_filename,
)
from backend.shared.models import (
    AgentMcpExecRequest,
    AgentMcpExecResponse,
    AgentRollbackRequest,
    AgentsMdPayload,
    AgentsMdWriteRequest,
    AgentUpdateRequest,
    ClientConfigSyncRequest,
    DownloadJob,
    EngineKind,
    EngineRuntimeConfig,
    GitActionResponse,
    GitCheckpointCreateRequest,
    GitCheckpointCreateResponse,
    GitCheckpointRestoreRequest,
    GitCheckpointRestoreResponse,
    GitCommitDetailResponse,
    GitCommitRequest,
    GitDiffResponse,
    GitGraphResponse,
    GitPathsRequest,
    GitStatusResponse,
    GitSyncRequest,
    LoadedModel,
    LocalModelFile,
    McpScriptSyncRequest,
    MediaEngineKind,
    ModelActionRequest,
    NodeMediaEngineStatus,
    NodeModelInventory,
    NodeRole,
    NodeStrataStatus,
    NodeTelemetry,
    PullModelRequest,
    SkillSyncPayload,
    StorageUsageResponse,
    StrataJobState,
    ToolExecRequest,
    ToolExecResponse,
    UiThemeConfig,
    WorkspaceDirListing,
    WorkspaceFileContent,
    WorkspaceFileSearchResponse,
    WorkspaceTreeListing,
    WorktreeActionResponse,
    WorktreeCreateRequest,
    WorktreeDiffResponse,
    WorktreeMergeRequest,
)
from backend.shared.secrets import (
    load_ed25519_public_key,
    resolve_secret_value,
    verify_agent_request_ed25519,
    verify_tool_approval_ed25519,
)
from backend.shared.security import (
    DEFAULT_AGENT_NONCE_CACHE,
    DEFAULT_TOOL_NONCE_CACHE,
    is_allowed_host_header,
    is_loopback_host,
    verify_tool_approval,
)
from backend.shared.strata_manager import (
    build_strata_calibrate_cmd,  # noqa: F401
    build_strata_launch_cmd,  # noqa: F401
    get_latest_strata_version,  # noqa: F401
    import_strata_gguf_plan,  # noqa: F401
    install_or_update_strata,  # noqa: F401
    is_strata_update_available,  # noqa: F401
    list_installed_strata_models,  # noqa: F401
    list_strata_presets,  # noqa: F401
    read_strata_engine_meta,  # noqa: F401
    resolve_strata_bin,
    stop_strata_server,  # noqa: F401
    strata_env,  # noqa: F401
)
from backend.shared.tasks import default_supervisor, spawn_bg
from backend.shared.updater import (
    UpdateResult,
    _restart_active_services,
    perform_rollback,
    perform_update,
)
from backend.version import __version__ as VERSION

logger = logging.getLogger("splitch.agent")


def _slugify(raw: str) -> str:
    s = re.sub(r"[^a-z0-9_\-]+", "-", raw.lower()).strip("-")[:32]
    return s or "node"


NODE_ID = os.getenv("SPLITCH_NODE_ID", _slugify(platform.node().split(".")[0] or "local"))
_RAW_ROLE = os.getenv("SPLITCH_NODE_ROLE", "").strip().lower()
NODE_ROLE: NodeRole = (
    _RAW_ROLE  # type: ignore[assignment]
    if _RAW_ROLE in ("gpu", "unified", "cpu")
    else ("unified" if sys.platform == "darwin" else "gpu")
)
ENGINE_URL = os.getenv("SPLITCH_ENGINE_URL", "http://127.0.0.1:8081").rstrip("/")
STRATA_PORT = int(os.getenv("SPLITCH_STRATA_PORT", "8085"))
STRATA_URL = os.getenv("SPLITCH_STRATA_URL", f"http://127.0.0.1:{STRATA_PORT}").rstrip("/")
MLX_PORT = int(os.getenv("SPLITCH_MLX_PORT", "8087"))
MLX_URL = os.getenv("SPLITCH_MLX_URL", f"http://127.0.0.1:{MLX_PORT}").rstrip("/")
JEVERATION_PORT = int(os.getenv("SPLITCH_JEVERATION_PORT", "8084"))
MEDIA_URL = os.getenv("SPLITCH_MEDIA_URL", "").strip().rstrip("/")
def _default_storage_path() -> str:
    env_val = os.getenv("SPLITCH_STORAGE_PATH", "").strip()
    if env_val:
        return env_val
    meta_file = default_data_root() / "install_meta.json"
    if meta_file.is_file():
        with contextlib.suppress(OSError, ValueError):
            meta = json.loads(meta_file.read_text(encoding="utf-8-sig"))
            if isinstance(meta, dict) and str(meta.get("storage_path") or "").strip():
                return str(meta["storage_path"]).strip()
    return str(default_data_root() / "models")


STORAGE_PATH = _default_storage_path()
WORKSPACE_ROOT = os.getenv("SPLITCH_WORKSPACE_ROOT", str(Path.home()))
EXTRA_MODEL_DIRS = [
    p.strip()
    for p in os.getenv("SPLITCH_EXTRA_MODEL_DIRS", "").split(os.pathsep)
    if p.strip()
]
POLL_INTERVAL_S = float(os.getenv("SPLITCH_AGENT_POLL_S", "3.0"))
ENABLE_TOOLS = os.getenv("SPLITCH_ENABLE_TOOLS", "0").strip().lower() in ("1", "true", "yes")
try:
    AGENT_TOKEN = resolve_secret_value(os.getenv("SPLITCH_AGENT_TOKEN", ""), check_permissions=True)
except (OSError, PermissionError, ValueError):
    AGENT_TOKEN = ""
ROUTER_PUBLIC_KEY = None
_RAW_ROUTER_PUB = os.getenv("SPLITCH_ROUTER_PUBLIC_KEY", "").strip()
if not _RAW_ROUTER_PUB:
    with contextlib.suppress(OSError, ValueError, ImportError):
        from backend.shared.cluster_join import resolve_router_public_key

        _RAW_ROUTER_PUB = resolve_router_public_key()
if _RAW_ROUTER_PUB:
    with contextlib.suppress(OSError, ValueError, TypeError):
        ROUTER_PUBLIC_KEY = load_ed25519_public_key(_RAW_ROUTER_PUB)
ALLOW_UNAUTH_TOOLS = os.getenv("SPLITCH_ALLOW_UNAUTH_TOOLS", "0").strip().lower() in (
    "1",
    "true",
    "yes",
)
CMD_SANDBOX = os.getenv("SPLITCH_CMD_SANDBOX", "required").strip().lower()
CMD_SANDBOX_ALLOW_NET = os.getenv("SPLITCH_CMD_SANDBOX_ALLOW_NET", "0").strip().lower() in (
    "1",
    "true",
    "yes",
)
_CMD_TIMEOUT_S = float(os.getenv("SPLITCH_CMD_TIMEOUT_S", "20.0"))


from backend.agent.telemetry_poller import (
    _collect_engine_models as _collect_engine_models_impl,
)
from backend.agent.telemetry_poller import (
    _collect_media_engine as _collect_media_engine_impl,
)
from backend.agent.telemetry_poller import (  # noqa: F401
    _collect_storage,
    _normalize_models,
    _normalize_ollama_models,
    _probe_single_media_url,
)
from backend.agent.telemetry_poller import (
    _probe_mlx_sidecar as _probe_mlx_sidecar_impl,
)
from backend.agent.telemetry_poller import (
    _probe_strata_sidecar as _probe_strata_sidecar_impl,
)
from backend.agent.telemetry_poller import (
    collect_engine_models_with_error as _collect_engine_models_with_error_impl,
)


async def _collect_engine_models(
    client: httpx.AsyncClient,
    *,
    open_ports: set[int] | None = None,
) -> tuple[bool, EngineKind, list[LoadedModel], int | None]:
    return await _collect_engine_models_impl(
        client, engine_url=ENGINE_URL, open_ports=open_ports
    )


async def _collect_engine_models_with_error(
    client: httpx.AsyncClient,
    *,
    open_ports: set[int] | None = None,
) -> tuple[bool, EngineKind, list[LoadedModel], int | None, str]:
    return await _collect_engine_models_with_error_impl(
        client, engine_url=ENGINE_URL, open_ports=open_ports
    )


async def _probe_strata_sidecar(
    client: httpx.AsyncClient,
    *,
    open_ports: set[int] | None = None,
) -> tuple[bool, str, list[LoadedModel]]:
    return await _probe_strata_sidecar_impl(
        client, strata_url=STRATA_URL, engine_url=ENGINE_URL, open_ports=open_ports
    )


async def _probe_mlx_sidecar(
    client: httpx.AsyncClient,
    *,
    engine_kind: EngineKind,
    mlx_installed: bool,
    open_ports: set[int] | None = None,
) -> tuple[bool, str, list[LoadedModel]]:
    return await _probe_mlx_sidecar_impl(
        client,
        mlx_url=MLX_URL,
        engine_url=ENGINE_URL,
        engine_kind=engine_kind,
        storage_path=STORAGE_PATH,
        mlx_installed=mlx_installed,
        open_ports=open_ports,
    )


async def _collect_media_engine(
    client: httpx.AsyncClient,
    *,
    open_ports: set[int] | None = None,
) -> tuple[bool, MediaEngineKind, str, list[str]]:
    return await _collect_media_engine_impl(
        client, media_url=MEDIA_URL, engine_url=ENGINE_URL, open_ports=open_ports
    )




def _scan_local_ggufs() -> list[LocalModelFile]:
    return _scan_local_ggufs_impl(STORAGE_PATH, EXTRA_MODEL_DIRS)


def _scan_local_mlx_models() -> list[LocalModelFile]:
    return _scan_local_mlx_models_impl(STORAGE_PATH)


class AgentState:
    def __init__(self) -> None:
        self.client: httpx.AsyncClient | None = None
        self.downloads: dict[str, DownloadJob] = {}
        self.sd_proc: asyncio.subprocess.Process | None = None
        self.sd_running_model: str = ""
        self.sd_last_error: str | None = None
        self.sd_install_busy: bool = False
        self.sd_install_step: str = ""
        self.strata_proc: asyncio.subprocess.Process | None = None
        self.strata_log_tail: deque[str] = deque(maxlen=80)
        self.strata_job: StrataJobState = StrataJobState()
        self.mlx_proc: asyncio.subprocess.Process | None = None
        self.mlx_log_tail: deque[str] = deque(maxlen=80)
        self.mlx_start_lock: asyncio.Lock = asyncio.Lock()
        self.jev_proc: asyncio.subprocess.Process | None = None
        self.jev_port: int = JEVERATION_PORT
        self.jev_healthy: bool = False
        self.jev_vram_mb: float = 0.0
        self.jev_last_error: str | None = None
        self.jev_install_in_progress: bool = False
        self.jev_install_step: str = ""
        self.kv_hits: int = 0
        self.kv_saves: int = 0
        self.kv_restores: int = 0
        self.kv_last_save_ms: float | None = None
        self.kv_last_restore_ms: float | None = None
        self.snapshot: NodeTelemetry = NodeTelemetry(
            node_id=NODE_ID,
            role=NODE_ROLE,
            platform=platform.system().lower(),
            timestamp=time.time(),
            version=VERSION,
            storage_path=STORAGE_PATH,
            engine_url=ENGINE_URL,
            tools_enabled=ENABLE_TOOLS,
            workspace_root=WORKSPACE_ROOT if ENABLE_TOOLS else "",
        )
        self._task: asyncio.Task | None = None
        self._refresh_task: asyncio.Task | None = None
        self.model_inventory_cache: ModelInventoryCache = ModelInventoryCache(ttl_s=30.0)
        self._model_loading_since: dict[str, float] = {}
        self._model_prev_status: dict[str, str] = {}
        self._seen_loaded_models: set[str] = set()
        self._model_load_stats: dict[str, tuple[float, Literal["cold", "warm"]]] = {}
        self._model_stalled_unload_ts: dict[str, float] = {}

    def schedule_poll(self, coro_factory=None) -> None:
        """Schedule an out-of-band refresh when the agent lifespan is active."""
        if (
            self.client is None
            or self.client.is_closed
            or self._task is None
            or self._task.done()
        ):
            return
        if self._refresh_task is not None and not self._refresh_task.done():
            return
        self._refresh_task = asyncio.create_task((coro_factory or self.poll_once)())

    async def poll_once(self) -> None:
        assert self.client is not None

        def _collect_host_cpu_ram() -> tuple[float, float, float, float]:
            mem = psutil.virtual_memory()
            cpu_pct = psutil.cpu_percent(interval=None)
            return (
                round(mem.total / (1024 * 1024), 1),
                round(mem.used / (1024 * 1024), 1),
                round(mem.available / (1024 * 1024), 1),
                float(cpu_pct),
            )

        ram_total_mb, ram_used_mb, ram_avail_mb, cpu_pct = await asyncio.to_thread(
            _collect_host_cpu_ram
        )

        storage_mounted, storage_total_gb, storage_free_gb = await asyncio.to_thread(
            _collect_storage, STORAGE_PATH
        )

        effective_role: NodeRole = NODE_ROLE
        managed_pids = {
            p.pid
            for p in (self.sd_proc, self.strata_proc, self.mlx_proc, self.jev_proc)
            if p is not None and p.returncode is None and p.pid
        }
        gpus, procs, rec_backend = await collect_all_gpus(managed_pids=managed_pids)
        gpu_summary = summarize_gpus(gpus)
        if sys.platform == "darwin":
            effective_role = "unified"
        elif not gpus and _RAW_ROLE == "":
            effective_role = "cpu"

        from backend.shared.loopback import listening_loopback_ports

        open_ports = await asyncio.to_thread(listening_loopback_ports)

        (
            engine_healthy,
            engine_kind,
            models,
            context_length,
            engine_error,
        ) = await _collect_engine_models_with_error(self.client, open_ports=open_ports)
        now_ts = time.time()
        try:
            stale_timeout_s = max(
                0.0, float(os.getenv("SPLITCH_STALE_LOADING_TIMEOUT_S", "180"))
            )
        except ValueError:
            stale_timeout_s = 180.0
        stalled_to_unload: list[str] = []
        active_model_ids: set[str] = set()
        tracked_models: list[LoadedModel] = []
        for m in models:
            active_model_ids.add(m.id)
            prev_status = self._model_prev_status.get(m.id)
            loading_since: float | None = None
            is_stalled = False
            if m.status == "loading":
                loading_since = self._model_loading_since.setdefault(m.id, now_ts)
                elapsed_s = now_ts - loading_since
                if stale_timeout_s > 0 and elapsed_s >= stale_timeout_s:
                    is_stalled = True
                    last_unload = self._model_stalled_unload_ts.get(m.id, 0.0)
                    if now_ts - last_unload >= 120.0:
                        self._model_stalled_unload_ts[m.id] = now_ts
                        stalled_to_unload.append(m.id)
            elif m.status == "loaded":
                started = self._model_loading_since.pop(m.id, None)
                if prev_status == "loading" and started is not None:
                    load_ms = round(max(0.0, (now_ts - started) * 1000.0), 1)
                    load_kind: Literal["cold", "warm"] = (
                        "warm" if m.id in self._seen_loaded_models else "cold"
                    )
                    self._model_load_stats[m.id] = (load_ms, load_kind)
                self._seen_loaded_models.add(m.id)
            else:
                self._model_loading_since.pop(m.id, None)
            self._model_prev_status[m.id] = m.status
            load_stat = self._model_load_stats.get(m.id)
            tracked_models.append(
                m.model_copy(
                    update={
                        "loading_since_ts": loading_since,
                        "loading_stalled": is_stalled,
                        "last_load_ms": load_stat[0] if load_stat else None,
                        "last_load_kind": load_stat[1] if load_stat else None,
                    }
                )
            )
        models = tracked_models
        for stale_id in list(self._model_loading_since):
            if stale_id not in active_model_ids:
                self._model_loading_since.pop(stale_id, None)
        for stale_id in list(self._model_prev_status):
            if stale_id not in active_model_ids:
                self._model_prev_status.pop(stale_id, None)
        if stalled_to_unload and engine_healthy:
            for stalled_id in stalled_to_unload:
                logger.warning(
                    "Model '%s' stuck in loading state >= %.0fs; issuing watchdog unload",
                    stalled_id,
                    stale_timeout_s,
                )
                with contextlib.suppress(httpx.HTTPError, OSError):
                    if engine_kind == "ollama":
                        await self.client.post(
                            f"{ENGINE_URL}/api/generate",
                            json={"model": stalled_id, "prompt": "", "keep_alive": 0},
                            timeout=10.0,
                        )
                    else:
                        await self.client.post(
                            f"{ENGINE_URL}/models/unload",
                            json={"model": stalled_id},
                            timeout=10.0,
                        )
        cached_files = self.model_inventory_cache._files
        if models and cached_files:
            by_key: dict[str, LocalModelFile] = {}
            for cf in cached_files:
                base_cf = Path(cf.filename).name.lower()
                by_key[cf.filename.lower()] = cf
                by_key[base_cf] = cf
                if base_cf.endswith(".gguf"):
                    by_key[base_cf[:-5]] = cf
            enriched: list[LoadedModel] = []
            for m in models:
                low_m = m.id.lower()
                cf = by_key.get(low_m) or by_key.get(low_m.rsplit("/", 1)[-1].rsplit("\\", 1)[-1])
                if cf is not None:
                    merged_caps = list(dict.fromkeys([*(m.capabilities or []), *(cf.capabilities or [])]))
                    merged_verified = list(
                        dict.fromkeys(
                            [*(m.verified_capabilities or []), *(cf.verified_capabilities or [])]
                        )
                    )
                    mtime_ts: float | None = None
                    with contextlib.suppress(OSError):
                        disk_p = Path(STORAGE_PATH) / cf.filename
                        if disk_p.exists():
                            mtime_ts = disk_p.stat().st_mtime
                    m = m.model_copy(
                        update={
                            "size_bytes": m.size_bytes or (int(cf.size_gb * (1024**3)) if cf.size_gb > 0 else None),
                            "params_b": m.params_b if m.params_b is not None else cf.params_b,
                            "quant": m.quant or cf.quant,
                            "capabilities": merged_caps,
                            "verified_capabilities": merged_verified,
                            "capability_source": "verified" if merged_verified else "discovered",
                            "model_kind": cf.model_kind if m.model_kind == "llm" else m.model_kind,
                            "is_component": m.is_component or cf.is_component,
                            "downloaded_at": m.downloaded_at or mtime_ts,
                        }
                    )
                if not m.is_component:
                    enriched.append(m)
            models = enriched
        media_healthy, media_engine, media_url, media_models = await _collect_media_engine(
            self.client, open_ports=open_ports
        )
        strata_installed = await asyncio.to_thread(lambda: resolve_strata_bin() is not None)
        strata_healthy, strata_active_model, strata_models = await _probe_strata_sidecar(
            self.client, open_ports=open_ports
        )
        mlx_installed = (
            await asyncio.to_thread(lambda: resolve_mlx_python() is not None)
            if sys.platform == "darwin"
            else False
        )
        mlx_healthy, mlx_active_model, mlx_models = await _probe_mlx_sidecar(
            self.client,
            engine_kind=engine_kind,
            mlx_installed=mlx_installed,
            open_ports=open_ports,
        )
        jev_healthy, jev_vram_mb = await probe_jeveration_health(
            self.client, self.jev_port, open_ports=open_ports
        )
        self.jev_healthy = jev_healthy
        self.jev_vram_mb = jev_vram_mb

        def _list_kv_keys() -> list[str]:
            cdir = kv_cache_dir(Path(STORAGE_PATH))
            if not cdir.is_dir():
                return []
            return sorted(p.stem for p in cdir.iterdir() if p.is_file() and p.suffix == ".kv")

        kv_keys = await asyncio.to_thread(_list_kv_keys)

        effective_sandbox = (
            await asyncio.to_thread(
                detect_effective_sandbox, CMD_SANDBOX, allow_net=CMD_SANDBOX_ALLOW_NET
            )
            if ENABLE_TOOLS
            else ""
        )

        self.snapshot = NodeTelemetry(
            node_id=NODE_ID,
            role=effective_role,
            platform=platform.system().lower(),
            timestamp=time.time(),
            online=True,
            version=VERSION,
            cpu_percent=round(cpu_pct, 1),
            ram_total_mb=ram_total_mb,
            ram_used_mb=ram_used_mb,
            ram_available_mb=ram_avail_mb,
            gpu_name=gpu_summary["gpu_name"],
            vram_total_mb=gpu_summary["vram_total_mb"],
            vram_used_mb=gpu_summary["vram_used_mb"],
            vram_free_mb=gpu_summary["vram_free_mb"],
            gpu_util_percent=gpu_summary["gpu_util_percent"],
            gpu_temp_c=gpu_summary["gpu_temp_c"],
            gpu_processes=procs,
            non_llm_vram_mb=gpu_summary["non_llm_vram_mb"],
            gpus=gpus,
            gpu_count=gpu_summary["gpu_count"],
            gpu_vendors=gpu_summary["gpu_vendors"],
            recommended_backend=rec_backend,
            storage_path=STORAGE_PATH,
            storage_mounted=storage_mounted,
            storage_total_gb=storage_total_gb,
            storage_free_gb=storage_free_gb,
            engine=engine_kind,
            engine_healthy=engine_healthy,
            engine_url=ENGINE_URL,
            engine_error=engine_error,
            media_engine=media_engine,
            media_healthy=media_healthy,
            media_url=media_url,
            media_models=media_models,
            context_length=context_length,
            tools_enabled=ENABLE_TOOLS,
            workspace_root=WORKSPACE_ROOT if ENABLE_TOOLS else "",
            cmd_sandbox=effective_sandbox,
            models=models,
            strata_installed=strata_installed,
            strata_healthy=strata_healthy,
            strata_active_model=strata_active_model,
            strata_models=strata_models,
            mlx_installed=mlx_installed,
            mlx_healthy=mlx_healthy,
            mlx_active_model=mlx_active_model,
            mlx_models=mlx_models,
            jeveration_healthy=jev_healthy,
            colibri_healthy=colibri_manager._is_running(),
            kv_cache_keys=kv_keys,
            kv_slots_total=await asyncio.to_thread(configured_kv_slots),
            engine_build=await asyncio.to_thread(detected_engine_build),
        )

    async def _loop(self) -> None:
        psutil.cpu_percent(interval=None)
        while True:
            try:
                await self.poll_once()
            except (OSError, httpx.HTTPError, ValueError) as exc:
                logger.warning("agent poll failed: %s", exc)
            await asyncio.sleep(POLL_INTERVAL_S)


state = AgentState()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    state.client = httpx.AsyncClient(timeout=httpx.Timeout(5.0, connect=2.0))
    await state.poll_once()
    state._task = asyncio.create_task(state._loop())
    spawn_bg(state.model_inventory_cache.get(STORAGE_PATH, EXTRA_MODEL_DIRS))
    yield
    if state.sd_proc and state.sd_proc.returncode is None:
        state.sd_proc.terminate()
        with contextlib.suppress(TimeoutError, ProcessLookupError):
            await asyncio.wait_for(state.sd_proc.wait(), timeout=3.0)
    if state.jev_proc and state.jev_proc.returncode is None:
        state.jev_proc.terminate()
        with contextlib.suppress(TimeoutError, ProcessLookupError):
            await asyncio.wait_for(state.jev_proc.wait(), timeout=3.0)
    await stop_mlx_sidecar(sys.modules[__name__])
    if state._refresh_task:
        state._refresh_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await state._refresh_task
        state._refresh_task = None
    if state._task:
        state._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await state._task
        state._task = None
    await default_supervisor.shutdown()
    if state.client:
        await state.client.aclose()
        state.client = None


app = FastAPI(title="Splitch Node Agent", version=VERSION, lifespan=lifespan)


_AGENT_MUTATING_METHODS = ("POST", "PUT", "PATCH", "DELETE")
_AGENT_BROWSER_SIMPLE_CONTENT_TYPES = (
    "text/plain",
    "application/x-www-form-urlencoded",
    "multipart/form-data",
)


def _agent_keyless_csrf_block_reason(request: Request) -> str:
    """Enforce Invariant 2 (CSRF guard) on mutating requests when agent auth is unconfigured."""
    if request.method not in _AGENT_MUTATING_METHODS:
        return ""
    origin = request.headers.get("origin", "").strip()
    sec_fetch_site = request.headers.get("sec-fetch-site", "").strip().lower()
    if sec_fetch_site == "cross-site":
        return "Cross-site mutation blocked"
    if origin:
        if origin.lower() == "null":
            return "Cross-origin mutation blocked"
        parsed_origin = urlparse(origin)
        if parsed_origin.scheme.lower() not in ("http", "https"):
            return "Cross-origin mutation blocked"
        origin_host = (parsed_origin.hostname or "").strip().lower()
        req_host_hdr = (request.headers.get("host") or "").strip().lower()
        req_host = (urlparse(f"http://{req_host_hdr}").hostname or "").strip().lower()
        if not origin_host or origin_host != req_host or origin_host not in (
            "127.0.0.1",
            "localhost",
            "::1",
        ):
            return "Cross-origin mutation blocked"
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type in _AGENT_BROWSER_SIMPLE_CONTENT_TYPES:
        return "Unsupported content type for mutation (use application/json)"
    return ""


@app.middleware("http")
async def _agent_auth_middleware(request: Request, call_next):
    if not is_allowed_host_header(request.headers.get("host")):
        return JSONResponse(status_code=421, content={"detail": "Invalid Host header"})
    if (AGENT_TOKEN or ROUTER_PUBLIC_KEY is not None) and request.url.path != "/health":
        auth = request.headers.get("authorization", "")
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        ok_bearer = bool(AGENT_TOKEN and token and hmac.compare_digest(token, AGENT_TOKEN))
        ok_ed25519 = False
        if ROUTER_PUBLIC_KEY is not None and request.headers.get("x-splitch-auth-sig"):
            body_sha_hdr = request.headers.get("x-splitch-auth-body-sha256", "")
            req_body = await request.body() if body_sha_hdr else b""
            ok_ed25519 = verify_agent_request_ed25519(
                ROUTER_PUBLIC_KEY,
                request.headers.get("x-splitch-auth-ts", ""),
                request.headers.get("x-splitch-auth-sig", ""),
                request.method,
                request.url.path,
                nonce_header=request.headers.get("x-splitch-auth-nonce", ""),
                body=req_body,
                body_sha256_header=body_sha_hdr,
                expected_node_id=NODE_ID,
                query=request.url.query,
                node_header=request.headers.get("x-splitch-auth-node", ""),
                replay_cache=DEFAULT_AGENT_NONCE_CACHE,
            )
        if not (ok_bearer or ok_ed25519):
            response = JSONResponse(
                status_code=401, content={"detail": "Invalid agent bearer token or Ed25519 signature"}
            )
        else:
            response = await call_next(request)
    else:
        csrf_err = _agent_keyless_csrf_block_reason(request)
        if csrf_err:
            response = JSONResponse(status_code=403, content={"detail": csrf_err})
        else:
            response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Cache-Control", "no-store")
    return response


@app.get("/health")
async def health() -> dict[str, str | bool]:
    payload: dict[str, str | bool] = {
        "status": "ok",
        "version": VERSION,
        "node_id": NODE_ID,
        "engine": state.snapshot.engine,
        "engine_healthy": state.snapshot.engine_healthy,
        "tools_enabled": ENABLE_TOOLS,
    }
    if state.snapshot.engine_error:
        payload["engine_error"] = state.snapshot.engine_error
    return payload


@app.get("/metrics", response_model=NodeTelemetry)
async def get_metrics() -> NodeTelemetry:
    return state.snapshot


@app.post("/models/{action}")
async def model_action(action: Literal["load", "unload"], req: ModelActionRequest) -> dict:
    if not re.fullmatch(r"[A-Za-z0-9._:/\-]+", req.model):
        raise HTTPException(status_code=400, detail="Invalid model identifier")
    primary_ids = {m.id for m in state.snapshot.models}
    mlx_ids = {m.id for m in state.snapshot.mlx_models}
    if req.model in mlx_ids and req.model not in primary_ids:
        return await mlx_model_action(sys.modules[__name__], action, req.model)
    assert state.client is not None
    try:
        t0 = time.perf_counter()
        if state.snapshot.engine == "ollama":
            resp = await state.client.post(
                f"{ENGINE_URL}/api/generate",
                json={"model": req.model, "prompt": "", "keep_alive": "10m" if action == "load" else 0},
                timeout=60.0 if action == "load" else 15.0,
            )
        else:
            resp = await state.client.post(
                f"{ENGINE_URL}/models/{action}",
                json={"model": req.model},
                timeout=60.0 if action == "load" else 15.0,
            )
        if resp.status_code >= 400:
            raise HTTPException(status_code=resp.status_code, detail=resp.text[:500])
        load_ms: float | None = None
        load_kind: Literal["cold", "warm"] | None = None
        if action == "load":
            load_ms = round(max(0.0, (time.perf_counter() - t0) * 1000.0), 1)
            load_kind = "warm" if req.model in state._seen_loaded_models else "cold"
            state._seen_loaded_models.add(req.model)
            state._model_load_stats[req.model] = (load_ms, load_kind)
            state._model_loading_since.pop(req.model, None)
        spawn_bg(state.poll_once(), name="agent_poll")
        out: dict[str, object] = {"ok": True, "action": action, "model": req.model}
        if load_ms is not None and load_kind is not None:
            out["load_ms"] = load_ms
            out["load_kind"] = load_kind
        return out
    except HTTPException:
        raise
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"Inference engine unreachable: {exc}") from exc


# ── Local GGUF Storage Management ────────────────────────────────────────────


@app.get("/files/models", response_model=NodeModelInventory)
async def list_model_files(refresh: bool = False) -> NodeModelInventory:
    files = await state.model_inventory_cache.get(
        STORAGE_PATH, EXTRA_MODEL_DIRS, refresh=refresh
    )
    return NodeModelInventory(
        node_id=NODE_ID,
        storage_path=STORAGE_PATH,
        files=files,
        downloads=list(state.downloads.values()),
    )


@app.get("/files/downloads", response_model=list[DownloadJob])
async def list_model_downloads() -> list[DownloadJob]:
    return list(state.downloads.values())


def _restart_managed_llama_process_sync(override_flags: list[str] | None = None) -> bool:
    """Universally restart a standalone/Windows managed `llama-server --models-dir` process."""
    from backend.agent.engine_config_routes import strip_llama_managed_flags
    from backend.router.config import default_data_root
    from backend.shared.subproc import popen_hidden

    matching_procs: list[psutil.Process] = []
    target_cmd: list[str] | None = None
    for proc in psutil.process_iter(["name", "cmdline"]):
        try:
            name = (proc.info.get("name") or "").lower()
            cmdline = proc.info.get("cmdline") or []
            if "llama-server" in name and "--models-dir" in cmdline:
                matching_procs.append(proc)
                if target_cmd is None:
                    target_cmd = list(cmdline)
        except (psutil.Error, OSError):
            continue
    if not matching_procs or not target_cmd:
        return False
    for proc in matching_procs:
        with contextlib.suppress(psutil.Error, OSError):
            proc.terminate()
    for proc in matching_procs:
        try:
            proc.wait(timeout=3.0)
        except (psutil.TimeoutExpired, psutil.Error, OSError):
            with contextlib.suppress(psutil.Error, OSError):
                proc.kill()
                proc.wait(timeout=2.0)

    # Avoid WinError 193 if cmdline[0] was a .cmd/.bat shim on Windows.
    if sys.platform == "win32" and target_cmd[0].lower().endswith((".cmd", ".bat")):
        managed_exe = default_data_root() / "engines" / "llama.cpp" / "llama-server.exe"
        if managed_exe.is_file():
            target_cmd[0] = str(managed_exe)

    if override_flags is not None:
        target_cmd = strip_llama_managed_flags(target_cmd) + list(override_flags)

    logs_dir = default_data_root() / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    log_path = logs_dir / "llama-server.log"
    try:
        with open(log_path, "ab") as log_fh:
            popen_hidden(target_cmd, stdout=log_fh, stderr=log_fh)
        return True
    except OSError as exc:
        logger.warning("Failed to respawn managed llama-server: %s", exc)
        return False


async def _refresh_engine_model_index(expected_stem: str | None = None) -> None:
    """Refresh llama-server --models-dir index after a GGUF is added or removed."""
    state.model_inventory_cache.invalidate()
    await state.poll_once()
    if state.snapshot.engine != "llama-server":
        return
    if expected_stem:
        known = {m.id.lower() for m in state.snapshot.models}
        if expected_stem.lower() in known:
            return

    cmd: list[str] | None = None
    custom_cmd = os.getenv("SPLITCH_ENGINE_RELOAD_CMD", "").strip()
    if custom_cmd:
        cmd = shlex.split(custom_cmd)
    elif sys.platform == "linux" and shutil.which("systemctl"):
        for unit in ("splitch-llama.service", "llama-server.service"):
            try:
                chk = await asyncio.create_subprocess_exec(
                    "systemctl",
                    "--user",
                    "is-active",
                    "--quiet",
                    unit,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                rc = await asyncio.wait_for(chk.wait(), timeout=3.0)
                if rc == 0:
                    cmd = ["systemctl", "--user", "restart", unit]
                    break
            except (OSError, TimeoutError):
                continue
    elif sys.platform == "darwin" and shutil.which("launchctl"):
        uid = os.getuid()
        for label in ("com.splitch.llama", "ai.splitch.llama"):
            try:
                chk = await asyncio.create_subprocess_exec(
                    "launchctl",
                    "print",
                    f"gui/{uid}/{label}",
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                rc = await asyncio.wait_for(chk.wait(), timeout=3.0)
                if rc == 0:
                    cmd = ["launchctl", "kickstart", "-k", f"gui/{uid}/{label}"]
                    break
            except (OSError, TimeoutError):
                continue

    if not cmd:
        logger.info("Refreshing standalone managed llama-server model index via process restart")
        restarted = await asyncio.to_thread(_restart_managed_llama_process_sync)
        if not restarted:
            return
    else:
        from backend.shared.subproc import win_async_subprocess_kwargs

        try:
            logger.info("Refreshing llama-server model index via: %s", " ".join(cmd))
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                **win_async_subprocess_kwargs(),
            )
            await asyncio.wait_for(proc.wait(), timeout=15.0)
        except (OSError, TimeoutError) as exc:
            logger.warning("Engine index refresh command failed: %s", exc)
            return

    for _ in range(6):
        await asyncio.sleep(1.0)
        await state.poll_once()
        if state.snapshot.engine_healthy and (
            not expected_stem
            or any(m.id.lower() == expected_stem.lower() for m in state.snapshot.models)
        ):
            break


async def _run_hf_download(
    job: DownloadJob,
    *,
    hf_token_override: str = "",
    shard_files: list[str] | None = None,
    mmproj_filename: str | None = None,
) -> None:
    await _run_hf_download_impl(
        job,
        storage_path=STORAGE_PATH,
        refresh_engine_cb=_refresh_engine_model_index,
        poll_once_cb=state.poll_once,
        async_client_cls=httpx.AsyncClient,
        hf_token_override=hf_token_override,
        shard_files=shard_files,
        mmproj_filename=mmproj_filename,
        invalidate_cache_cb=state.model_inventory_cache.invalidate,
    )


async def _run_hf_mlx_download(job: DownloadJob, *, hf_token_override: str = "") -> None:
    try:
        await _run_hf_mlx_download_impl(
            job,
            storage_path=STORAGE_PATH,
            poll_once_cb=state.poll_once,
            async_client_cls=httpx.AsyncClient,
            hf_token_override=hf_token_override,
            invalidate_cache_cb=state.model_inventory_cache.invalidate,
        )
    finally:
        state.model_inventory_cache.invalidate()


@app.post("/files/models/pull", response_model=DownloadJob)
async def pull_model_file(req: PullModelRequest, request: Request) -> DownloadJob:
    if not re.fullmatch(r"[A-Za-z0-9._\-]+/[A-Za-z0-9._\-]+", req.repo_id):
        raise HTTPException(status_code=400, detail="Invalid Hugging Face repo_id")
    hf_token_hdr = request.headers.get("x-splitch-hf-token", "").strip()
    if req.format == "mlx":
        mounted, _, _ = await asyncio.to_thread(_collect_storage, STORAGE_PATH)
        if not mounted:
            raise HTTPException(status_code=503, detail=f"Storage not mounted: {STORAGE_PATH}")
        slug = req.repo_id.replace("/", "--")
        job = DownloadJob(
            id=uuid.uuid4().hex[:10],
            node_id=NODE_ID,
            repo_id=req.repo_id,
            filename=slug,
            status="downloading",
        )
        state.downloads[job.id] = job
        spawn_bg(
            _run_hf_mlx_download(job, hf_token_override=hf_token_hdr),
            name=f"mlx_dl_{job.id}",
        )
        return job

    if ".." in req.filename or not req.filename.lower().endswith((".gguf", ".safetensors", ".strata")):
        raise HTTPException(
            status_code=400, detail="Only safe .gguf, .safetensors, or .strata filenames are allowed"
        )
    for sf in req.shard_files:
        if ".." in sf or not sf.lower().endswith(".gguf"):
            raise HTTPException(
                status_code=400, detail="Only safe .gguf shard filenames are allowed"
            )
    mmproj_req = (req.mmproj_filename or "").strip()
    if mmproj_req and (".." in mmproj_req or not mmproj_req.lower().endswith(".gguf")):
        raise HTTPException(
            status_code=400, detail="Only safe .gguf mmproj filenames are allowed"
        )
    mounted, _, _ = await asyncio.to_thread(_collect_storage, STORAGE_PATH)
    if not mounted:
        raise HTTPException(status_code=503, detail=f"Storage not mounted: {STORAGE_PATH}")

    job = DownloadJob(
        id=uuid.uuid4().hex[:10],
        node_id=NODE_ID,
        repo_id=req.repo_id,
        filename=req.filename,
        status="downloading",
    )
    state.downloads[job.id] = job
    spawn_bg(
        _run_hf_download(
            job,
            hf_token_override=hf_token_hdr,
            shard_files=req.shard_files or None,
            mmproj_filename=mmproj_req or None,
        ),
        name=f"hf_dl_{job.id}",
    )
    return job


def _read_engine_runtime_config() -> EngineRuntimeConfig:
    return _read_engine_runtime_config_impl()


def _apply_engine_runtime_config(cfg: EngineRuntimeConfig) -> EngineRuntimeConfig:
    return _apply_engine_runtime_config_impl(cfg, storage_path=STORAGE_PATH)


def _scan_storage_usage() -> StorageUsageResponse:
    return _scan_storage_usage_impl(STORAGE_PATH)


# ── Managed Local Media Engine (`sd-server` / ComfyUI) Lifecycle ─────────────


def _scan_local_media_models() -> list[LocalModelFile]:
    return _scan_local_media_models_impl(STORAGE_PATH)


def _build_media_engine_status() -> NodeMediaEngineStatus:
    return _build_media_status_snapshot(sys.modules[__name__])


# ── Managed Strata Sparse-MoE Lifecycle, Quick Tune & Signed Streaming Proxy ─


def _build_strata_status() -> NodeStrataStatus:
    return _build_strata_status_snapshot(sys.modules[__name__])


app.include_router(build_media_agent_router(lambda: sys.modules[__name__]))
app.include_router(build_strata_agent_router(lambda: sys.modules[__name__]))
app.include_router(build_colibri_agent_router(lambda: sys.modules[__name__]))
app.include_router(build_mlx_agent_router(lambda: sys.modules[__name__]))
app.include_router(build_jeveration_agent_router(lambda: sys.modules[__name__]))
app.include_router(build_kv_agent_router(lambda: sys.modules[__name__]))
app.include_router(build_system_ops_agent_router(lambda: sys.modules[__name__]))
app.include_router(
    build_engine_config_router(
        get_storage_path=lambda: STORAGE_PATH,
        schedule_poll=state.schedule_poll,
    )
)


class BulkDeleteModelsRequest(BaseModel):
    filenames: list[str] = Field(default_factory=list)


async def _delete_single_model_file(filename: str, *, refresh_index: bool = True) -> dict:
    if Path(filename).name != filename or ".." in filename:
        raise HTTPException(status_code=400, detail="Invalid model filename")
    root = Path(STORAGE_PATH).resolve()
    low_name = filename.lower()
    if low_name.endswith((".gguf", ".strata", ".safetensors", ".ckpt")):
        target = (root / filename).resolve()
        if not target.is_relative_to(root):
            raise HTTPException(status_code=403, detail="Path traversal blocked")
        search_dir = root
        if not target.exists() and root.is_dir():
            for sub in root.iterdir():
                if sub.is_dir() and sub.name != "mlx" and not sub.name.startswith("."):
                    cand = (sub / filename).resolve()
                    if cand.is_relative_to(root) and cand.exists():
                        target = cand
                        search_dir = sub.resolve()
                        break
        m = _GGUF_SHARD_RE.match(filename) if low_name.endswith(".gguf") else None
        if m:
            total_shards = int(m.group("total"))
            prefix_lo = m.group("prefix").lower()
            siblings = [
                p
                for p in search_dir.glob("*.gguf")
                if p.is_file()
                and (sm := _GGUF_SHARD_RE.match(p.name)) is not None
                and sm.group("prefix").lower() == prefix_lo
                and int(sm.group("total")) == total_shards
            ]
            if not siblings and not target.exists():
                raise HTTPException(status_code=404, detail="Model file not found")
            deleted_names: list[str] = []
            for p in siblings or [target]:
                await asyncio.to_thread(p.unlink)
                deleted_names.append(p.name)
            if search_dir != root:
                remaining_weights = [
                    p for p in search_dir.glob("*.gguf")
                    if p.is_file() and not is_mmproj_filename(p.name)
                ]
                if not remaining_weights:
                    for mp in search_dir.glob("*.gguf"):
                        if mp.is_file() and is_mmproj_filename(mp.name):
                            await asyncio.to_thread(mp.unlink)
                    with contextlib.suppress(OSError):
                        await asyncio.to_thread(search_dir.rmdir)
            state.model_inventory_cache.invalidate()
            if refresh_index:
                state.schedule_poll(_refresh_engine_model_index)
            return {"ok": True, "deleted": filename, "deleted_shards": deleted_names}
        if not target.exists():
            raise HTTPException(status_code=404, detail="Model file not found")
        try:
            await asyncio.to_thread(target.unlink)
        except PermissionError:
            if sys.platform != "win32":
                raise
            # On Windows, llama-server.exe memory-maps active GGUFs; stop it briefly and retry unlink.
            from backend.router.config import default_data_root
            from backend.shared.engines import _stop_windows_managed_engine_procs

            await asyncio.to_thread(
                _stop_windows_managed_engine_procs,
                ("llama-server.exe",),
                default_data_root() / "engines" / "llama.cpp",
            )
            await asyncio.to_thread(target.unlink)
        if search_dir != root:
            remaining_weights = [
                p for p in search_dir.glob("*.gguf")
                if p.is_file() and not is_mmproj_filename(p.name)
            ]
            if not remaining_weights:
                for mp in search_dir.glob("*.gguf"):
                    if mp.is_file() and is_mmproj_filename(mp.name):
                        await asyncio.to_thread(mp.unlink)
                with contextlib.suppress(OSError):
                    await asyncio.to_thread(search_dir.rmdir)
        state.model_inventory_cache.invalidate()
        if refresh_index:
            state.schedule_poll(_refresh_engine_model_index)
        return {"ok": True, "deleted": filename}

    mlx_root = (root / "mlx").resolve()
    mlx_target = (mlx_root / filename).resolve()
    if not mlx_target.is_relative_to(mlx_root) or mlx_target == mlx_root:
        raise HTTPException(status_code=403, detail="Path traversal blocked")
    if not mlx_target.is_dir():
        raise HTTPException(status_code=404, detail="Model file or MLX directory not found")
    await asyncio.to_thread(shutil.rmtree, mlx_target)
    state.model_inventory_cache.invalidate()
    if refresh_index:
        spawn_bg(state.poll_once())
    return {"ok": True, "deleted": filename}


@app.delete("/files/models/{filename}")
async def delete_model_file(filename: str) -> dict:
    return await _delete_single_model_file(filename, refresh_index=True)


@app.post("/files/models/bulk-delete")
async def bulk_delete_model_files(req: BulkDeleteModelsRequest) -> dict:
    unique_names = list(dict.fromkeys(n.strip() for n in req.filenames if n.strip()))
    if not unique_names:
        raise HTTPException(status_code=400, detail="No filenames provided")
    deleted: list[str] = []
    errors: dict[str, str] = {}
    need_gguf_refresh = False
    need_mlx_poll = False
    for fname in unique_names:
        try:
            await _delete_single_model_file(fname, refresh_index=False)
            deleted.append(fname)
            if fname.lower().endswith(".gguf"):
                need_gguf_refresh = True
            else:
                need_mlx_poll = True
        except HTTPException as exc:
            errors[fname] = str(exc.detail)
        except OSError as exc:
            errors[fname] = str(exc)
    if need_gguf_refresh:
        state.schedule_poll(_refresh_engine_model_index)
    elif need_mlx_poll:
        spawn_bg(state.poll_once())
    return {"ok": len(errors) == 0, "deleted": deleted, "errors": errors}


# ── Skills & Client Config Sync ──────────────────────────────────────────────


@app.post("/sync/skills")
async def sync_skills(payload: SkillSyncPayload) -> dict:
    home = Path.home().resolve()
    if payload.target_dirs:
        dirs: list[Path] = []
        for raw_d in payload.target_dirs:
            resolved = Path(os.path.expanduser(raw_d)).resolve()
            if not resolved.is_relative_to(home):
                raise HTTPException(
                    status_code=403,
                    detail=f"Skill sync target must be inside user home directory: {raw_d}",
                )
            dirs.append(resolved)
    else:
        dirs = [home / ".config" / "opencode" / "skills", home / ".agents" / "skills"]
    synced_paths: list[str] = []
    count = 0
    for d in dirs:
        count = await asyncio.to_thread(_sync_skills_to_dir, d, payload.skills)
        synced_paths.append(str(d))
    return {"ok": True, "synced_count": count, "paths": synced_paths}


@app.post("/sync/client-config")
async def sync_client_config(req: ClientConfigSyncRequest) -> dict:
    try:
        written_path = await asyncio.to_thread(
            _merge_client_config, req.client, req.config, req.raw_text
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "client": req.client, "path": written_path}


@app.post("/sync/mcp-script")
async def sync_mcp_script(req: McpScriptSyncRequest) -> dict:
    if not re.fullmatch(r"[a-z0-9][a-z0-9_\-]{0,63}", req.id):
        raise HTTPException(status_code=400, detail="Invalid MCP script id")
    path = await asyncio.to_thread(write_mcp_script, STORAGE_PATH, req.id, req.code)
    return {"ok": True, "id": req.id, "path": path}


# ── Workspace-Sandboxed Agent Tool Execution (Opt-In) ────────────────────────


def _resolve_workspace_path(subpath: str, rel: str = ".") -> tuple[Path, Path]:
    return resolve_workspace_path(WORKSPACE_ROOT, subpath, rel)


def _run_post_edit_verification(target: Path, ws_root: Path) -> dict[str, str | bool]:
    return run_post_edit_verification(target, ws_root)


def _exec_fs_tool(req: ToolExecRequest) -> ToolExecResponse:
    return exec_fs_tool(req, WORKSPACE_ROOT)


@app.get("/workspace/dirs", response_model=WorkspaceDirListing)
async def browse_workspace_dirs(subpath: str = "") -> WorkspaceDirListing:
    if not ENABLE_TOOLS:
        raise HTTPException(
            status_code=403,
            detail="Workspace tools are disabled on this node (start with --enable-tools or SPLITCH_ENABLE_TOOLS=1)",
        )
    return await asyncio.to_thread(list_workspace_dirs, WORKSPACE_ROOT, subpath)


def _require_tools_enabled() -> None:
    if not ENABLE_TOOLS:
        raise HTTPException(
            status_code=403,
            detail="Workspace tools are disabled on this node (start with --enable-tools or SPLITCH_ENABLE_TOOLS=1)",
        )


@app.get("/workspace/tree", response_model=WorkspaceTreeListing)
async def get_workspace_tree(subpath: str = "", dir_path: str = "") -> WorkspaceTreeListing:
    _require_tools_enabled()
    require_workspace_acl(subpath, "read-only")
    return await asyncio.to_thread(list_workspace_tree, WORKSPACE_ROOT, subpath, dir_path)


@app.get("/workspace/files", response_model=WorkspaceFileSearchResponse)
async def get_workspace_files(
    subpath: str = "", q: str = "", limit: int = 30
) -> WorkspaceFileSearchResponse:
    _require_tools_enabled()
    require_workspace_acl(subpath, "read-only")
    return await asyncio.to_thread(search_workspace_files, WORKSPACE_ROOT, subpath, q, limit)


@app.get("/workspace/file", response_model=WorkspaceFileContent)
async def get_workspace_file(subpath: str = "", path: str = "") -> WorkspaceFileContent:
    _require_tools_enabled()
    require_workspace_acl(subpath, "read-only")
    return await asyncio.to_thread(read_workspace_file, WORKSPACE_ROOT, subpath, path)


@app.post("/workspace/agents-md", response_model=AgentsMdPayload)
async def write_workspace_agents_md(req: AgentsMdWriteRequest) -> AgentsMdPayload:
    _require_tools_enabled()
    require_workspace_acl(req.subpath, "read-write")

    def _write() -> AgentsMdPayload:
        base = Path(WORKSPACE_ROOT).expanduser().resolve()
        ws = (base / req.subpath).resolve() if req.subpath.strip() else base
        if not ws.is_relative_to(base) or not ws.is_dir():
            raise HTTPException(status_code=400, detail="Invalid workspace subpath")
        target = (ws / "AGENTS.md").resolve()
        if not target.is_relative_to(ws):
            raise HTTPException(status_code=400, detail="Invalid AGENTS.md path")
        with target.open("w", encoding="utf-8", newline="\n") as fh:
            fh.write(req.content)
        return AgentsMdPayload(content=req.content, exists=True, path="AGENTS.md")

    return await asyncio.to_thread(_write)


@app.get("/workspace/git/status", response_model=GitStatusResponse)
async def get_workspace_git_status(subpath: str = "") -> GitStatusResponse:
    _require_tools_enabled()
    require_workspace_acl(subpath, "read-only")
    return await asyncio.to_thread(get_git_status, WORKSPACE_ROOT, subpath)


@app.get("/workspace/git/diff", response_model=GitDiffResponse)
async def get_workspace_git_diff(
    subpath: str = "", path: str = "", staged: bool = False
) -> GitDiffResponse:
    _require_tools_enabled()
    require_workspace_acl(subpath, "read-only")
    return await asyncio.to_thread(get_git_diff, WORKSPACE_ROOT, subpath, path, staged)


@app.post("/workspace/git/stage", response_model=GitActionResponse)
async def post_workspace_git_stage(req: GitPathsRequest) -> GitActionResponse:
    _require_tools_enabled()
    require_workspace_acl(req.subpath, "read-write")
    return await asyncio.to_thread(git_stage_paths, WORKSPACE_ROOT, req.subpath, req.paths)


@app.post("/workspace/git/unstage", response_model=GitActionResponse)
async def post_workspace_git_unstage(req: GitPathsRequest) -> GitActionResponse:
    _require_tools_enabled()
    require_workspace_acl(req.subpath, "read-write")
    return await asyncio.to_thread(git_unstage_paths, WORKSPACE_ROOT, req.subpath, req.paths)


@app.post("/workspace/git/discard", response_model=GitActionResponse)
async def post_workspace_git_discard(req: GitPathsRequest) -> GitActionResponse:
    _require_tools_enabled()
    require_workspace_acl(req.subpath, "read-write")
    return await asyncio.to_thread(git_discard_paths, WORKSPACE_ROOT, req.subpath, req.paths)


@app.post("/workspace/git/commit", response_model=GitActionResponse)
async def post_workspace_git_commit(req: GitCommitRequest) -> GitActionResponse:
    _require_tools_enabled()
    require_workspace_acl(req.subpath, "read-write")
    return await asyncio.to_thread(git_commit, WORKSPACE_ROOT, req.subpath, req.message)


@app.get("/workspace/git/graph", response_model=GitGraphResponse)
async def get_workspace_git_graph(subpath: str = "", limit: int = 40) -> GitGraphResponse:
    _require_tools_enabled()
    require_workspace_acl(subpath, "read-only")
    return await asyncio.to_thread(get_git_graph, WORKSPACE_ROOT, subpath, limit)


@app.get("/workspace/git/commit", response_model=GitCommitDetailResponse)
async def get_workspace_git_commit(subpath: str = "", hash: str = "") -> GitCommitDetailResponse:
    _require_tools_enabled()
    require_workspace_acl(subpath, "read-only")
    return await asyncio.to_thread(get_git_commit_detail, WORKSPACE_ROOT, subpath, hash)


@app.post("/workspace/git/sync", response_model=GitActionResponse)
async def post_workspace_git_sync(req: GitSyncRequest) -> GitActionResponse:
    _require_tools_enabled()
    require_workspace_acl(req.subpath, "read-write")
    return await asyncio.to_thread(run_git_sync, WORKSPACE_ROOT, req.subpath, req.action)


@app.post("/workspace/git/checkpoint/create", response_model=GitCheckpointCreateResponse)
async def post_workspace_git_checkpoint_create(
    req: GitCheckpointCreateRequest,
) -> GitCheckpointCreateResponse:
    _require_tools_enabled()
    require_workspace_acl(req.subpath, "read-only")
    return await asyncio.to_thread(create_git_checkpoint, WORKSPACE_ROOT, req.subpath)


@app.post("/workspace/git/checkpoint/restore", response_model=GitCheckpointRestoreResponse)
async def post_workspace_git_checkpoint_restore(
    req: GitCheckpointRestoreRequest,
) -> GitCheckpointRestoreResponse:
    _require_tools_enabled()
    require_workspace_acl(req.subpath, "read-write")
    return await asyncio.to_thread(restore_git_checkpoint, WORKSPACE_ROOT, req)


@app.post("/workspace/worktree/create", response_model=WorktreeActionResponse)
async def post_workspace_worktree_create(req: WorktreeCreateRequest) -> WorktreeActionResponse:
    _require_tools_enabled()
    require_workspace_acl(req.subpath, "read-write")
    return await asyncio.to_thread(
        create_git_worktree, WORKSPACE_ROOT, req.subpath, req.agent_id, req.run_id
    )


@app.get("/workspace/worktree/diff", response_model=WorktreeDiffResponse)
async def get_workspace_worktree_diff(
    subpath: str = "", agent_id: str = ""
) -> WorktreeDiffResponse:
    _require_tools_enabled()
    require_workspace_acl(subpath, "read-only")
    return await asyncio.to_thread(get_worktree_diff, WORKSPACE_ROOT, subpath, agent_id)


@app.post("/workspace/worktree/merge", response_model=WorktreeActionResponse)
async def post_workspace_worktree_merge(req: WorktreeMergeRequest) -> WorktreeActionResponse:
    _require_tools_enabled()
    require_workspace_acl(req.subpath, "read-write")
    return await asyncio.to_thread(
        merge_git_worktree, WORKSPACE_ROOT, req.subpath, req.agent_id, req.strategy
    )


@app.delete("/workspace/worktree/{agent_id}", response_model=WorktreeActionResponse)
async def delete_workspace_worktree(agent_id: str, subpath: str = "") -> WorktreeActionResponse:
    _require_tools_enabled()
    require_workspace_acl(subpath, "read-write")
    return await asyncio.to_thread(remove_git_worktree, WORKSPACE_ROOT, subpath, agent_id)


def _require_tool_approval(
    request: Request,
    tool: str,
    arguments: dict[str, object],
    workspace_subpath: str,
) -> None:
    if AGENT_TOKEN or ROUTER_PUBLIC_KEY is not None:
        ts_hdr = request.headers.get("x-splitch-approval-ts", "")
        sig_hdr = request.headers.get("x-splitch-approval-sig", "")
        nonce_hdr = request.headers.get("x-splitch-approval-nonce", "")
        node_hdr = request.headers.get("x-splitch-approval-node", "").strip()
        if node_hdr and NODE_ID and node_hdr != NODE_ID:
            raise HTTPException(
                status_code=403,
                detail=(
                    f"Tool approval targets node '{node_hdr}', "
                    f"but this agent is '{NODE_ID}' (cross-node replay blocked)."
                ),
            )
        ok_ed25519 = bool(
            ROUTER_PUBLIC_KEY is not None
            and verify_tool_approval_ed25519(
                ROUTER_PUBLIC_KEY,
                ts_hdr,
                sig_hdr,
                tool,
                arguments,
                workspace_subpath,
                nonce=nonce_hdr,
                target_node_id=node_hdr,
                replay_cache=DEFAULT_TOOL_NONCE_CACHE,
            )
        )
        ok_hmac = bool(
            AGENT_TOKEN
            and verify_tool_approval(
                AGENT_TOKEN,
                ts_hdr,
                sig_hdr,
                tool,
                arguments,
                workspace_subpath,
                nonce=nonce_hdr,
                target_node_id=node_hdr,
                replay_cache=DEFAULT_TOOL_NONCE_CACHE,
            )
        )
        if not (ok_ed25519 or ok_hmac):
            raise HTTPException(
                status_code=403,
                detail=(
                    f"Execution of mutating tool '{tool}' requires a valid "
                    "router-signed Ed25519 or HMAC approval assertion "
                    "(X-Splitch-Approval-Ts / X-Splitch-Approval-Sig)."
                ),
            )
    else:
        peer_host = request.client.host if request.client else ""
        has_router_approval = (
            request.headers.get("x-splitch-router-approved", "").strip() == "1"
        )
        if not (ALLOW_UNAUTH_TOOLS and has_router_approval and is_loopback_host(peer_host)):
            raise HTTPException(
                status_code=403,
                detail=(
                    f"Execution of mutating tool '{tool}' requires signed router auth "
                    "(configure SPLITCH_ROUTER_PUBLIC_KEY via `splitch secret init-agent-keys` "
                    "or SPLITCH_AGENT_TOKEN; local dev override: SPLITCH_ALLOW_UNAUTH_TOOLS=1)."
                ),
            )


@app.post("/tools/execute", response_model=ToolExecResponse)
async def execute_workspace_tool(req: ToolExecRequest, request: Request) -> ToolExecResponse:
    if not ENABLE_TOOLS:
        raise HTTPException(
            status_code=403,
            detail="Workspace tools are disabled on this node (start with --enable-tools or SPLITCH_ENABLE_TOOLS=1)",
        )
    require_workspace_acl(req.workspace_subpath, required_level_for_tool(req.tool))
    if req.tool in _MUTATING_WORKSPACE_TOOLS:
        _require_tool_approval(request, req.tool, req.arguments, req.workspace_subpath)
    if req.tool != "run_command":
        return await asyncio.to_thread(_exec_fs_tool, req)

    cmd = str(req.arguments.get("command", "")).strip()
    if not cmd:
        return ToolExecResponse(ok=False, output="Missing 'command' argument", exit_code=1)
    ws_root, cwd = _resolve_workspace_path(req.workspace_subpath, str(req.arguments.get("cwd", ".")))
    if not cwd.exists() or not cwd.is_dir():
        return ToolExecResponse(ok=False, output=f"Working dir not found: {cwd}", exit_code=1)

    raw_timeout = req.arguments.get("timeout_s")
    eff_timeout = _CMD_TIMEOUT_S
    if raw_timeout is not None:
        try:
            eff_timeout = max(1.0, min(180.0, float(raw_timeout)))
        except (TypeError, ValueError):
            eff_timeout = _CMD_TIMEOUT_S

    return await run_sandboxed_shell_command(
        cmd,
        ws_root,
        cwd,
        timeout_s=eff_timeout,
        sandbox_mode=CMD_SANDBOX,
        allow_net=CMD_SANDBOX_ALLOW_NET,
    )


@app.post("/mcp/execute", response_model=AgentMcpExecResponse)
async def execute_agent_mcp(req: AgentMcpExecRequest, request: Request) -> AgentMcpExecResponse:
    if not ENABLE_TOOLS:
        raise HTTPException(
            status_code=403,
            detail="Workspace tools are disabled on this node (start with --enable-tools or SPLITCH_ENABLE_TOOLS=1)",
        )
    if not req.command.strip():
        raise HTTPException(status_code=400, detail="MCP server missing command")
    require_workspace_acl(req.workspace_subpath, "exec")
    _require_tool_approval(
        request,
        "mcp_execute",
        {
            "server_id": req.server_id,
            "command": req.command,
            "args": req.args,
            "env": req.env,
            "action": req.action,
            "tool_name": req.tool_name,
            "arguments": req.arguments,
        },
        req.workspace_subpath,
    )
    # Ensure workspace_subpath is confined to WORKSPACE_ROOT before spawning
    _resolve_workspace_path(req.workspace_subpath, ".")
    env, cwd = build_stdio_mcp_env(req.env, WORKSPACE_ROOT, req.workspace_subpath)
    if req.action == "list_tools":
        tools = await run_stdio_mcp_list_tools(
            req.command,
            req.args,
            env,
            req.server_id,
            client_version=VERSION,
            cwd=cwd,
        )
        return AgentMcpExecResponse(ok=True, tools=tools)
    output = await run_stdio_mcp_call(
        req.command,
        req.args,
        env,
        req.tool_name,
        req.arguments,
        client_version=VERSION,
        cwd=cwd,
    )
    return AgentMcpExecResponse(ok=not output.startswith("MCP error:"), output=output)


# ── Signed Remote Self-Update & Rollback (Protected by Agent Auth Middleware) ─


def _schedule_delayed_restart(delay_s: float = 1.5) -> None:
    if os.getenv("PYTEST_CURRENT_TEST"):
        return

    async def _do_restart() -> None:
        await asyncio.sleep(delay_s)
        with contextlib.suppress(OSError, RuntimeError):
            await asyncio.to_thread(_restart_active_services)

    spawn_bg(_do_restart(), name="agent_restart")


@app.post("/system/update", response_model=UpdateResult)
async def agent_system_update(req: AgentUpdateRequest | None = None) -> UpdateResult:
    if not AGENT_TOKEN and ROUTER_PUBLIC_KEY is None:
        raise HTTPException(
            status_code=403,
            detail="Remote self-update requires configured agent authentication (AGENT_TOKEN or ROUTER_PUBLIC_KEY)",
        )
    body = req or AgentUpdateRequest()
    res = await asyncio.to_thread(
        perform_update,
        branch=body.branch,
        agent_only=True,
        restart_services=False,
        with_engine=body.with_engine,
        engine_channel=body.engine_channel,
        force=body.force,
    )
    if res.ok and (res.updated or res.ui_rebuilt):
        _schedule_delayed_restart(1.5)
    return res


@app.post("/desktop/sync-theme")
async def agent_sync_desktop_theme(theme: UiThemeConfig) -> dict:
    """
    Signed router -> agent theme push so worker nodes sync desktop/app-menu icons
    even when the system tray is closed or unauthenticated.
    """
    if os.getenv("SPLITCH_NO_DESKTOP", "").strip().lower() in ("1", "true", "yes"):
        return {"ok": True, "synced": False, "reason": "desktop_disabled"}

    def _do_sync() -> dict:
        from backend.desktop.shortcuts import desktop_shortcuts_installed, sync_desktop_icons

        if not desktop_shortcuts_installed():
            return {"ok": True, "synced": False, "reason": "no_shortcuts_installed"}
        res = sync_desktop_icons(theme)
        return {
            "ok": True,
            "synced": True,
            "tag": res["tag"],
            "updated_paths": res["updated_paths"],
        }

    return await asyncio.to_thread(_do_sync)


ENGINE_PROXY_ALLOWLIST: frozenset[str] = frozenset(
    {
        "v1/chat/completions",
        "v1/completions",
        "v1/embeddings",
        "v1/responses",
        "v1/messages",
        "v1/models",
        "infill",
        "tokenize",
        "detokenize",
    }
)


@app.api_route("/engine/proxy/{path:path}", methods=["GET", "POST"], include_in_schema=False)
async def proxy_local_engine(path: str, request: Request) -> Response:
    """Streaming SSE/JSON proxy from router to loopback-bound local inference engine."""
    clean_path = path.lstrip("/")
    if clean_path not in ENGINE_PROXY_ALLOWLIST:
        raise HTTPException(
            status_code=403,
            detail=f"Engine proxy path not allowlisted: {clean_path}",
        )

    base = ENGINE_URL.rstrip("/")
    target = f"{base}/{clean_path}"
    if request.url.query:
        target = f"{target}?{request.url.query}"

    fwd_headers: dict[str, str] = {}
    for hname in ("content-type", "accept"):
        val = request.headers.get(hname)
        if val:
            fwd_headers[hname] = val

    body = await request.body()
    proxy_read_timeout = max(
        60.0, float(os.getenv("SPLITCH_ENGINE_PROXY_TIMEOUT_S", "960.0") or 960.0)
    )
    client = httpx.AsyncClient(timeout=httpx.Timeout(proxy_read_timeout, connect=5.0))
    try:
        req_obj = client.build_request(
            request.method,
            target,
            content=body or None,
            headers=fwd_headers,
        )
        upstream = await client.send(req_obj, stream=True)
    except httpx.HTTPError as exc:
        await client.aclose()
        raise HTTPException(
            status_code=502,
            detail=f"Local inference engine unreachable: {exc}",
        ) from exc

    async def _stream():
        try:
            async for chunk in upstream.aiter_bytes():
                if chunk:
                    yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()

    ct = upstream.headers.get("content-type") or "application/json"
    return StreamingResponse(_stream(), status_code=upstream.status_code, media_type=ct)


@app.post("/system/rollback", response_model=UpdateResult)
async def agent_system_rollback(req: AgentRollbackRequest | None = None) -> UpdateResult:
    if not AGENT_TOKEN and ROUTER_PUBLIC_KEY is None:
        raise HTTPException(
            status_code=403,
            detail="Remote rollback requires configured agent authentication (AGENT_TOKEN or ROUTER_PUBLIC_KEY)",
        )
    body = req or AgentRollbackRequest()
    res = await asyncio.to_thread(
        perform_rollback,
        agent_only=True,
        to_sha=body.to_sha,
        force=body.force,
        restart_services=False,
    )
    if res.ok and res.updated:
        _schedule_delayed_restart(1.5)
    return res
