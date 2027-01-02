"""Modular CLI command handlers backing `backend.cli`."""

from __future__ import annotations

from .common import (
    _MAX_LOG_BACKUPS,
    _MAX_LOG_BYTES,
    _detect_local_engine,
    _enforce_auth_on_exposed_bind,
    _ensure_local_router_keys,
    _ensure_std_streams,
    _guess_lan_ip,
    _rotate_log_if_large,
    _slugify,
    _uvicorn_tls_and_proxy_kwargs,
    ensure_utf8_stdio,
)
from .desktop import _cmd_desktop, _cmd_launch, _cmd_tray
from .ops import (
    _cmd_bench,
    _cmd_bench_kv,
    _cmd_doctor,
    _cmd_engine,
    _cmd_rollback,
    _cmd_update,
    _cmd_version,
)
from .runtime import (
    _build_local_agent_cmd,
    _cmd_agent,
    _cmd_init,
    _cmd_join,
    _cmd_router,
    _cmd_stop,
    _cmd_up,
    _maybe_start_local_llama_server,
    _resolve_local_llama_binary,
)
from .secrets import _cmd_secret
from .services import _cmd_logs, _cmd_service, _win_register_task
from .tls import _cmd_tls

__all__ = [
    "_MAX_LOG_BACKUPS",
    "_MAX_LOG_BYTES",
    "_build_local_agent_cmd",
    "_cmd_agent",
    "_cmd_bench",
    "_cmd_bench_kv",
    "_cmd_desktop",
    "_cmd_doctor",
    "_cmd_engine",
    "_cmd_init",
    "_cmd_join",
    "_cmd_launch",
    "_cmd_logs",
    "_cmd_rollback",
    "_cmd_router",
    "_cmd_secret",
    "_cmd_service",
    "_cmd_stop",
    "_cmd_tls",
    "_cmd_tray",
    "_cmd_up",
    "_cmd_update",
    "_cmd_version",
    "_detect_local_engine",
    "_enforce_auth_on_exposed_bind",
    "_ensure_local_router_keys",
    "_ensure_std_streams",
    "_guess_lan_ip",
    "_maybe_start_local_llama_server",
    "_resolve_local_llama_binary",
    "_rotate_log_if_large",
    "_slugify",
    "_uvicorn_tls_and_proxy_kwargs",
    "_win_register_task",
    "ensure_utf8_stdio",
]
