"""
splitch-router (:8080)
Hardware-aware multi-node OpenAI-compatible gateway, telemetry hub,
model/MCP/skills control plane, Agent Chat backend, and static dashboard host.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import os
import re
import socket
import sys
import time
import uuid
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

import httpx
from fastapi import FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from backend.desktop.icons import render_svg_text
from backend.router.anthropic_api import (
    handle_anthropic_count_tokens,
    handle_anthropic_messages,
)
from backend.router.auth import (
    INTERNAL_SESSION_TOKEN as _INTERNAL_SESSION_TOKEN,
)
from backend.router.auth import (
    SESSION_COOKIE_NAME,
    ensure_router_api_key,
    revoke_all_sessions,
    rotate_router_api_key,
)
from backend.router.auth import (
    SESSION_TOKENS as _SESSION_TOKENS,
)
from backend.router.auth import (
    SESSION_TTL_S as _SESSION_TTL_S,
)
from backend.router.auth import (
    WS_TICKET_TTL_S as _WS_TICKET_TTL_S,
)
from backend.router.auth import (
    WS_TICKETS as _WS_TICKETS,  # noqa: F401
)
from backend.router.auth import (
    consume_ws_ticket as _consume_ws_ticket,
)
from backend.router.auth import (
    is_origin_allowed as _is_origin_allowed_impl,
)
from backend.router.auth import (
    issue_session_token as _issue_session_token,
)
from backend.router.auth import (
    issue_ws_ticket as _issue_ws_ticket,
)
from backend.router.auth import (
    prune_expired_sessions as _prune_expired_sessions,  # noqa: F401
)
from backend.router.auth import (
    resolve_auth_method as _resolve_auth_method_impl,
)
from backend.router.auth import (
    resolve_auth_method_async as _resolve_auth_method_async_impl,
)
from backend.router.auth import (
    revoke_session_token as _revoke_session_token,
)
from backend.router.auth import (
    verify_api_key as _verify_api_key_impl,
)
from backend.router.auth import (
    verify_session_token as _verify_session_token,
)
from backend.router.chat_api import build_chat_router
from backend.router.chat_store import ChatStore
from backend.router.colibri_api import build_colibri_router
from backend.router.config import default_data_root, load_config
from backend.router.http_utils import raise_for_agent_error
from backend.router.kv_api import build_kv_router
from backend.router.mcp_api import build_mcp_router
from backend.router.media_api import build_media_router
from backend.router.memory_api import build_memory_router
from backend.router.memory_distiller import MemoryDistillScheduler
from backend.router.memory_store import MemoryStore
from backend.router.metrics import render_prometheus_metrics
from backend.router.models_api import build_models_router
from backend.router.provision_api import JoinTokenManager, build_provision_router
from backend.router.proxy import build_openai_models_list, forward_inference
from backend.router.review_api import build_review_router
from backend.router.schedule_api import build_schedule_router
from backend.router.schedule_runner import ScheduleRunner
from backend.router.schedule_store import ScheduleStore
from backend.router.security_audit import run_security_audit
from backend.router.settings_api import build_settings_router
from backend.router.skills_api import build_skills_router
from backend.router.strata_api import build_strata_router
from backend.router.telemetry import VERSION, ClusterState
from backend.router.vault_kb import build_vault_kb_router
from backend.router.workspace_api import build_workspace_router
from backend.shared.bench import (
    BenchReport,
    BenchRunRequest,
    StreamingASGITransport,
    append_bench_history,
    load_bench_history,
    run_benchmark_suite,
)
from backend.shared.cluster_join import convert_standalone_to_worker
from backend.shared.engines import (
    EngineActionResult,
    EngineBackend,
    EngineStatus,
    get_engine_status,
    install_or_update_engine,
)
from backend.shared.models import (
    AuthLoginRequest,
    AuthStatusResponse,
    ClusterRollbackRequest,
    ClusterUpdateJob,
    ClusterUpdateRequest,
    ControlState,
    ControlUpdate,
    DashboardSnapshot,
    EngineRuntimeConfig,
    ModelActionRequest,
    NodeRegisterRequest,
    NodeRegisterResponse,
    NodeStatus,
    NodeUpdateRequest,
    NodeUpdateRunResult,
    RotateAgentKeysResponse,
    RotateKeyResponse,
    RotateTlsRequest,
    RotateTlsResponse,
    SecurityAuditReport,
    StorageCleanResponse,
    StorageUsageResponse,
    UiThemeConfig,
    UiThemeUpdate,
    UpdateSummary,
    WorkspaceDirListing,
    WsTicketResponse,
)
from backend.shared.models.platform import JoinClusterRequest, JoinClusterResult
from backend.shared.secrets import (
    load_or_create_session_secret,
    resolve_secret_value,
)
from backend.shared.security import is_allowed_host_header, is_loopback_host, is_trusted_proxy
from backend.shared.tasks import default_supervisor, spawn_bg
from backend.shared.updater import (
    DoctorReport,
    UpdateStatus,
    _restart_active_services,
    check_update,
    perform_rollback,
    perform_update,
    run_doctor,
)

_ROOT = default_data_root()
DATA_DIR = Path(os.getenv("SPLITCH_DATA_DIR", str(_ROOT / "data")))
SKILLS_DIR = Path(os.getenv("SPLITCH_SKILLS_DIR", str(_ROOT / "skills")))
MCP_SCRIPTS_DIR = Path(os.getenv("SPLITCH_MCP_SCRIPTS_DIR", str(_ROOT / "mcp_servers")))


def _safe_resolve_env_secret(name: str) -> str:
    raw = os.getenv(name, "").strip()
    if not raw:
        return ""
    try:
        return resolve_secret_value(raw, check_permissions=True)
    except (OSError, PermissionError, ValueError):
        return ""


API_KEY = _safe_resolve_env_secret("SPLITCH_API_KEY")
API_KEY_HASH = _safe_resolve_env_secret("SPLITCH_API_KEY_HASH")
_KEY_SOURCE: Literal["env", "auto_generated", "none"] = (
    "env" if (API_KEY or API_KEY_HASH) else "none"
)
if _KEY_SOURCE == "none" and "pytest" not in sys.modules and not os.getenv("PYTEST_CURRENT_TEST"):
    _, API_KEY_HASH, _ = ensure_router_api_key(DATA_DIR)
    _KEY_SOURCE = "auto_generated"
SESSION_SECRET = load_or_create_session_secret(DATA_DIR)

config = load_config()
cluster = ClusterState(config, data_dir=DATA_DIR)
join_tokens = JoinTokenManager()

NODE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_\-]{0,31}$")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    chats_db = DATA_DIR / "chats.db"
    if chats_db.is_file():
        with contextlib.suppress(OSError, RuntimeError):
            await asyncio.to_thread(lambda: ChatStore(chats_db).recover_interrupted_swarms())
    with contextlib.suppress(OSError, RuntimeError):
        await asyncio.to_thread(_schedule_store.recover_interrupted_runs)
    await cluster.start()
    await _schedule_runner.start()
    yield
    await _schedule_runner.stop()
    await default_supervisor.shutdown()
    await cluster.stop()


app = FastAPI(title="Splitch Local AI Router", version=VERSION, lifespan=lifespan)

_EXTRA_ORIGINS = [
    o.strip().rstrip("/")
    for o in [
        *config.security.allowed_origins,
        *os.getenv("SPLITCH_ALLOWED_ORIGINS", "").split(","),
    ]
    if o.strip()
]
HSTS_ENABLED = (
    os.getenv("SPLITCH_HSTS", "1" if config.security.hsts_enabled else "0").strip().lower()
    not in ("0", "false", "no", "off")
)

_DEFAULT_PORT = int(config.router.port)
_DEFAULT_CORS_ORIGINS = [
    f"http://127.0.0.1:{_DEFAULT_PORT}",
    f"http://localhost:{_DEFAULT_PORT}",
    f"https://127.0.0.1:{_DEFAULT_PORT}",
    f"https://localhost:{_DEFAULT_PORT}",
]
if os.getenv("SPLITCH_DEV_CORS", "").strip().lower() in ("1", "true", "yes", "on"):
    _DEFAULT_CORS_ORIGINS.extend(["http://127.0.0.1:5173", "http://localhost:5173"])

app.add_middleware(
    CORSMiddleware,
    allow_origins=list(dict.fromkeys([*_DEFAULT_CORS_ORIGINS, *_EXTRA_ORIGINS])),
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-API-Key", "X-Requested-With"],
)


_AUTH_EXEMPT_PATHS = {"/api/auth/status", "/api/auth/login", "/api/auth/logout"}
_LOGIN_FAILURES: dict[str, deque[float]] = {}
_MAX_LOGIN_TRACKED_IPS = 4096


def bind_router_state(target_app: FastAPI) -> FastAPI:
    """Attach canonical runtime dependencies to `app.state` for DI consumers."""
    target_app.state.config = config
    target_app.state.cluster = cluster
    target_app.state.join_tokens = join_tokens
    target_app.state.session_tokens = _SESSION_TOKENS
    target_app.state.login_failures = _LOGIN_FAILURES
    return target_app


def create_router_app() -> FastAPI:
    """Return the configured Splitch Router FastAPI application with `app.state` bound."""
    return bind_router_state(app)


bind_router_state(app)
_CSP_HEADER = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; "
    "media-src 'self' data: blob:; "
    "font-src 'self' data:; "
    "connect-src 'self' ws: wss:; "
    "frame-src 'self' data: blob:; "
    "frame-ancestors 'none'; "
    "base-uri 'self'; "
    "form-action 'self'"
)


def _peer_host(request: Request) -> str:
    return request.client.host if request.client else ""


def _is_https_request(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    if is_trusted_proxy(_peer_host(request), config.security.trusted_proxies):
        fwd = request.headers.get("x-forwarded-proto", "")
        return fwd.split(",")[0].strip().lower() == "https"
    return False


def _client_ip(request: Request) -> str:
    peer = _peer_host(request)
    if is_trusted_proxy(peer, config.security.trusted_proxies):
        xff = request.headers.get("x-forwarded-for", "").strip()
        if xff:
            hops = [h.strip() for h in xff.split(",") if h.strip()]
            for hop in reversed(hops):
                if not is_trusted_proxy(hop, config.security.trusted_proxies):
                    return hop
            if hops:
                return hops[0]
    return peer or "unknown"


def _is_valid_ws_request(websocket: WebSocket) -> bool:
    host = websocket.headers.get("host", "")
    extra_hosts: list[str] = []
    if config.router.public_url:
        pu_host = urlparse(config.router.public_url).hostname
        if pu_host:
            extra_hosts.append(pu_host)
    for orig in _EXTRA_ORIGINS:
        oh = urlparse(orig).hostname
        if oh:
            extra_hosts.append(oh)
    if not is_allowed_host_header(host, extra_hosts=extra_hosts):
        return False
    origin = websocket.headers.get("origin", "").strip()
    if not origin:
        return True
    parsed_origin = urlparse(origin)
    if parsed_origin.scheme not in ("http", "https") or not parsed_origin.netloc:
        return False
    req_host = host.strip().lower()
    if parsed_origin.netloc.lower() == req_host:
        return True
    origin_base = f"{parsed_origin.scheme.lower()}://{parsed_origin.netloc.lower()}"
    allowed_set = {
        o.strip().rstrip("/").lower()
        for o in [*config.security.allowed_origins, *_EXTRA_ORIGINS]
        if o.strip()
    }
    return origin_base in allowed_set


def _is_forbidden_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_link_local or ip.is_multicast or ip.is_unspecified


def _validate_http_url(raw: str, field_name: str, *, allow_empty: bool = False) -> str:
    cleaned = raw.strip()
    if not cleaned:
        if allow_empty:
            return ""
        raise HTTPException(status_code=400, detail=f"{field_name} is required")
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise HTTPException(
            status_code=400, detail=f"{field_name} must be a valid http:// or https:// URL"
        )
    if parsed.username or parsed.password:
        raise HTTPException(
            status_code=400, detail=f"{field_name} must not contain embedded credentials"
        )
    host = parsed.hostname.lower()
    if (
        field_name == "agent_url"
        and host not in ("localhost", "127.0.0.1", "::1")
        and parsed.scheme != "https"
        and os.getenv("SPLITCH_ALLOW_INSECURE_HTTP", "").strip() != "1"
    ):
        raise HTTPException(
            status_code=400,
            detail=f"{field_name} must use https:// for non-loopback hosts",
        )
    if host in ("metadata.google.internal", "instance-data", "169.254.169.254"):
        raise HTTPException(
            status_code=400,
            detail=f"{field_name} points to a forbidden cloud metadata or link-local address",
        )
    try:
        ip = ipaddress.ip_address(host)
        if _is_forbidden_ip(ip):
            raise HTTPException(
                status_code=400,
                detail=f"{field_name} points to a forbidden link-local, multicast, or unspecified IP",
            )
    except ValueError:
        pass
    return cleaned


async def _validate_node_url(raw: str, field_name: str, *, allow_empty: bool = False) -> str:
    cleaned = _validate_http_url(raw, field_name, allow_empty=allow_empty)
    if not cleaned:
        return ""
    host = (urlparse(cleaned).hostname or "").lower()
    try:
        ipaddress.ip_address(host)
        return cleaned
    except ValueError:
        pass
    try:
        infos = await asyncio.to_thread(socket.getaddrinfo, host, None, type=socket.SOCK_STREAM)
    except OSError:
        return cleaned
    for info in infos:
        addr = info[4][0]
        try:
            resolved_ip = ipaddress.ip_address(addr.split("%", 1)[0])
        except ValueError:
            continue
        if _is_forbidden_ip(resolved_ip):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"{field_name} hostname '{host}' resolves to a forbidden link-local, "
                    "multicast, or unspecified IP"
                ),
            )
    return cleaned


def _auth_enabled() -> bool:
    return bool(API_KEY or API_KEY_HASH)


def _verify_api_key(candidate: str) -> bool:
    return _verify_api_key_impl(candidate, api_key=API_KEY, api_key_hash=API_KEY_HASH)


def _internal_loopback_auth_headers() -> dict[str, str]:
    if not _auth_enabled():
        return {}
    if API_KEY:
        return {"Authorization": f"Bearer {API_KEY}"}
    return {"Cookie": f"{SESSION_COOKIE_NAME}={_INTERNAL_SESSION_TOKEN}"}


def _auth_method(request: Request) -> Literal["open", "header", "cookie", "none"]:
    return _resolve_auth_method_impl(request, api_key=API_KEY, api_key_hash=API_KEY_HASH)


async def _auth_method_async(request: Request) -> Literal["open", "header", "cookie", "none"]:
    return await _resolve_auth_method_async_impl(
        request, api_key=API_KEY, api_key_hash=API_KEY_HASH
    )


def _request_header_api_key(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return request.headers.get("x-api-key", "").strip()


def _prune_auth_bucket(ip: str, now: float, window: float) -> deque[float]:
    if ip not in _LOGIN_FAILURES and len(_LOGIN_FAILURES) >= _MAX_LOGIN_TRACKED_IPS:
        stale_ips = [
            k for k, dq in _LOGIN_FAILURES.items() if not dq or (now - dq[-1]) > window
        ]
        for k in stale_ips:
            _LOGIN_FAILURES.pop(k, None)
        while len(_LOGIN_FAILURES) >= _MAX_LOGIN_TRACKED_IPS:
            oldest_ip = min(
                _LOGIN_FAILURES.items(), key=lambda kv: kv[1][-1] if kv[1] else 0.0
            )[0]
            _LOGIN_FAILURES.pop(oldest_ip, None)
    bucket = _LOGIN_FAILURES.setdefault(ip, deque())
    while bucket and (now - bucket[0]) > window:
        bucket.popleft()
    return bucket


def _auth_retry_after(ip: str) -> int | None:
    now = time.monotonic()
    window = max(5.0, config.security.login_window_s)
    max_attempts = max(1, config.security.login_max_attempts)
    bucket = _prune_auth_bucket(ip, now, window)
    if len(bucket) >= max_attempts:
        return max(1, int(window - (now - bucket[0])))
    return None


def _record_auth_failure(ip: str) -> None:
    now = time.monotonic()
    window = max(5.0, config.security.login_window_s)
    bucket = _prune_auth_bucket(ip, now, window)
    bucket.append(now)


def _clear_auth_failures(ip: str) -> None:
    _LOGIN_FAILURES.pop(ip, None)


def _router_owned_hosts(request: Request | None = None) -> set[str]:
    """Return lowercase hostnames/IPs belonging to this router (self-registration guard)."""
    owned = {"127.0.0.1", "localhost", "::1", "0.0.0.0"}
    pub = (config.router.public_url or "").strip()
    if pub:
        ph = (urlparse(pub).hostname or "").strip().lower()
        if ph:
            owned.add(ph)
    if request is not None:
        req_host = (request.url.hostname or "").strip().lower()
        if req_host:
            owned.add(req_host)
        hdr_host = (request.headers.get("host") or "").strip().lower()
        if hdr_host:
            parsed_hdr = urlparse(f"http://{hdr_host}").hostname
            if parsed_hdr:
                owned.add(parsed_hdr.lower())
    with contextlib.suppress(OSError), socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect(("192.0.2.1", 80))
        lan_ip = str(s.getsockname()[0]).strip().lower()
        if lan_ip:
            owned.add(lan_ip)
    return owned


async def _resolve_host_ips(host: str) -> set[str]:
    cleaned = (host or "").strip().lower()
    if not cleaned:
        return set()

    def _norm_ip(raw_ip: str) -> set[str]:
        res = {raw_ip}
        with contextlib.suppress(ValueError):
            parsed = ipaddress.ip_address(raw_ip)
            res.add(str(parsed))
            if isinstance(parsed, ipaddress.IPv6Address) and parsed.ipv4_mapped is not None:
                res.add(str(parsed.ipv4_mapped))
        return res

    try:
        ipaddress.ip_address(cleaned)
        return _norm_ip(cleaned)
    except ValueError:
        pass
    out = {cleaned}
    with contextlib.suppress(OSError):
        infos = await asyncio.to_thread(socket.getaddrinfo, cleaned, None, type=socket.SOCK_STREAM)
        for info in infos:
            addr = info[4][0].split("%", 1)[0].strip().lower()
            if addr:
                out.update(_norm_ip(addr))
    return out


def _is_request_authenticated(request: Request) -> bool:
    return _auth_method(request) != "none"


def _is_origin_allowed(request: Request, origin: str) -> bool:
    allowed = [*_DEFAULT_CORS_ORIGINS, *config.security.allowed_origins, *_EXTRA_ORIGINS]
    if config.router.public_url:
        allowed.append(config.router.public_url)
    return _is_origin_allowed_impl(request, origin, allowed_origins=allowed)


_MUTATING_METHODS = ("POST", "PUT", "PATCH", "DELETE")
_BROWSER_SIMPLE_CONTENT_TYPES = (
    "text/plain",
    "application/x-www-form-urlencoded",
    "multipart/form-data",
)


def _needs_csrf_guard(request: Request, auth_kind: str) -> bool:
    """Ambient-authority requests (open loopback router or session cookie) must be CSRF-checked.

    Header-authenticated requests carry an explicit credential a browser cannot attach
    cross-origin without a CORS preflight, so they are exempt.
    """
    if auth_kind not in ("open", "cookie") or request.method not in _MUTATING_METHODS:
        return False
    path = request.url.path
    return path.startswith(("/v1/", "/api/")) or path == "/infill"


def _csrf_block_reason(request: Request) -> str:
    origin = request.headers.get("origin", "").strip()
    sec_fetch_site = request.headers.get("sec-fetch-site", "").strip().lower()
    if origin and not _is_origin_allowed(request, origin):
        return "Cross-origin mutation blocked"
    if not origin and sec_fetch_site == "cross-site":
        return "Cross-site mutation blocked"
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type in _BROWSER_SIMPLE_CONTENT_TYPES:
        return "Unsupported content type for mutation (use application/json)"
    return ""


@app.middleware("http")
async def _security_and_auth_middleware(request: Request, call_next):
    extra_hosts: list[str] = []
    if config.router.public_url:
        pu_host = urlparse(config.router.public_url).hostname
        if pu_host:
            extra_hosts.append(pu_host)
    for orig in _EXTRA_ORIGINS:
        oh = urlparse(orig).hostname
        if oh:
            extra_hosts.append(oh)
    if not is_allowed_host_header(request.headers.get("host"), extra_hosts=extra_hosts):
        return JSONResponse(status_code=421, content={"detail": "Invalid Host header"})

    path = request.url.path
    requires_auth = (
        _auth_enabled()
        and path not in _AUTH_EXEMPT_PATHS
        and (
            path.startswith(("/v1/", "/api/", "/docs", "/redoc"))
            or path in ("/infill", "/metrics", "/openapi.json")
        )
    )
    header_tok = _request_header_api_key(request)
    client_ip = _client_ip(request)
    if requires_auth and header_tok:
        retry_after = _auth_retry_after(client_ip)
        if retry_after is not None:
            resp_429 = JSONResponse(
                status_code=429,
                content={"detail": "Too many failed authentication attempts. Try again later."},
                headers={"Retry-After": str(retry_after)},
            )
            resp_429.headers.setdefault("X-Content-Type-Options", "nosniff")
            resp_429.headers.setdefault("X-Frame-Options", "DENY")
            resp_429.headers.setdefault("Referrer-Policy", "no-referrer")
            return resp_429

    auth_kind = await _auth_method_async(request)
    if requires_auth and header_tok:
        if auth_kind == "header":
            _clear_auth_failures(client_ip)
        elif auth_kind == "none":
            _record_auth_failure(client_ip)

    has_join_token = (
        path == "/api/nodes"
        and request.method == "POST"
        and join_tokens.is_valid_unconsumed(request.headers.get("x-splitch-join-token", ""))
    )
    if requires_auth and auth_kind == "none" and not has_join_token:
        raw_jtok = request.headers.get("x-splitch-join-token", "").strip()
        detail = (
            "Invalid or expired join token (mint a fresh single-use token on the router)"
            if path == "/api/nodes" and request.method == "POST" and raw_jtok
            else "Invalid or missing API key"
        )
        response: Response = JSONResponse(
            status_code=401, content={"detail": detail}
        )
    elif _needs_csrf_guard(request, auth_kind):
        blocked = _csrf_block_reason(request)
        if blocked:
            response = JSONResponse(status_code=403, content={"detail": blocked})
        else:
            response = await call_next(request)
    else:
        response = await call_next(request)

    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault(
        "Permissions-Policy", "camera=(), microphone=(), geolocation=()"
    )
    if not path.startswith(("/docs", "/redoc")):
        response.headers.setdefault("Content-Security-Policy", _CSP_HEADER)
    if (HSTS_ENABLED and config.security.hsts_enabled) and _is_https_request(request):
        response.headers.setdefault(
            "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
        )
    return response


_media_router, _media_service = build_media_router(cluster, DATA_DIR)
_memory_store = MemoryStore(DATA_DIR / "chats.db")
app.include_router(_media_router)
_chat_router = build_chat_router(
    cluster,
    DATA_DIR,
    SKILLS_DIR,
    media_service=_media_service,
    memory_store=_memory_store,
)
app.include_router(_chat_router)
_schedule_store = ScheduleStore(DATA_DIR / "chats.db")
_schedule_runner = ScheduleRunner(
    cluster=cluster,
    chat_store=ChatStore(DATA_DIR / "chats.db"),
    schedule_store=_schedule_store,
    mem_store=_memory_store,
    swarm_mgr=_chat_router.swarm_mgr,  # type: ignore[attr-defined]
    distill_scheduler=MemoryDistillScheduler(),
    media_service=_media_service,
    data_dir=DATA_DIR,
    skills_dir=SKILLS_DIR,
    scopes_file=DATA_DIR / "workspace_scopes.json",
)
from backend.router.system_ops_api import build_system_ops_router

app.include_router(build_schedule_router(_schedule_store, _schedule_runner, cluster))
app.include_router(build_system_ops_router(lambda req: _assert_ui_update_allowed(req), cluster=cluster))
app.include_router(build_memory_router(DATA_DIR, store=_memory_store, cluster=cluster))
app.include_router(build_models_router(cluster, DATA_DIR))
app.include_router(build_strata_router(cluster))
app.include_router(build_colibri_router(cluster))
app.include_router(build_kv_router(cluster))
app.include_router(build_review_router(cluster))
app.include_router(build_vault_kb_router())
app.include_router(build_skills_router(cluster, SKILLS_DIR))
app.include_router(build_mcp_router(cluster, DATA_DIR, MCP_SCRIPTS_DIR))
app.include_router(
    build_settings_router(
        cluster,
        DATA_DIR,
        api_key_getter=lambda: API_KEY,
        auth_enabled_getter=_auth_enabled,
        internal_auth_headers_getter=_internal_loopback_auth_headers,
    )
)
app.include_router(
    build_provision_router(
        cluster,
        join_tokens,
        api_key_getter=lambda: ("1" if _auth_enabled() else ""),
    )
)
app.include_router(
    build_workspace_router(
        cluster,
        internal_auth_headers_getter=_internal_loopback_auth_headers,
        app_ref=app,
    )
)


# ── OpenAI-compatible + FIM Inference API ────────────────────────────────────


@app.get("/v1/models")
async def list_models() -> dict:
    return build_openai_models_list(cluster)


@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    return await forward_inference(request, cluster, "/v1/chat/completions")


@app.post("/v1/responses")
async def responses_api(request: Request):
    return await forward_inference(request, cluster, "/v1/responses")


@app.post("/v1/messages")
async def anthropic_messages(request: Request):
    return await handle_anthropic_messages(request, cluster)


@app.post("/v1/messages/count_tokens")
async def anthropic_count_tokens(request: Request):
    return await handle_anthropic_count_tokens(request, cluster)


@app.post("/v1/completions")
async def completions(request: Request):
    return await forward_inference(request, cluster, "/v1/completions")


@app.post("/v1/embeddings")
async def embeddings(request: Request):
    return await forward_inference(request, cluster, "/v1/embeddings")


@app.post("/infill")
async def infill(request: Request):
    return await forward_inference(request, cluster, "/infill")


# ── Splitch Control Plane & Dynamic Cluster Registry ─────────────────────────


@app.get("/health")
async def health() -> dict:
    online = [n.node_id for n in cluster.nodes.values() if n.online]
    return {
        "status": "ok",
        "version": VERSION,
        "online_nodes": online,
        "gaming_mode": cluster.control.gaming_mode,
        "force_node": cluster.control.force_node,
    }


def _parse_window_seconds(window: str) -> int:
    raw = (window or "24h").strip().lower()
    if raw.endswith("d") and raw[:-1].isdigit():
        return max(60, min(30 * 86400, int(raw[:-1]) * 86400))
    if raw.endswith("h") and raw[:-1].isdigit():
        return max(60, min(30 * 86400, int(raw[:-1]) * 3600))
    if raw.endswith("m") and raw[:-1].isdigit():
        return max(60, min(30 * 86400, int(raw[:-1]) * 60))
    if raw.isdigit():
        return max(60, min(30 * 86400, int(raw)))
    return 86400


@app.get("/api/traces/summary")
async def get_traces_summary(window: str = "24h") -> dict:
    summary = await cluster.trace_store.summarize(_parse_window_seconds(window))
    return summary.model_dump(mode="json")


@app.get("/metrics")
async def get_prometheus_metrics() -> PlainTextResponse:
    return PlainTextResponse(
        content=render_prometheus_metrics(cluster),
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )


def _current_key_source() -> Literal["env", "auto_generated", "none"]:
    if API_KEY or API_KEY_HASH:
        return "auto_generated" if _KEY_SOURCE == "auto_generated" else "env"
    return "none"


@app.get("/api/auth/status", response_model=AuthStatusResponse)
async def get_auth_status(request: Request) -> AuthStatusResponse:
    ks = _current_key_source()
    return AuthStatusResponse(
        auth_required=_auth_enabled(),
        authenticated=_is_request_authenticated(request),
        key_source=ks,
        can_rotate=(ks == "auto_generated"),
        agent_public_key=cluster.router_public_key_compact,
    )


@app.post("/api/auth/login", response_model=AuthStatusResponse)
async def login_session(
    req: AuthLoginRequest, request: Request, response: Response
) -> AuthStatusResponse:
    if not _auth_enabled():
        return AuthStatusResponse(auth_required=False, authenticated=True)
    ip = _client_ip(request)
    retry_after = _auth_retry_after(ip)
    if retry_after is not None:
        raise HTTPException(
            status_code=429,
            detail="Too many failed login attempts. Try again later.",
            headers={"Retry-After": str(retry_after)},
        )

    candidate = req.api_key.strip()
    if not await asyncio.to_thread(_verify_api_key, candidate):
        _record_auth_failure(ip)
        raise HTTPException(status_code=401, detail="Invalid SPLITCH_API_KEY")

    _clear_auth_failures(ip)
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=_issue_session_token(),
        httponly=True,
        secure=_is_https_request(request),
        samesite="strict",
        max_age=int(_SESSION_TTL_S),
        path="/",
    )
    ks = _current_key_source()
    return AuthStatusResponse(
        auth_required=True,
        authenticated=True,
        key_source=ks,
        can_rotate=(ks == "auto_generated"),
        agent_public_key=cluster.router_public_key_compact,
    )


@app.post("/api/auth/logout", response_model=AuthStatusResponse)
async def logout_session(request: Request, response: Response) -> AuthStatusResponse:
    _revoke_session_token(request.cookies.get(SESSION_COOKIE_NAME, ""))
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    ks = _current_key_source()
    return AuthStatusResponse(
        auth_required=_auth_enabled(),
        authenticated=not _auth_enabled(),
        key_source=ks,
        can_rotate=(ks == "auto_generated"),
        agent_public_key=cluster.router_public_key_compact,
    )


@app.post("/api/auth/rotate-key", response_model=RotateKeyResponse)
async def rotate_api_key_endpoint(request: Request, response: Response) -> RotateKeyResponse:
    global API_KEY, API_KEY_HASH, _KEY_SOURCE
    if _current_key_source() == "env" and (
        os.getenv("SPLITCH_API_KEY", "").strip() or os.getenv("SPLITCH_API_KEY_HASH", "").strip()
    ):
        raise HTTPException(
            status_code=409,
            detail="API key is pinned via SPLITCH_API_KEY / SPLITCH_API_KEY_HASH environment variable.",
        )
    new_raw, new_hash = rotate_router_api_key(DATA_DIR)
    API_KEY = ""
    API_KEY_HASH = new_hash
    _KEY_SOURCE = "auto_generated"
    revoked = revoke_all_sessions()
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=_issue_session_token(),
        httponly=True,
        secure=_is_https_request(request),
        samesite="strict",
        max_age=int(_SESSION_TTL_S),
        path="/",
    )
    return RotateKeyResponse(
        api_key=new_raw,
        rotated_at=time.time(),
        revoked_sessions=revoked,
    )


@app.post("/api/auth/rotate-agent-keys", response_model=RotateAgentKeysResponse)
async def rotate_agent_keys_endpoint() -> RotateAgentKeysResponse:
    from backend.shared.secrets import generate_ed25519_keypair, load_ed25519_private_key

    priv_path, pub_compact = generate_ed25519_keypair(
        DATA_DIR / "router_ed25519.pem",
        DATA_DIR / "router_ed25519.pub",
        force=True,
    )
    cluster.router_private_key = load_ed25519_private_key(str(priv_path))
    cluster.router_public_key_compact = pub_compact
    return RotateAgentKeysResponse(public_key=pub_compact, rotated_at=time.time())


@app.post("/api/auth/rotate-tls", response_model=RotateTlsResponse)
async def rotate_tls_cert_endpoint(req: RotateTlsRequest | None = None) -> RotateTlsResponse:
    from backend.shared.tls import ensure_tls_cert, inspect_certificate

    rotate_ca = bool(req.rotate_ca) if req is not None else False
    try:
        cert, key, _ = await asyncio.to_thread(
            ensure_tls_cert, force=True, rotate_ca=rotate_ca
        )
        info = await asyncio.to_thread(inspect_certificate, cert)
    except (OSError, RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=500, detail=f"TLS certificate generation failed: {exc}") from exc
    if rotate_ca:
        await cluster.reload_http_clients()
    return RotateTlsResponse(
        certfile=str(cert),
        keyfile=str(key),
        san=str(info.get("san") or ""),
        not_after=str(info.get("not_after") or ""),
    )


@app.post("/api/auth/ws-ticket", response_model=WsTicketResponse)
async def issue_ws_ticket_endpoint() -> WsTicketResponse:
    """Mint a short-lived single-use WebSocket ticket so API keys stay out of URLs."""
    return WsTicketResponse(ticket=_issue_ws_ticket(), expires_in_s=int(_WS_TICKET_TTL_S))


@app.get("/api/status", response_model=DashboardSnapshot)
async def get_status() -> DashboardSnapshot:
    return cluster.build_snapshot()


@app.get("/api/system/doctor", response_model=DoctorReport)
async def get_system_doctor(check_updates: bool = False) -> DoctorReport:
    return await asyncio.to_thread(run_doctor, check_engine_updates=check_updates)


_last_security_audit: SecurityAuditReport | None = None


@app.get("/api/security/audit", response_model=SecurityAuditReport)
async def get_security_audit(refresh: bool = False) -> SecurityAuditReport:
    global _last_security_audit
    if _last_security_audit is not None and not refresh:
        return _last_security_audit
    _last_security_audit = await run_security_audit(
        data_dir=DATA_DIR,
        skills_dir=SKILLS_DIR,
        include_cve=False,
    )
    return _last_security_audit


class _SecurityAuditRequest(BaseModel):
    include_cve: bool = True


@app.post("/api/security/audit", response_model=SecurityAuditReport)
async def post_security_audit(req: _SecurityAuditRequest | None = None) -> SecurityAuditReport:
    global _last_security_audit
    include_cve = req.include_cve if req is not None else True
    _last_security_audit = await run_security_audit(
        data_dir=DATA_DIR,
        skills_dir=SKILLS_DIR,
        include_cve=include_cve,
    )
    return _last_security_audit


@app.get("/api/system/engine", response_model=EngineStatus)
async def get_system_engine(
    check_remote: bool = False,
    channel: Literal["tested", "latest"] | None = None,
) -> EngineStatus:
    return await asyncio.to_thread(
        get_engine_status, check_remote=check_remote, channel=channel
    )


class EngineInstallRequest(BaseModel):
    engine: Literal["llama.cpp", "sd.cpp"] = "llama.cpp"
    backend: EngineBackend = "auto"
    force: bool = True


@app.post("/api/system/engine/install", response_model=EngineActionResult)
async def post_system_engine_install(
    req: EngineInstallRequest,
    request: Request,
) -> EngineActionResult:
    _assert_ui_update_allowed(request)
    res = await asyncio.to_thread(
        install_or_update_engine,
        req.engine,
        backend=req.backend,
        force=req.force,
    )
    if res.ok and res.action in ("install", "update"):
        with contextlib.suppress(OSError, RuntimeError, ValueError):
            await cluster.refresh_update_summary(fetch_remote=False)
    return res


@app.get("/api/system/update-status", response_model=UpdateStatus)
async def get_system_update_status(
    fetch: bool = False,
    branch: Literal["main", "dev"] | None = None,
) -> UpdateStatus:
    res = await asyncio.to_thread(check_update, fetch_remote=fetch, branch=branch)
    if fetch and not res.error:
        prev_eng_avail = bool(
            cluster.update_summary and cluster.update_summary.engine_update_available
        )
        prev_rt_avail = bool(
            cluster.update_summary and cluster.update_summary.runtime_update_available
        )
        prev_llama_tag = (
            cluster.update_summary.latest_llama_tag if cluster.update_summary else ""
        )
        cluster.update_summary = UpdateSummary(
            update_available=res.update_available,
            behind_count=res.behind_count,
            local_sha=res.local_sha,
            remote_sha=res.remote_sha,
            remote_version=res.remote_version,
            checked_at=time.time(),
            engine_update_available=prev_eng_avail,
            runtime_update_available=prev_rt_avail,
            latest_llama_tag=prev_llama_tag,
        )
        await cluster.broadcast_snapshot()
    return res


_cluster_update_job: ClusterUpdateJob | None = None
_cluster_update_task: asyncio.Task | None = None


def _assert_ui_update_allowed(request: Request) -> None:
    if _auth_enabled():
        return
    if os.getenv("SPLITCH_ALLOW_UI_UPDATE", "").strip().lower() in ("1", "true", "yes"):
        return
    if is_loopback_host(_client_ip(request)):
        return
    raise HTTPException(
        status_code=403,
        detail=(
            "UI-triggered cluster updates are disabled on unauthenticated LAN routers. "
            "Enable SPLITCH_API_KEY, access from localhost, or set SPLITCH_ALLOW_UI_UPDATE=1."
        ),
    )


def _is_colocated_agent(node: NodeStatus) -> bool:
    host = (urlparse(node.agent_url).hostname or "").strip().lower()
    return is_loopback_host(host)


def _schedule_router_restart(delay_s: float = 1.5) -> None:
    if os.getenv("PYTEST_CURRENT_TEST"):
        return

    async def _do_restart() -> None:
        await asyncio.sleep(delay_s)
        with contextlib.suppress(OSError, RuntimeError):
            await asyncio.to_thread(_restart_active_services)

    spawn_bg(_do_restart(), name="router_restart")


async def _call_worker_agent_system(
    client: httpx.AsyncClient,
    node: NodeStatus,
    endpoint: Literal["/system/update", "/system/rollback"],
    payload: dict,
) -> dict:
    resp = await client.post(
        f"{node.agent_url}{endpoint}",
        json=payload,
        auth=cluster.agent_auth(),
        timeout=httpx.Timeout(300.0, connect=5.0),
    )
    resp.raise_for_status()
    return resp.json()


def reconcile_cluster_update_job(
    job: ClusterUpdateJob,
    nodes: dict[str, NodeStatus],
    *,
    router_version: str = VERSION,
) -> ClusterUpdateJob:
    """Transition `"restarting"` worker entries to `"done"` once live telemetry confirms recovery."""
    for entry in job.nodes:
        if entry.node_id == "router" or entry.status != "restarting" or not entry.ok:
            continue
        node = nodes.get(entry.node_id)
        if node is None or not node.online or node.telemetry is None:
            continue
        fresh_heartbeat = node.telemetry.timestamp > job.started_at
        synced_done = job.status == "done" and bool(router_version) and node.telemetry.version == router_version
        if fresh_heartbeat or synced_done:
            entry.status = "done"
    return job


async def _run_cluster_update_job(job: ClusterUpdateJob, req: ClusterUpdateRequest) -> None:
    online_nodes = [n for n in cluster.nodes.values() if n.online]
    remote_workers = [n for n in online_nodes if not _is_colocated_agent(n)]
    colocated_names = [n.display_name for n in online_nodes if _is_colocated_agent(n)]
    router_label = (
        f"Router (+ {', '.join(colocated_names)})" if colocated_names else "Router"
    )

    worker_entries: dict[str, NodeUpdateRunResult] = {
        n.node_id: NodeUpdateRunResult(node_id=n.node_id, display_name=n.display_name)
        for n in remote_workers
    }
    router_entry = NodeUpdateRunResult(node_id="router", display_name=router_label)
    job.nodes = [*worker_entries.values(), router_entry]

    ca_bundle = os.getenv("SPLITCH_CA_BUNDLE", "").strip() or config.tls.ca_bundle.strip()
    verify: bool | str = ca_bundle or True

    async with httpx.AsyncClient(verify=verify) as client:

        async def _update_worker(node: NodeStatus) -> None:
            entry = worker_entries[node.node_id]
            entry.status = "updating"
            try:
                data = await _call_worker_agent_system(
                    client,
                    node,
                    "/system/update",
                    {
                        "with_engine": req.with_engine,
                        "engine_channel": req.engine_channel,
                        "branch": req.branch,
                    },
                )
                entry.ok = bool(data.get("ok"))
                entry.updated = bool(data.get("updated"))
                entry.rolled_back = bool(data.get("rolled_back"))
                entry.previous_sha = str(data.get("previous_sha") or "")
                entry.current_sha = str(data.get("current_sha") or "")
                entry.steps = [str(s) for s in (data.get("steps") or [])]
                entry.error = data.get("error")
                if entry.ok:
                    entry.status = "restarting" if entry.updated else "done"
                else:
                    entry.status = "rolled_back" if entry.rolled_back else "failed"
            except (httpx.HTTPError, OSError, ValueError) as exc:
                entry.ok = False
                entry.status = "failed"
                entry.error = str(exc)

        async def _rollback_succeeded_workers() -> None:
            to_revert = [
                n
                for n in remote_workers
                if worker_entries[n.node_id].ok and worker_entries[n.node_id].updated
            ]
            if not to_revert:
                return

            async def _revert_one(node: NodeStatus) -> None:
                entry = worker_entries[node.node_id]
                try:
                    data = await _call_worker_agent_system(
                        client,
                        node,
                        "/system/rollback",
                        {"to_sha": entry.previous_sha or None},
                    )
                    if data.get("ok"):
                        entry.rolled_back = True
                        entry.status = "rolled_back"
                        entry.current_sha = str(data.get("current_sha") or entry.previous_sha)
                        entry.steps.extend([str(s) for s in (data.get("steps") or [])])
                        job.rolled_back = True
                except (httpx.HTTPError, OSError, ValueError) as exc:
                    entry.steps.append(f"Sibling rollback failed: {exc}")

            await asyncio.gather(*(_revert_one(n) for n in to_revert))

        if remote_workers:
            await asyncio.gather(*(_update_worker(n) for n in remote_workers))

        failed_workers = [e for e in worker_entries.values() if not e.ok]
        if failed_workers:
            router_entry.status = "failed"
            router_entry.error = "Aborted before router update because a worker node failed"
            if req.rollback_on_failure:
                await _rollback_succeeded_workers()
            job.status = "aborted"
            job.error = "; ".join(
                f"{e.display_name}: {e.error or 'update failed'}" for e in failed_workers
            )
            job.finished_at = time.time()
            return

        router_entry.status = "updating"
        try:
            res = await asyncio.to_thread(
                perform_update,
                branch=req.branch,
                restart_services=False,
                with_engine=req.with_engine,
                engine_channel=req.engine_channel,
            )
            router_entry.ok = res.ok
            router_entry.updated = res.updated or res.ui_rebuilt
            router_entry.rolled_back = res.rolled_back
            router_entry.previous_sha = res.previous_sha
            router_entry.current_sha = res.current_sha
            router_entry.steps = list(res.steps)
            router_entry.error = res.error
        except (OSError, RuntimeError, ValueError) as exc:
            router_entry.ok = False
            router_entry.error = str(exc)

        if not router_entry.ok:
            router_entry.status = "rolled_back" if router_entry.rolled_back else "failed"
            if req.rollback_on_failure:
                await _rollback_succeeded_workers()
            job.status = "failed"
            job.error = router_entry.error or "Router update failed"
            job.finished_at = time.time()
            return

        if router_entry.updated:
            router_entry.status = "restarting"
            job.status = "restarting"
            job.router_restarting = True
            job.finished_at = time.time()
            _schedule_router_restart(1.5)
        else:
            router_entry.status = "done"
            job.status = "done"
            job.finished_at = time.time()
            reconcile_cluster_update_job(job, cluster.nodes)


async def _run_cluster_rollback_job(
    job: ClusterUpdateJob, req: ClusterRollbackRequest
) -> None:
    online_nodes = [n for n in cluster.nodes.values() if n.online]
    remote_workers = [n for n in online_nodes if not _is_colocated_agent(n)]
    colocated_names = [n.display_name for n in online_nodes if _is_colocated_agent(n)]
    router_label = (
        f"Router (+ {', '.join(colocated_names)})" if colocated_names else "Router"
    )

    worker_entries: dict[str, NodeUpdateRunResult] = {
        n.node_id: NodeUpdateRunResult(node_id=n.node_id, display_name=n.display_name)
        for n in remote_workers
    }
    router_entry = NodeUpdateRunResult(node_id="router", display_name=router_label)
    job.nodes = [*worker_entries.values(), router_entry]

    ca_bundle = os.getenv("SPLITCH_CA_BUNDLE", "").strip() or config.tls.ca_bundle.strip()
    verify: bool | str = ca_bundle or True

    async with httpx.AsyncClient(verify=verify) as client:

        async def _rb_worker(node: NodeStatus) -> None:
            entry = worker_entries[node.node_id]
            entry.status = "updating"
            try:
                data = await _call_worker_agent_system(
                    client,
                    node,
                    "/system/rollback",
                    {"to_sha": req.to_sha, "force": req.force},
                )
                entry.ok = bool(data.get("ok"))
                entry.updated = bool(data.get("updated"))
                entry.rolled_back = bool(data.get("rolled_back"))
                entry.previous_sha = str(data.get("previous_sha") or "")
                entry.current_sha = str(data.get("current_sha") or "")
                entry.steps = [str(s) for s in (data.get("steps") or [])]
                entry.error = data.get("error")
                entry.status = "rolled_back" if entry.ok else "failed"
            except (httpx.HTTPError, OSError, ValueError) as exc:
                entry.ok = False
                entry.status = "failed"
                entry.error = str(exc)

        if remote_workers:
            await asyncio.gather(*(_rb_worker(n) for n in remote_workers))

    router_entry.status = "updating"
    try:
        res = await asyncio.to_thread(
            perform_rollback,
            to_sha=req.to_sha,
            restart_services=False,
            force=req.force,
        )
        router_entry.ok = res.ok
        router_entry.updated = res.updated
        router_entry.rolled_back = res.rolled_back
        router_entry.previous_sha = res.previous_sha
        router_entry.current_sha = res.current_sha
        router_entry.steps = list(res.steps)
        router_entry.error = res.error
        router_entry.status = "restarting" if (res.ok and res.updated) else ("rolled_back" if res.ok else "failed")
    except (OSError, RuntimeError, ValueError) as exc:
        router_entry.ok = False
        router_entry.status = "failed"
        router_entry.error = str(exc)

    any_rolled_back = any(e.rolled_back for e in job.nodes)
    any_failed = any(not e.ok for e in job.nodes)
    job.rolled_back = any_rolled_back
    if any_failed:
        job.error = "; ".join(
            f"{e.display_name}: {e.error or 'rollback failed'}"
            for e in job.nodes
            if not e.ok
        )
    if router_entry.ok and router_entry.updated:
        job.status = "restarting"
        job.router_restarting = True
        job.finished_at = time.time()
        _schedule_router_restart(1.5)
    else:
        job.status = "failed" if any_failed else "done"
        job.finished_at = time.time()


@app.post("/api/system/update-cluster", response_model=ClusterUpdateJob)
async def start_cluster_update(
    request: Request, req: ClusterUpdateRequest | None = None
) -> ClusterUpdateJob:
    global _cluster_update_job, _cluster_update_task
    _assert_ui_update_allowed(request)
    if _cluster_update_job and _cluster_update_job.status == "running":
        raise HTTPException(status_code=409, detail="A cluster update or rollback is already in progress")
    body = req or ClusterUpdateRequest()
    job = ClusterUpdateJob(
        id=uuid.uuid4().hex[:12],
        action="update",
        status="running",
        started_at=time.time(),
        with_engine=body.with_engine,
    )
    _cluster_update_job = job
    _cluster_update_task = asyncio.create_task(_run_cluster_update_job(job, body))
    return job


@app.post("/api/system/rollback-cluster", response_model=ClusterUpdateJob)
async def start_cluster_rollback(
    request: Request, req: ClusterRollbackRequest | None = None
) -> ClusterUpdateJob:
    global _cluster_update_job, _cluster_update_task
    _assert_ui_update_allowed(request)
    if _cluster_update_job and _cluster_update_job.status == "running":
        raise HTTPException(status_code=409, detail="A cluster update or rollback is already in progress")
    body = req or ClusterRollbackRequest()
    job = ClusterUpdateJob(
        id=uuid.uuid4().hex[:12],
        action="rollback",
        status="running",
        started_at=time.time(),
    )
    _cluster_update_job = job
    _cluster_update_task = asyncio.create_task(_run_cluster_rollback_job(job, body))
    return job


@app.get("/api/system/update-cluster/status", response_model=ClusterUpdateJob)
async def get_cluster_update_status() -> ClusterUpdateJob:
    if _cluster_update_job is None:
        return ClusterUpdateJob(id="", status="idle")
    return reconcile_cluster_update_job(_cluster_update_job, cluster.nodes)


@app.get("/api/bench/history", response_model=list[BenchReport])
async def get_bench_history() -> list[BenchReport]:
    return await asyncio.to_thread(load_bench_history, DATA_DIR)


@app.post("/api/bench/run", response_model=BenchReport)
async def run_cluster_benchmark(req: BenchRunRequest) -> BenchReport:
    transport = StreamingASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://splitch.internal",
        headers=_internal_loopback_auth_headers(),
        timeout=httpx.Timeout(90.0, connect=5.0),
    ) as client:
        report = await run_benchmark_suite(
            req,
            router_url="http://splitch.internal",
            api_key=API_KEY,
            client=client,
        )
    await asyncio.to_thread(append_bench_history, DATA_DIR, report)
    return report


@app.post("/api/control", response_model=ControlState)
async def update_control(update: ControlUpdate) -> ControlState:
    return await cluster.update_control(
        gaming_mode=update.gaming_mode,
        force_node=update.force_node,
    )


@app.get("/api/theme", response_model=UiThemeConfig)
async def get_ui_theme() -> UiThemeConfig:
    return cluster.theme


@app.patch("/api/theme", response_model=UiThemeConfig)
async def patch_ui_theme(update: UiThemeUpdate) -> UiThemeConfig:
    try:
        return await cluster.update_theme(update)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/system/join-cluster", response_model=JoinClusterResult)
async def join_existing_cluster(
    req: JoinClusterRequest, request: Request
) -> JoinClusterResult:
    _assert_ui_update_allowed(request)
    ca_bundle = os.getenv("SPLITCH_CA_BUNDLE", "").strip()
    result = await asyncio.to_thread(
        convert_standalone_to_worker,
        req.router_url,
        join_token=req.join_token,
        api_key=req.api_key,
        node_id=req.node_id,
        display_name=req.display_name,
        role=req.role,
        advertise_host=req.advertise_host,
        purge_router_data=req.purge_router_data,
        dry_run=req.dry_run,
        ca_bundle=ca_bundle,
    )
    return result


@app.post("/api/nodes", response_model=NodeRegisterResponse)
async def register_node(
    req: NodeRegisterRequest, request: Request, response: Response
) -> NodeRegisterResponse:
    slug = req.id.strip().lower()
    if not NODE_SLUG_RE.fullmatch(slug):
        raise HTTPException(
            status_code=400, detail="Node id must be lowercase alphanumeric/hyphen/underscore"
        )
    req.id = slug
    is_admin = (await _auth_method_async(request)) != "none"
    used_join_token = False
    consumed_hint = ""
    if _auth_enabled() and not is_admin:
        jtok = request.headers.get("x-splitch-join-token", "")
        tok = join_tokens.consume_token(jtok)
        if tok is None:
            raise HTTPException(status_code=401, detail="Invalid or expired join token")
        used_join_token = True
        consumed_hint = (tok.node_hint or "").strip().lower()
    else:
        # Consume optional join token even on open routers so single-use semantics stay consistent
        jtok = request.headers.get("x-splitch-join-token", "")
        if jtok:
            tok = join_tokens.consume_token(jtok)
            if tok is not None:
                used_join_token = True
                consumed_hint = (tok.node_hint or "").strip().lower()

    if used_join_token:
        if consumed_hint and slug != consumed_hint:
            raise HTTPException(
                status_code=403,
                detail=f"Join token is bound to node_id '{consumed_hint}', not '{slug}'",
            )
        if slug in cluster.nodes:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Node '{slug}' is already registered; "
                    "admin authentication is required to overwrite an existing node"
                ),
            )

    req.agent_url = await _validate_node_url(req.agent_url, "agent_url")
    req.engine_url = await _validate_node_url(req.engine_url, "engine_url")
    req.media_url = await _validate_node_url(req.media_url, "media_url", allow_empty=True)

    if used_join_token:
        agent_host = (urlparse(req.agent_url).hostname or "").strip().lower()
        agent_addrs = await _resolve_host_ips(agent_host)
        router_hosts = _router_owned_hosts(request)
        if agent_addrs & router_hosts:
            raise HTTPException(
                status_code=403,
                detail=f"agent_url host '{agent_host}' collides with the router's own address",
            )
        for existing_id, existing in cluster.nodes.items():
            if existing_id == slug:
                continue
            ex_host = (urlparse(existing.agent_url).hostname or "").strip().lower()
            if ex_host and (ex_host == agent_host or (await _resolve_host_ips(ex_host)) & agent_addrs):
                raise HTTPException(
                    status_code=409,
                    detail=f"agent_url host '{agent_host}' collides with existing node '{existing_id}'",
                )

    agent_cert_pem: str | None = None
    ca_bundle_pem: str | None = None
    if req.csr_pem.strip():
        from backend.shared.tls import sign_agent_csr

        try:
            agent_cert_pem, ca_bundle_pem, _ = await asyncio.to_thread(
                sign_agent_csr,
                req.csr_pem,
                node_id=slug,
                allowed_urls=[req.agent_url],
            )
        except (ValueError, TypeError, OSError) as exc:
            raise HTTPException(status_code=400, detail=f"Invalid agent CSR: {exc}") from exc
        await cluster.reload_http_clients()

    if cluster.router_public_key_compact:
        response.headers["X-Splitch-Router-Public-Key"] = cluster.router_public_key_compact
    node = await cluster.register_node(req)
    return NodeRegisterResponse(
        **node.model_dump(),
        agent_cert_pem=agent_cert_pem,
        ca_bundle_pem=ca_bundle_pem,
    )


@app.patch("/api/nodes/{node_id}", response_model=NodeStatus)
async def update_node_config(node_id: str, patch: NodeUpdateRequest) -> NodeStatus:
    if patch.agent_url is not None:
        patch.agent_url = await _validate_node_url(patch.agent_url, "agent_url")
    if patch.engine_url is not None:
        patch.engine_url = await _validate_node_url(patch.engine_url, "engine_url")
    if patch.media_url is not None:
        patch.media_url = await _validate_node_url(patch.media_url, "media_url", allow_empty=True)
    updated = await cluster.update_node(node_id, patch)
    if updated is None:
        raise HTTPException(status_code=404, detail=f"Node '{node_id}' not found")
    return updated


@app.get("/api/nodes/{node_id}/engine-config", response_model=EngineRuntimeConfig)
async def get_node_engine_config(node_id: str) -> EngineRuntimeConfig:
    node = cluster.nodes.get(node_id)
    if not node or not node.online:
        raise HTTPException(status_code=503, detail=f"Node '{node_id}' is offline")
    try:
        async with httpx.AsyncClient(
            timeout=10.0,
            auth=cluster.agent_auth(node_id),
            verify=cluster.httpx_verify,
        ) as client:
            r = await client.get(f"{node.agent_url}/engine/runtime-config")
            if r.status_code >= 400:
                raise HTTPException(status_code=r.status_code, detail=r.text[:300])
            return EngineRuntimeConfig.model_validate(r.json())
    except HTTPException:
        raise
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/api/nodes/{node_id}/engine-config", response_model=EngineRuntimeConfig)
async def set_node_engine_config(
    node_id: str, cfg: EngineRuntimeConfig
) -> EngineRuntimeConfig:
    node = cluster.nodes.get(node_id)
    if not node or not node.online:
        raise HTTPException(status_code=503, detail=f"Node '{node_id}' is offline")
    try:
        async with httpx.AsyncClient(
            timeout=25.0,
            auth=cluster.agent_auth(node_id),
            verify=cluster.httpx_verify,
        ) as client:
            r = await client.post(
                f"{node.agent_url}/engine/runtime-config",
                json=cfg.model_dump(),
            )
            if r.status_code >= 400:
                raise HTTPException(status_code=r.status_code, detail=r.text[:300])
            return EngineRuntimeConfig.model_validate(r.json())
    except HTTPException:
        raise
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.get("/api/nodes/{node_id}/storage/usage", response_model=StorageUsageResponse)
async def get_node_storage_usage(node_id: str) -> StorageUsageResponse:
    node = cluster.nodes.get(node_id)
    if not node or not node.online:
        raise HTTPException(status_code=503, detail=f"Node '{node_id}' is offline")
    try:
        async with httpx.AsyncClient(
            timeout=10.0,
            auth=cluster.agent_auth(node_id),
            verify=cluster.httpx_verify,
        ) as client:
            r = await client.get(f"{node.agent_url}/files/storage/usage")
            if r.status_code >= 400:
                raise HTTPException(status_code=r.status_code, detail=r.text[:300])
            return StorageUsageResponse.model_validate(r.json())
    except HTTPException:
        raise
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/api/nodes/{node_id}/storage/clean-cache", response_model=StorageCleanResponse)
async def clean_node_storage_cache(node_id: str) -> StorageCleanResponse:
    node = cluster.nodes.get(node_id)
    if not node or not node.online:
        raise HTTPException(status_code=503, detail=f"Node '{node_id}' is offline")
    try:
        async with httpx.AsyncClient(
            timeout=25.0,
            auth=cluster.agent_auth(node_id),
            verify=cluster.httpx_verify,
        ) as client:
            r = await client.post(f"{node.agent_url}/files/storage/clean-cache", json={})
            if r.status_code >= 400:
                raise HTTPException(status_code=r.status_code, detail=r.text[:300])
            return StorageCleanResponse.model_validate(r.json())
    except HTTPException:
        raise
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.delete("/api/nodes/{node_id}")
async def remove_node(node_id: str) -> dict:
    removed = await cluster.remove_node(node_id)
    if not removed:
        raise HTTPException(status_code=404, detail="Node not found")
    return {"ok": True, "removed": node_id}


@app.post("/api/nodes/{node_id}/models/{action}")
async def control_node_model(
    node_id: str,
    action: Literal["load", "unload"],
    req: ModelActionRequest,
) -> dict:
    code, payload = await cluster.proxy_model_action(node_id, action, req.model)
    if code >= 400:
        raise HTTPException(status_code=code, detail=payload.get("detail", "Action failed"))
    return payload


@app.get("/api/nodes/{node_id}/dirs", response_model=WorkspaceDirListing)
async def browse_node_workspace(node_id: str, subpath: str = "") -> WorkspaceDirListing:
    node = cluster.nodes.get(node_id)
    if not node or not node.online:
        raise HTTPException(status_code=503, detail=f"Node '{node_id}' is offline")
    try:
        async with cluster.agent_http(timeout=8.0) as client:
            r = await client.get(
                f"{node.agent_url}/workspace/dirs",
                params={"subpath": subpath},
                timeout=8.0,
            )
            raise_for_agent_error(r, max_len=300)
            return WorkspaceDirListing.model_validate(r.json())
    except HTTPException:
        raise
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


def _is_ws_authenticated(websocket: WebSocket) -> bool:
    if not _auth_enabled():
        return True
    auth = websocket.headers.get("authorization", "")
    header_tok = (
        auth[7:].strip()
        if auth.lower().startswith("bearer ")
        else websocket.headers.get("x-api-key", "").strip()
    )
    if header_tok and _verify_api_key(header_tok):
        return True
    cookie_tok = websocket.cookies.get(SESSION_COOKIE_NAME, "").strip()
    if cookie_tok and _verify_session_token(cookie_tok):
        return True
    ticket = websocket.query_params.get("ticket", "").strip()
    return bool(ticket and _consume_ws_ticket(ticket))


@app.websocket("/ws/status")
async def ws_status(websocket: WebSocket) -> None:
    if not _is_valid_ws_request(websocket) or not _is_ws_authenticated(websocket):
        await websocket.close(code=1008)
        return
    await websocket.accept()
    cluster.register_ws(websocket)
    try:
        await websocket.send_json(cluster.build_snapshot().model_dump(mode="json"))
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        cluster.unregister_ws(websocket)


@app.websocket("/ws/swarm/{run_id}")
async def ws_swarm_run(websocket: WebSocket, run_id: str) -> None:
    if not _is_valid_ws_request(websocket) or not _is_ws_authenticated(websocket):
        await websocket.close(code=1008)
        return
    await websocket.accept()
    swarm_mgr = _chat_router.swarm_mgr  # type: ignore[attr-defined]
    swarm_mgr.register_ws(run_id, websocket)
    try:
        await websocket.send_json(await swarm_mgr.build_ws_snapshot(run_id))
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        swarm_mgr.unregister_ws(run_id, websocket)


@app.api_route("/favicon.svg", methods=["GET", "HEAD"], include_in_schema=False)
async def serve_favicon():
    return Response(
        content=render_svg_text(theme=cluster.theme),
        media_type="image/svg+xml",
        headers={"Cache-Control": "no-cache"},
    )


# ── Static Dashboard Serving (built Vite bundle) ─────────────────────────────

_BUNDLE_ROOT = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[2]))
_DIST_DIR = _BUNDLE_ROOT / "dashboard" / "dist"
_PUBLIC_DIR = _BUNDLE_ROOT / "dashboard" / "public"
if _DIST_DIR.exists():
    _assets = _DIST_DIR / "assets"
    if _assets.exists():
        app.mount("/assets", StaticFiles(directory=str(_assets)), name="assets")

    @app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
    async def serve_dashboard():
        return FileResponse(str(_DIST_DIR / "index.html"))

_icons = _DIST_DIR / "icons" if (_DIST_DIR / "icons").exists() else _PUBLIC_DIR / "icons"
if _icons.exists():
    app.mount("/icons", StaticFiles(directory=str(_icons)), name="pwa_icons")

for _route_path, _file_name, _media_type in (
    ("/theme-init.js", "theme-init.js", "application/javascript"),
    ("/manifest.webmanifest", "manifest.webmanifest", "application/manifest+json"),
    ("/sw.js", "sw.js", "application/javascript"),
    ("/favicon.svg", "favicon.svg", "image/svg+xml"),
):
    _static_file = (
        _DIST_DIR / _file_name if (_DIST_DIR / _file_name).exists() else _PUBLIC_DIR / _file_name
    )
    if _static_file.exists():

        def _make_static_handler(target: Path, mime: str):
            async def _serve_static():
                return FileResponse(str(target), media_type=mime)

            return _serve_static

        app.add_api_route(
            _route_path,
            _make_static_handler(_static_file, _media_type),
            methods=["GET", "HEAD"],
            include_in_schema=False,
        )
