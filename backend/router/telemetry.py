"""Background telemetry poller, dynamic node registry, and WebSocket broadcaster."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import secrets
import ssl
import time
import uuid
from collections import deque
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from fastapi import WebSocket, WebSocketDisconnect
from pydantic import ValidationError

from backend.desktop.icons import normalize_accent_hex
from backend.router.auto_aliases import inventory_signature, recompute_auto_aliases
from backend.router.config import (
    SplitchConfig,
    default_data_root,
    load_control_state,
    save_control_state,
)
from backend.router.policy import (
    RouteDecision,
    check_node_eligibility,
    is_external_vram_busy,
    is_splitch_recently_active,
    watched_gpu_metrics,
)
from backend.router.trace_store import TraceStore
from backend.shared.engines import get_engine_status
from backend.shared.models import (
    AliasConfig,
    ClusterEvent,
    ControlState,
    DashboardSnapshot,
    NodeRegisterRequest,
    NodeStatus,
    NodeTelemetry,
    NodeUpdateRequest,
    TraceEntry,
    UiThemeConfig,
    UiThemeUpdate,
    UpdateSummary,
)
from backend.shared.secrets import (
    SecretVault,
    load_ed25519_private_key,
    public_key_to_compact,
    resolve_secret_value,
    sign_agent_request_ed25519,
)
from backend.shared.tasks import spawn_bg
from backend.shared.updater import check_update
from backend.version import __version__ as VERSION


class AgentEd25519Auth(httpx.Auth):
    """Per-request httpx Auth that signs the actual method, path, query, target node, nonce, and body bytes."""

    requires_request_body = True

    def __init__(self, cluster: ClusterState, *, node_id: str | None = None) -> None:
        self.cluster = cluster
        self.node_id = (node_id or "").strip()

    def auth_flow(self, request: httpx.Request):
        if self.cluster.agent_token:
            request.headers["Authorization"] = f"Bearer {self.cluster.agent_token}"
        if self.cluster.router_private_key is not None:
            raw_query = request.url.query
            query_str = raw_query.decode("ascii") if isinstance(raw_query, bytes) else str(raw_query or "")
            target_node = self.node_id or self.cluster.node_id_for_agent_url(str(request.url))
            sig_headers = sign_agent_request_ed25519(
                self.cluster.router_private_key,
                request.method,
                request.url.path,
                nonce=secrets.token_hex(8),
                body=request.content,
                target_node_id=target_node,
                query=query_str,
            )
            for k, v in sig_headers.items():
                request.headers[k] = v
        yield request


@dataclass
class GpuSlotLease:
    """Idempotent lease handle for an acquired GPU model slot + VRAM reservation."""

    node: NodeStatus
    target_model: str
    cluster: ClusterState
    released: bool = field(default=False, repr=False)

    def release(self) -> None:
        if not self.released:
            self.released = True
            self.cluster.release_gpu_slot(self.node, self.target_model)


class ClusterState:
    def __init__(self, config: SplitchConfig, data_dir: Path | None = None) -> None:
        self.config = config
        self.data_dir = data_dir
        self.started_at = time.time()
        self.state_path = Path(config.router.state_file)
        self.control: ControlState = load_control_state(self.state_path)
        data_root = data_dir or (default_data_root() / "data")
        self.vault = SecretVault(data_root)
        self.trace_store = TraceStore(data_root / "traces.db")
        try:
            self.agent_token: str = resolve_secret_value(
                os.getenv("SPLITCH_AGENT_TOKEN", ""), vault=self.vault
            )
        except (OSError, PermissionError, ValueError):
            self.agent_token = ""
        self.router_private_key = None
        self.router_public_key_compact: str = ""
        raw_priv = os.getenv("SPLITCH_ROUTER_PRIVATE_KEY", "").strip()
        if not raw_priv and data_dir is not None:
            default_priv = data_dir / "router_ed25519.pem"
            if default_priv.is_file():
                raw_priv = str(default_priv)
        if raw_priv:
            with contextlib.suppress(OSError, PermissionError, ValueError, TypeError):
                self.router_private_key = load_ed25519_private_key(raw_priv)
                self.router_public_key_compact = public_key_to_compact(
                    self.router_private_key.public_key()
                )
        self.nodes: dict[str, NodeStatus] = {
            n.id: NodeStatus(
                node_id=n.id,
                display_name=n.display_name,
                role=n.role,
                yield_on_gaming=n.yield_on_gaming,
                yield_gpu_indices=list(n.yield_gpu_indices),
                agent_url=n.agent_url.rstrip("/"),
                engine_url=n.engine_url.rstrip("/"),
                media_url=n.media_url.rstrip("/"),
            )
            for n in config.nodes
        }
        self._overridden_node_ids: set[str] = set()
        self._load_dynamic_nodes()
        self.theme: UiThemeConfig = self._load_ui_theme()
        self.aliases: dict[str, AliasConfig] = {a.alias: a for a in config.aliases}
        self.deleted_aliases: set[str] = set()
        self.traces: deque[TraceEntry] = deque(maxlen=config.router.max_traces)
        self._ws_clients: set[WebSocket] = set()
        self._poll_client: httpx.AsyncClient | None = None
        self._proxy_client: httpx.AsyncClient | None = None
        self._agent_client: httpx.AsyncClient | None = None
        self._poll_task: asyncio.Task | None = None
        self.update_summary: UpdateSummary | None = None
        self._update_check_task: asyncio.Task | None = None
        self._broadcast_task: asyncio.Task[Any] | None = None
        self.active_model_slots: dict[tuple[str, str], int] = {}
        self.reserved_vram_mb: dict[tuple[str, str], float] = {}
        self.metric_requests: dict[tuple[str, str, str, int], int] = {}
        self.metric_failovers: dict[str, int] = {}
        self.metric_gaming_yields: dict[str, int] = {}
        self.metric_circuit_breaks: dict[str, int] = {}
        self.metric_tokens_generated: dict[tuple[str, str], int] = {}
        self._last_model_inventory_sig: tuple[Any, ...] | None = None
        self._last_auto_alias_perf_ts: float = 0.0
        self._last_auto_alias_recompute_ts: float = 0.0
        self._last_model_load_ms: dict[tuple[str, str], float] = {}

    CIRCUIT_BREAKER_THRESHOLD = 3
    CIRCUIT_BREAKER_COOLDOWN_S = 15.0

    def record_node_success(self, node: NodeStatus) -> None:
        node.consecutive_failures = 0
        node.circuit_open_until = 0.0

    def record_node_failure(self, node: NodeStatus) -> bool:
        """Record an upstream connect/5xx failure. Returns True if this tripped the circuit."""
        node.consecutive_failures += 1
        if node.consecutive_failures >= self.CIRCUIT_BREAKER_THRESHOLD:
            was_open = node.circuit_open_until > time.time()
            node.circuit_open_until = time.time() + self.CIRCUIT_BREAKER_COOLDOWN_S
            if not was_open:
                self.metric_circuit_breaks[node.node_id] = (
                    self.metric_circuit_breaks.get(node.node_id, 0) + 1
                )
                self._schedule_event(
                    "circuit_open",
                    node.node_id,
                    f"{node.consecutive_failures} consecutive upstream errors",
                )
            return not was_open
        return False

    def acquire_gpu_slot(
        self, node: NodeStatus, target_model: str, est_vram_mb: float = 0.0
    ) -> None:
        key = (node.node_id, target_model)
        self.active_model_slots[key] = self.active_model_slots.get(key, 0) + 1
        node.in_flight += 1
        t = node.telemetry
        already_loaded = bool(
            t is not None
            and any(
                m.id == target_model and m.status == "loaded"
                for m in (*t.models, *t.strata_models, *t.mlx_models)
            )
        )
        if not already_loaded and est_vram_mb > 0 and key not in self.reserved_vram_mb:
            self.reserved_vram_mb[key] = est_vram_mb

    def release_gpu_slot(self, node: NodeStatus, target_model: str) -> None:
        key = (node.node_id, target_model)
        cur = self.active_model_slots.get(key, 0)
        if cur <= 1:
            self.active_model_slots.pop(key, None)
            self.reserved_vram_mb.pop(key, None)
        else:
            self.active_model_slots[key] = cur - 1
        node.in_flight = max(0, node.in_flight - 1)

    def acquire_gpu_lease(
        self, node: NodeStatus, target_model: str, est_vram_mb: float = 0.0
    ) -> GpuSlotLease:
        """Acquire a GPU slot + VRAM reservation and return an idempotent lease handle."""
        self.acquire_gpu_slot(node, target_model, est_vram_mb=est_vram_mb)
        return GpuSlotLease(node=node, target_model=target_model, cluster=self)

    @contextlib.contextmanager
    def gpu_lease(
        self, node: NodeStatus, target_model: str, est_vram_mb: float = 0.0
    ) -> Iterator[GpuSlotLease]:
        """Context-managed GPU slot lease guaranteeing release on exit."""
        lease = self.acquire_gpu_lease(node, target_model, est_vram_mb=est_vram_mb)
        try:
            yield lease
        finally:
            lease.release()

    def node_id_for_agent_url(self, url: str) -> str:
        """Return the enrolled `node_id` matching an outbound agent URL prefix, or ''."""
        raw = (url or "").strip().rstrip("/")
        if not raw:
            return ""
        for node in self.nodes.values():
            base = (node.agent_url or "").strip().rstrip("/")
            if base and (raw == base or raw.startswith((f"{base}/", f"{base}?"))):
                return node.node_id
        return ""

    def agent_auth(self, node_id: str | None = None) -> httpx.Auth:
        return AgentEd25519Auth(self, node_id=node_id)

    def resolve_upstream_target(
        self, decision: RouteDecision, endpoint: str
    ) -> tuple[str, httpx.Auth | None]:
        """Return `(target_url, auth)` routing agent-backed nodes through signed agent proxies."""
        if decision.use_strata_proxy:
            return (
                f"{decision.node.agent_url}/strata/proxy{endpoint}",
                self.agent_auth(decision.node.node_id),
            )
        if decision.use_mlx_proxy:
            return (
                f"{decision.node.agent_url}/mlx/proxy{endpoint}",
                self.agent_auth(decision.node.node_id),
            )
        if (decision.node.agent_url or "").strip():
            return (
                f"{decision.node.agent_url.rstrip('/')}/engine/proxy{endpoint}",
                self.agent_auth(decision.node.node_id),
            )
        return f"{decision.node.engine_url}{endpoint}", None

    def agent_headers(
        self,
        method: str = "ANY",
        path: str = "*",
        *,
        body: bytes = b"",
        target_node_id: str = "",
        query: str = "",
    ) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self.agent_token:
            headers["Authorization"] = f"Bearer {self.agent_token}"
        if self.router_private_key is not None:
            headers.update(
                sign_agent_request_ed25519(
                    self.router_private_key,
                    method,
                    path,
                    nonce=secrets.token_hex(8),
                    body=body,
                    target_node_id=target_node_id,
                    query=query,
                )
            )
        return headers

    def _dynamic_nodes_path(self) -> Path | None:
        if self.data_dir is None:
            return None
        return self.data_dir / "nodes.json"

    def _ui_theme_path(self) -> Path | None:
        if self.data_dir is None:
            return None
        return self.data_dir / "ui_theme.json"

    def _load_ui_theme(self) -> UiThemeConfig:
        p = self._ui_theme_path()
        if not p or not p.exists():
            return UiThemeConfig()
        try:
            return UiThemeConfig.model_validate(json.loads(p.read_text(encoding="utf-8")))
        except (OSError, ValueError, ValidationError):
            return UiThemeConfig()

    async def _persist_ui_theme(self) -> None:
        p = self._ui_theme_path()
        if not p:
            return
        payload = self.theme.model_dump_json(indent=2)

        def _write_theme() -> None:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(payload + "\n", encoding="utf-8")
            if os.name != "nt":
                with contextlib.suppress(OSError):
                    p.chmod(0o600)

        await asyncio.to_thread(_write_theme)

    def _load_dynamic_nodes(self) -> None:
        p = self._dynamic_nodes_path()
        if not p or not p.exists():
            return
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                for item in raw:
                    reg = NodeRegisterRequest.model_validate(item)
                    if reg.id in self.nodes:
                        self._overridden_node_ids.add(reg.id)
                    self.nodes[reg.id] = NodeStatus(
                        node_id=reg.id,
                        display_name=reg.display_name,
                        role=reg.role,
                        yield_on_gaming=reg.yield_on_gaming,
                        yield_gpu_indices=list(reg.yield_gpu_indices),
                        agent_url=reg.agent_url.rstrip("/"),
                        engine_url=reg.engine_url.rstrip("/"),
                        media_url=reg.media_url.rstrip("/"),
                    )
        except (OSError, ValueError, ValidationError):
            return

    async def _persist_dynamic_nodes(self) -> None:
        p = self._dynamic_nodes_path()
        if not p:
            return
        p.parent.mkdir(parents=True, exist_ok=True)
        static_ids = {n.id for n in self.config.nodes}
        dynamic = [
            NodeRegisterRequest(
                id=n.node_id,
                display_name=n.display_name,
                role=n.role,
                yield_on_gaming=n.yield_on_gaming,
                yield_gpu_indices=list(n.yield_gpu_indices),
                agent_url=n.agent_url,
                engine_url=n.engine_url,
                media_url=n.media_url,
            ).model_dump()
            for n in self.nodes.values()
            if n.node_id not in static_ids or n.node_id in self._overridden_node_ids
        ]
        def _write_nodes() -> None:
            p.write_text(json.dumps(dynamic, indent=2), encoding="utf-8")
            if os.name != "nt":
                with contextlib.suppress(OSError):
                    p.chmod(0o600)

        await asyncio.to_thread(_write_nodes)

    async def register_node(self, req: NodeRegisterRequest) -> NodeStatus:
        node = NodeStatus(
            node_id=req.id,
            display_name=req.display_name,
            role=req.role,
            yield_on_gaming=req.yield_on_gaming,
            yield_gpu_indices=list(req.yield_gpu_indices),
            agent_url=req.agent_url.rstrip("/"),
            engine_url=req.engine_url.rstrip("/"),
            media_url=req.media_url.rstrip("/"),
        )
        self.nodes[req.id] = node
        await self._persist_dynamic_nodes()
        if self._poll_client is not None:
            await self._poll_single(node)
        await self.broadcast_snapshot()
        return node

    async def update_node(self, node_id: str, patch: NodeUpdateRequest) -> NodeStatus | None:
        node = self.nodes.get(node_id)
        if node is None:
            return None
        if patch.display_name is not None and patch.display_name.strip():
            node.display_name = patch.display_name.strip()
        if patch.role is not None:
            node.role = patch.role
        if patch.yield_on_gaming is not None:
            node.yield_on_gaming = patch.yield_on_gaming
        if patch.yield_gpu_indices is not None:
            node.yield_gpu_indices = list(patch.yield_gpu_indices)
        if patch.agent_url is not None and patch.agent_url.strip():
            node.agent_url = patch.agent_url.strip().rstrip("/")
        if patch.engine_url is not None and patch.engine_url.strip():
            node.engine_url = patch.engine_url.strip().rstrip("/")
        if patch.media_url is not None:
            node.media_url = patch.media_url.strip().rstrip("/")
        self._overridden_node_ids.add(node_id)
        await self._persist_dynamic_nodes()
        if self._poll_client is not None:
            await self._poll_single(node)
        await self.broadcast_snapshot()
        return node

    async def remove_node(self, node_id: str) -> bool:
        if node_id not in self.nodes:
            return False
        del self.nodes[node_id]
        if self.control.force_node == node_id:
            self.control.force_node = "auto"
            await save_control_state(self.state_path, self.control)
        await self._persist_dynamic_nodes()
        await self.broadcast_snapshot()
        return True

    @property
    def httpx_verify(self) -> bool | ssl.SSLContext:
        ca_bundle = (
            os.getenv("SPLITCH_CA_BUNDLE", "").strip() or self.config.tls.ca_bundle.strip()
        )
        if not ca_bundle:
            default_ca = default_data_root() / "certs" / "cluster-ca.pem"
            if default_ca.is_file():
                ca_bundle = str(default_ca)
        if ca_bundle:
            with contextlib.suppress(OSError, ssl.SSLError):
                return ssl.create_default_context(cafile=ca_bundle)
            return True
        return True

    async def reload_http_clients(self) -> None:
        """Recreate shared httpx clients so updated Cluster CA trust takes effect immediately."""
        verify = self.httpx_verify
        old_poll, old_proxy, old_agent = self._poll_client, self._proxy_client, self._agent_client
        self._poll_client = httpx.AsyncClient(
            timeout=httpx.Timeout(3.0, connect=1.5),
            verify=verify,
        )
        self._proxy_client = httpx.AsyncClient(
            timeout=httpx.Timeout(
                connect=5.0,
                read=max(60.0, float(os.getenv("SPLITCH_PROXY_READ_TIMEOUT_S", "900.0") or 900.0)),
                write=30.0,
                pool=10.0,
            ),
            limits=httpx.Limits(max_keepalive_connections=16, max_connections=64),
            verify=verify,
        )
        self._agent_client = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=5.0, read=60.0, write=30.0, pool=10.0),
            limits=httpx.Limits(max_keepalive_connections=16, max_connections=64),
            auth=self.agent_auth(),
            verify=verify,
        )
        for c in (old_poll, old_proxy, old_agent):
            if c is not None and not c.is_closed:
                with contextlib.suppress(Exception):
                    await c.aclose()

    @property
    def proxy_client(self) -> httpx.AsyncClient:
        assert self._proxy_client is not None
        return self._proxy_client

    @contextlib.asynccontextmanager
    async def agent_http(
        self,
        *,
        timeout: float = 15.0,
        headers: dict[str, str] | None = None,
    ) -> AsyncIterator[httpx.AsyncClient]:
        """Yield shared keep-alive agent client when started, else per-call AsyncClient."""
        if self._agent_client is not None and not self._agent_client.is_closed:
            yield self._agent_client
            return
        async with httpx.AsyncClient(
            timeout=timeout,
            auth=self.agent_auth(),
            verify=self.httpx_verify,
            headers=headers,
        ) as client:
            yield client

    async def start(self) -> None:
        verify = self.httpx_verify
        self._poll_client = httpx.AsyncClient(
            timeout=httpx.Timeout(3.0, connect=1.5),
            verify=verify,
        )
        self._proxy_client = httpx.AsyncClient(
            timeout=httpx.Timeout(
                connect=5.0,
                read=max(60.0, float(os.getenv("SPLITCH_PROXY_READ_TIMEOUT_S", "900.0") or 900.0)),
                write=30.0,
                pool=10.0,
            ),
            limits=httpx.Limits(max_keepalive_connections=16, max_connections=64),
            verify=verify,
        )
        self._agent_client = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=5.0, read=60.0, write=30.0, pool=10.0),
            limits=httpx.Limits(max_keepalive_connections=16, max_connections=64),
            auth=self.agent_auth(),
            verify=verify,
        )
        if not self.traces:
            with contextlib.suppress(Exception):
                for tr in reversed(await self.trace_store.recent_traces(self.config.router.max_traces)):
                    self.traces.appendleft(tr)
        await self.poll_all_nodes()
        self._poll_task = asyncio.create_task(self._poll_loop())
        if not os.getenv("PYTEST_CURRENT_TEST") and self._update_check_interval_s() > 0:
            self._update_check_task = asyncio.create_task(self._update_check_loop())

    async def stop(self) -> None:
        if self._broadcast_task:
            self._broadcast_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._broadcast_task
        if self._update_check_task:
            self._update_check_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._update_check_task
        if self._poll_task:
            self._poll_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._poll_task
        if self._poll_client:
            await self._poll_client.aclose()
            self._poll_client = None
        if self._proxy_client:
            await self._proxy_client.aclose()
            self._proxy_client = None
        if self._agent_client:
            await self._agent_client.aclose()
            self._agent_client = None

    @staticmethod
    def _update_check_interval_s() -> float:
        raw = os.getenv("SPLITCH_UPDATE_CHECK_INTERVAL_S", "21600").strip()
        try:
            return max(0.0, float(raw))
        except ValueError:
            return 21600.0

    async def refresh_update_summary(self, *, fetch_remote: bool = True) -> UpdateSummary:
        up_status = None
        eng_status = None
        with contextlib.suppress(OSError, RuntimeError, ValueError):
            up_status = await asyncio.to_thread(check_update, fetch_remote=fetch_remote)
        with contextlib.suppress(OSError, RuntimeError, ValueError):
            eng_status = await asyncio.to_thread(get_engine_status, check_remote=fetch_remote)
        summary = UpdateSummary(
            update_available=bool(up_status and up_status.update_available),
            behind_count=int(up_status.behind_count) if up_status else 0,
            local_sha=(up_status.local_sha if up_status else "") or "",
            remote_sha=(up_status.remote_sha if up_status else "") or "",
            remote_version=(up_status.remote_version if up_status else "") or "",
            checked_at=time.time(),
            engine_update_available=bool(eng_status and eng_status.update_available),
            runtime_update_available=bool(eng_status and eng_status.runtime_update_available),
            engine_backend_mismatch=bool(eng_status and eng_status.backend_mismatch),
            installed_engine_backend=(eng_status.installed_backend if eng_status else "") or "",
            recommended_engine_backend=(eng_status.recommended_backend if eng_status else "") or "",
            latest_llama_tag=(eng_status.latest_llama_tag if eng_status else "") or "",
        )
        self.update_summary = summary
        await self.broadcast_snapshot()
        return summary

    async def _update_check_loop(self) -> None:
        await asyncio.sleep(15.0)
        while True:
            await self.refresh_update_summary(fetch_remote=True)
            interval = self._update_check_interval_s()
            if interval <= 0:
                return
            await asyncio.sleep(interval)

    async def _auto_evict_loaded_models(
        self, node: NodeStatus, telemetry: NodeTelemetry
    ) -> None:
        if self._poll_client is None or node.in_flight > 0:
            return
        loaded = [m for m in telemetry.models if m.status == "loaded"]
        for m in loaded:
            if telemetry.engine == "llama-server":
                safe_slug = "".join(c if c.isalnum() or c in "._-" else "_" for c in m.id).strip("._")[:64] or "default"
                with contextlib.suppress(httpx.HTTPError, OSError):
                    await self._poll_client.post(
                        f"{node.agent_url}/kv/save",
                        json={"key": f"evict_{safe_slug}_slot0", "model": m.id, "slot_id": 0},
                        auth=self.agent_auth(),
                        timeout=8.0,
                    )
            with contextlib.suppress(httpx.HTTPError, OSError):
                resp = await self._poll_client.post(
                    f"{node.agent_url}/models/unload",
                    json={"model": m.id},
                    auth=self.agent_auth(),
                    timeout=10.0,
                )
                if resp.status_code < 400:
                    m.status = "unloaded"
        if telemetry.strata_healthy:
            with contextlib.suppress(httpx.HTTPError, OSError):
                resp = await self._poll_client.post(
                    f"{node.agent_url}/strata/stop",
                    json={},
                    auth=self.agent_auth(),
                    timeout=12.0,
                )
                if resp.status_code < 400:
                    telemetry.strata_healthy = False
                    telemetry.strata_active_model = ""
                    telemetry.strata_models = []
        if telemetry.mlx_healthy:
            with contextlib.suppress(httpx.HTTPError, OSError):
                resp = await self._poll_client.post(
                    f"{node.agent_url}/mlx/stop",
                    json={},
                    auth=self.agent_auth(),
                    timeout=12.0,
                )
                if resp.status_code < 400:
                    telemetry.mlx_healthy = False
                    telemetry.mlx_active_model = ""
        if telemetry.jeveration_healthy:
            with contextlib.suppress(httpx.HTTPError, OSError):
                resp = await self._poll_client.post(
                    f"{node.agent_url}/jeveration/stop",
                    json={},
                    auth=self.agent_auth(),
                    timeout=12.0,
                )
                if resp.status_code < 400:
                    telemetry.jeveration_healthy = False
        if telemetry.colibri_healthy:
            with contextlib.suppress(httpx.HTTPError, OSError):
                resp = await self._poll_client.post(
                    f"{node.agent_url}/colibri/stop",
                    json={},
                    auth=self.agent_auth(),
                    timeout=12.0,
                )
                if resp.status_code < 400:
                    telemetry.colibri_healthy = False
        if telemetry.media_healthy:
            with contextlib.suppress(httpx.HTTPError, OSError):
                resp = await self._poll_client.post(
                    f"{node.agent_url}/media/engine/stop",
                    json={},
                    auth=self.agent_auth(),
                    timeout=12.0,
                )
                if resp.status_code < 400:
                    telemetry.media_healthy = False

    async def persist_aliases(self) -> None:
        base_dir = self.data_dir or (default_data_root() / "data")
        aliases_file = base_dir / "aliases.json"
        base_dir.mkdir(parents=True, exist_ok=True)
        payload = json.dumps([a.model_dump() for a in self.aliases.values()], indent=2)
        await asyncio.to_thread(aliases_file.write_text, payload, "utf-8")

    async def persist_deleted_aliases(self) -> None:
        base_dir = self.data_dir or (default_data_root() / "data")
        tomb_file = base_dir / "deleted_aliases.json"
        base_dir.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(sorted(self.deleted_aliases), indent=2)
        await asyncio.to_thread(tomb_file.write_text, payload, "utf-8")

    async def auto_heal_aliases_for_node(self, node: NodeStatus) -> list[str]:
        """Rebind broken/placeholder aliases targeting `node` once real models are indexed."""
        t = node.telemetry
        if t is None or not t.models:
            return []
        real_ids = [
            m.id
            for m in t.models
            if m.id and not any(skip in m.id.lower() for skip in ("mmproj", "imatrix"))
        ]
        if not real_ids:
            return []
        available_set = set(real_ids)
        embed_tokens = ("embed", "bge-", "bge_", "nomic", "e5-", "gte-", "mxbai", "minilm")
        embed_ids = [m for m in real_ids if any(tok in m.lower() for tok in embed_tokens)]
        gen_ids = [m for m in real_ids if m not in embed_ids]

        healed: list[str] = []
        for alias in self.aliases.values():
            if alias.managed_by == "auto":
                continue
            replacement = (embed_ids[0] if embed_ids else None) if alias.task_kind == "embed" else (gen_ids[0] if gen_ids else None)
            if not replacement:
                continue
            changed = False
            if alias.primary_node == node.node_id and alias.primary_model not in available_set:
                alias.primary_model = replacement
                changed = True
            if (
                alias.fallback_node == node.node_id
                and alias.fallback_model
                and alias.fallback_model not in available_set
            ):
                alias.fallback_model = replacement
                changed = True
            if changed:
                healed.append(alias.alias)

        if healed:
            with contextlib.suppress(OSError):
                await self.persist_aliases()
        return healed

    async def sync_auto_aliases(self, *, force: bool = False) -> list[str]:
        """Recompute capability-based auto aliases when cluster inventory or perf stats refresh."""
        sig = inventory_signature(self.nodes)
        now = time.time()
        inv_changed = sig != self._last_model_inventory_sig
        perf_stale = (now - self._last_auto_alias_perf_ts) >= 60.0
        if not force:
            if not inv_changed and not perf_stale:
                return []
            if (
                self._last_auto_alias_recompute_ts > 0.0
                and (now - self._last_auto_alias_recompute_ts) < 15.0
                and not inv_changed
            ):
                return []
        trigger = "force" if force else ("inventory" if inv_changed else "perf_stale")
        self._last_model_inventory_sig = sig
        self._last_auto_alias_perf_ts = now
        self._last_auto_alias_recompute_ts = now
        perf_stats: dict[tuple[str, str], dict[str, float]] = {}
        with contextlib.suppress(OSError, RuntimeError):
            perf_stats = await self.trace_store.node_model_stats(86400.0)
        changed, updated = recompute_auto_aliases(
            self.nodes,
            self.aliases,
            perf_stats=perf_stats or None,
            suppressed_roles=self.deleted_aliases or None,
            trigger=trigger,
            force=force,
        )
        if changed:
            with contextlib.suppress(OSError):
                await self.persist_aliases()
            if updated:
                self._schedule_event("auto_aliases_updated", "router", ",".join(updated))
        return updated

    async def _poll_single(self, node: NodeStatus) -> None:
        assert self._poll_client is not None
        was_online = node.online
        t0 = time.perf_counter()
        try:
            resp = await self._poll_client.get(
                f"{node.agent_url}/metrics",
                auth=self.agent_auth(),
            )
            resp.raise_for_status()
            telemetry = NodeTelemetry.model_validate(resp.json())
            node.poll_failures = 0
            node.poll_successes += 1
            online_threshold = max(1, int(self.config.router.health_online_threshold))
            if not node.ever_online or node.poll_successes >= online_threshold:
                node.online = True
                node.ever_online = True
            node.telemetry = telemetry
            node.latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            for m in telemetry.models:
                if m.last_load_ms is not None:
                    load_key = (node.node_id, m.id)
                    if self._last_model_load_ms.get(load_key) != m.last_load_ms:
                        self._last_model_load_ms[load_key] = m.last_load_ms
                        kind_lbl = m.last_load_kind or "unknown"
                        self._schedule_event(
                            "model_load",
                            node.node_id,
                            f"{m.id} ({kind_lbl}, {m.last_load_ms:.0f}ms)",
                        )
            if telemetry.engine_healthy or telemetry.strata_healthy or telemetry.mlx_healthy:
                self.record_node_success(node)
            if (
                node.online
                and not was_online
                and self.theme.updated_at > 0
                and not os.getenv("PYTEST_CURRENT_TEST")
                and os.getenv("SPLITCH_SYNC_DESKTOP_ON_ROUTER", "1") != "0"
            ):
                spawn_bg(
                    self._push_theme_to_node(node, self.theme.model_dump(mode="json"))
                )
            if node.online and telemetry.models:
                await self.auto_heal_aliases_for_node(node)
            if node.in_flight > 0:
                node.last_splitch_work_ts = time.time()
            non_llm_mb, gpu_util, _, _ = watched_gpu_metrics(node)
            is_ext_gpu_busy = node.role == "gpu" and (
                is_external_vram_busy(node, self.config.guards)
                or (
                    gpu_util >= self.config.guards.max_external_gpu_util_percent
                    and not is_splitch_recently_active(node)
                )
            )
            if is_ext_gpu_busy and node.yield_on_gaming:
                was_yielded = node.yield_until_ts > time.time()
                if self.config.guards.yield_cooldown_s > 0:
                    node.yield_until_ts = time.time() + self.config.guards.yield_cooldown_s
                if not was_yielded:
                    self.metric_gaming_yields[node.node_id] = (
                        self.metric_gaming_yields.get(node.node_id, 0) + 1
                    )
                    self._schedule_event(
                        "gaming_yield",
                        node.node_id,
                        f"non_llm={non_llm_mb:.0f}MB util={gpu_util:.0f}%",
                    )
                if self.config.guards.auto_evict_on_yield and node.in_flight == 0:
                    await self._auto_evict_loaded_models(node, telemetry)
            if node.online and not was_online:
                self._schedule_event("node_online", node.node_id)
            node.busy_reason = check_node_eligibility(
                node, "", self.control, self.config.guards
            )
        except (httpx.HTTPError, ValueError, ValidationError):
            node.poll_successes = 0
            node.poll_failures += 1
            offline_threshold = max(1, int(self.config.router.health_offline_threshold))
            if not node.ever_online or node.poll_failures >= offline_threshold:
                if was_online:
                    self._schedule_event("node_offline", node.node_id)
                node.online = False
                node.latency_ms = 0.0
                node.busy_reason = f"{node.node_id}_offline"

    async def poll_all_nodes(self) -> None:
        if not self.nodes:
            return
        await asyncio.gather(*(self._poll_single(n) for n in self.nodes.values()))
        await self.sync_auto_aliases()
        await self.broadcast_snapshot()

    async def _poll_loop(self) -> None:
        while True:
            await asyncio.sleep(self.config.router.poll_interval_s)
            await self.poll_all_nodes()

    def build_snapshot(self) -> DashboardSnapshot:
        for node in self.nodes.values():
            node.busy_reason = check_node_eligibility(
                node, "", self.control, self.config.guards
            )
            node.reserved_vram_mb = round(
                sum(mb for (nid, _), mb in self.reserved_vram_mb.items() if nid == node.node_id),
                1,
            )
            node.active_model_slots = {
                mid: cnt
                for (nid, mid), cnt in self.active_model_slots.items()
                if nid == node.node_id
            }
        return DashboardSnapshot(
            version=VERSION,
            uptime_s=round(time.time() - self.started_at, 1),
            control=self.control,
            theme=self.theme,
            nodes=list(self.nodes.values()),
            aliases=list(self.aliases.values()),
            deleted_aliases=sorted(self.deleted_aliases),
            traces=list(self.traces),
            update_summary=self.update_summary,
        )

    async def _push_theme_to_node(
        self, node: NodeStatus, theme_payload: dict[str, Any]
    ) -> bool:
        """Best-effort signed push of active UI theme to a worker node's desktop icons."""
        client = self._poll_client
        if client is None or not node.online:
            return False
        try:
            resp = await client.post(
                f"{node.agent_url}/desktop/sync-theme",
                json=theme_payload,
                auth=self.agent_auth(),
                timeout=8.0,
            )
            return resp.status_code == 200
        except (httpx.HTTPError, OSError):
            return False

    async def update_theme(self, update: UiThemeUpdate) -> UiThemeConfig:
        if update.accent is not None:
            raw = update.accent.strip()
            if raw and not normalize_accent_hex(raw):
                raise ValueError("accent must be empty or a 6-digit hex color like #a78bfa")
            self.theme.accent = normalize_accent_hex(raw)
        if update.scheme is not None:
            self.theme.scheme = update.scheme
        if update.surface is not None:
            self.theme.surface = update.surface
        if update.resolved_light is not None:
            self.theme.resolved_light = update.resolved_light
        self.theme.updated_at = time.time()
        await self._persist_ui_theme()
        await self.broadcast_snapshot()
        # Best-effort dual-path icon sync:
        # 1) Local host shortcuts (without fragile DISPLAY env gating under systemd/launchd)
        # 2) Signed push to all online agents so remote PCs/Macs/Windows sync even without tray
        if (
            not os.getenv("PYTEST_CURRENT_TEST")
            and os.getenv("SPLITCH_SYNC_DESKTOP_ON_ROUTER", "1") != "0"
        ):
            theme_copy = self.theme.model_copy()

            def _sync_local_host_icons() -> None:
                from backend.desktop.shortcuts import (
                    desktop_shortcuts_installed,
                    sync_desktop_icons,
                )

                if (
                    os.getenv("SPLITCH_NO_DESKTOP", "").strip().lower() not in ("1", "true", "yes")
                    and desktop_shortcuts_installed()
                ):
                    with contextlib.suppress(OSError, RuntimeError, ValueError):
                        sync_desktop_icons(theme_copy)

            spawn_bg(asyncio.to_thread(_sync_local_host_icons))
            theme_json = theme_copy.model_dump(mode="json")
            for node in list(self.nodes.values()):
                if node.online:
                    spawn_bg(self._push_theme_to_node(node, theme_json))
        return self.theme

    async def update_control(
        self, gaming_mode: bool | None = None, force_node: str | None = None
    ) -> ControlState:
        if gaming_mode is not None:
            self.control.gaming_mode = gaming_mode
            if gaming_mode:
                for node in list(self.nodes.values()):
                    if node.online and node.yield_on_gaming and node.telemetry is not None:
                        spawn_bg(self._auto_evict_loaded_models(node, node.telemetry))
            else:
                for node in list(self.nodes.values()):
                    if node.yield_on_gaming:
                        node.yield_until_ts = 0.0
                        if node.busy_reason in ("gaming_yield", f"{node.node_id}_gpu_cooldown"):
                            node.busy_reason = None
        if force_node is not None and (force_node == "auto" or force_node in self.nodes):
            self.control.force_node = force_node
        await save_control_state(self.state_path, self.control)
        await self.broadcast_snapshot()
        return self.control

    def _schedule_event(self, kind: str, node_id: str, detail: str = "") -> None:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        spawn_bg(self.record_event(kind, node_id, detail))

    async def record_event(
        self,
        kind: str,
        node_id: str,
        detail: str = "",
    ) -> None:
        event = ClusterEvent(
            id=uuid.uuid4().hex[:10],
            timestamp=time.time(),
            kind=kind,  # type: ignore[arg-type]
            node_id=node_id,
            detail=detail,
        )
        with contextlib.suppress(Exception):
            await self.trace_store.append_event(event)

    async def record_trace(self, entry: TraceEntry) -> None:
        self.traces.appendleft(entry)
        req_key = (entry.resolved_node, entry.resolved_model, entry.endpoint, entry.status_code)
        self.metric_requests[req_key] = self.metric_requests.get(req_key, 0) + 1
        if entry.fallback_reason:
            self.metric_failovers[entry.fallback_reason] = (
                self.metric_failovers.get(entry.fallback_reason, 0) + 1
            )
        if entry.completion_tokens > 0:
            tok_key = (entry.resolved_node, entry.resolved_model)
            self.metric_tokens_generated[tok_key] = (
                self.metric_tokens_generated.get(tok_key, 0) + entry.completion_tokens
            )
        with contextlib.suppress(Exception):
            await self.trace_store.append_trace(entry)
        self.schedule_broadcast()

    def schedule_broadcast(self, delay_s: float = 0.1) -> None:
        """Coalesce rapid trace/status updates into a single WS snapshot broadcast."""
        if not self._ws_clients:
            return
        if self._broadcast_task is not None and not self._broadcast_task.done():
            return

        async def _debounced() -> None:
            await asyncio.sleep(delay_s)
            await self.broadcast_snapshot()

        self._broadcast_task = asyncio.create_task(_debounced())

    def register_ws(self, ws: WebSocket) -> None:
        self._ws_clients.add(ws)

    def unregister_ws(self, ws: WebSocket) -> None:
        self._ws_clients.discard(ws)

    async def broadcast_snapshot(self, send_timeout_s: float = 2.0) -> None:
        if not self._ws_clients:
            return
        raw_payload = self.build_snapshot().model_dump_json()
        clients = list(self._ws_clients)

        async def _send_one(ws: WebSocket) -> WebSocket | None:
            try:
                await asyncio.wait_for(ws.send_text(raw_payload), timeout=send_timeout_s)
                return None
            except (TimeoutError, WebSocketDisconnect, RuntimeError, OSError):
                return ws

        results = await asyncio.gather(*(_send_one(ws) for ws in clients))
        for dead_ws in results:
            if dead_ws is not None:
                self._ws_clients.discard(dead_ws)

    async def proxy_model_action(
        self, node_id: str, action: str, model: str
    ) -> tuple[int, dict[str, Any]]:
        node = self.nodes.get(node_id)
        if not node or not node.online:
            return 503, {"detail": f"Node '{node_id}' is offline"}
        assert self._poll_client is not None
        try:
            resp = await self._poll_client.post(
                f"{node.agent_url}/models/{action}",
                json={"model": model},
                auth=self.agent_auth(),
                timeout=60.0 if action == "load" else 15.0,
            )
            await self._poll_single(node)
            await self.broadcast_snapshot()
            try:
                return resp.status_code, resp.json()
            except ValueError:
                return resp.status_code, {"detail": resp.text[:300]}
        except httpx.HTTPError as exc:
            return 502, {"detail": str(exc)}
