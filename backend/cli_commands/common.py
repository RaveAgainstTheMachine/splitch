"""Shared CLI helpers: stdio encoding, log rotation, engine probing, bind-auth & TLS kwargs."""

from __future__ import annotations

import argparse
import contextlib
import os
import re
import socket
import sys
from pathlib import Path

import httpx

from backend.router.auth import ensure_router_api_key
from backend.router.config import load_config
from backend.shared.secrets import generate_ed25519_keypair
from backend.shared.security import is_loopback_host
from backend.shared.tls import resolve_tls_files

_MAX_LOG_BYTES = 10 * 1024 * 1024  # 10 MiB
_MAX_LOG_BACKUPS = 3


def ensure_utf8_stdio() -> None:
    """Reconfigure stdout/stderr to UTF-8 with `errors='replace'` (prevents Windows cp1252 crashes)."""
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            with contextlib.suppress(OSError, ValueError, AttributeError):
                reconf(encoding="utf-8", errors="replace")


def _ensure_std_streams() -> None:
    """Guard windowless GUI processes (`splitchw.exe` / `pythonw.exe`) where stdout/stderr are None."""
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
    ensure_utf8_stdio()


def _detect_local_engine() -> str:
    """Auto-probe common local inference ports (llama-server, Ollama, LM Studio, vLLM)."""
    from backend.shared.loopback import is_loopback_url_listening, listening_loopback_ports

    candidates = [
        ("http://127.0.0.1:8081", "/models"),
        ("http://127.0.0.1:11434", "/api/tags"),
        ("http://127.0.0.1:1234", "/v1/models"),
        ("http://127.0.0.1:8000", "/v1/models"),
    ]
    open_ports = listening_loopback_ports()
    for base, path in candidates:
        if not is_loopback_url_listening(base, open_ports):
            continue
        try:
            r = httpx.get(f"{base}{path}", timeout=0.6)
            if r.status_code == 200:
                return base
        except httpx.HTTPError:
            continue
    return "http://127.0.0.1:8081"


def _guess_lan_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("1.1.1.1", 80))
            return str(s.getsockname()[0])
    except OSError:
        return "127.0.0.1"


def _slugify(raw: str) -> str:
    s = re.sub(r"[^a-z0-9_\-]+", "-", raw.lower()).strip("-")[:32]
    return s or "node"


def _rotate_log_if_large(
    log_path: Path,
    *,
    max_bytes: int = _MAX_LOG_BYTES,
    backups: int = _MAX_LOG_BACKUPS,
) -> None:
    """Rotate `log_path` when it exceeds `max_bytes` so Windows/Linux logs stay bounded."""
    try:
        if not log_path.is_file() or log_path.stat().st_size < max_bytes:
            return
        oldest = log_path.with_name(f"{log_path.name}.{backups}")
        if oldest.exists():
            oldest.unlink(missing_ok=True)
        for idx in range(backups - 1, 0, -1):
            src = log_path.with_name(f"{log_path.name}.{idx}")
            if src.exists():
                src.replace(log_path.with_name(f"{log_path.name}.{idx + 1}"))
        log_path.replace(log_path.with_name(f"{log_path.name}.1"))
    except OSError:
        return


def _uvicorn_tls_and_proxy_kwargs(args: argparse.Namespace) -> dict:
    cfg = load_config(getattr(args, "config", None))
    certfile = getattr(args, "ssl_certfile", None) or (cfg.tls.certfile or None)
    keyfile = getattr(args, "ssl_keyfile", None) or (cfg.tls.keyfile or None)
    le_domain = getattr(args, "letsencrypt_domain", None) or (cfg.tls.letsencrypt_domain or None)
    behind_proxy = bool(
        getattr(args, "behind_proxy", False)
        or getattr(args, "http", False)
        or cfg.tls.behind_proxy
        or os.getenv("SPLITCH_ALLOW_HTTP", "").strip().lower() in ("1", "true", "yes")
    )
    self_signed = bool(
        getattr(args, "tls_self_signed", False) or cfg.tls.self_signed or not behind_proxy
    )

    ssl_cert, ssl_key = resolve_tls_files(
        certfile=certfile,
        keyfile=keyfile,
        letsencrypt_domain=le_domain,
        self_signed=self_signed,
        behind_proxy=behind_proxy,
    )
    proxy_headers = not bool(getattr(args, "no_proxy_headers", False))
    fwd_ips = (
        getattr(args, "forwarded_allow_ips", None)
        or os.getenv("SPLITCH_TRUSTED_PROXIES", "").strip()
        or cfg.security.trusted_proxies
    )
    kwargs: dict = {
        "proxy_headers": proxy_headers,
        "forwarded_allow_ips": fwd_ips,
    }
    if ssl_cert and ssl_key:
        kwargs["ssl_certfile"] = ssl_cert
        kwargs["ssl_keyfile"] = ssl_key
    return kwargs


def _enforce_auth_on_exposed_bind(
    component: str,
    host: str,
    *,
    require_api_key: bool = False,
    require_agent_token: bool = False,
    allow_unauthenticated: bool = False,
) -> bool:
    """
    Refuse binding non-loopback interfaces without authentication unless explicitly overridden via
    `--allow-unauthenticated` or `SPLITCH_ALLOW_UNAUTH_LAN=1`.
    """
    if is_loopback_host(host):
        return True
    env_override = os.getenv("SPLITCH_ALLOW_UNAUTH_LAN", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )
    override = bool(allow_unauthenticated or env_override)

    if require_api_key and not (
        os.getenv("SPLITCH_API_KEY", "").strip() or os.getenv("SPLITCH_API_KEY_HASH", "").strip()
    ):
        if not override:
            print(
                f"[splitch] REFUSED: {component} cannot bind non-loopback address '{host}' "
                "without SPLITCH_API_KEY or SPLITCH_API_KEY_HASH.\n"
                "[splitch] Generate a salted hash:  export SPLITCH_API_KEY_HASH=\"$(splitch secret hash)\"\n"
                "[splitch] Or explicitly override on a private LAN with --allow-unauthenticated "
                "(or SPLITCH_ALLOW_UNAUTH_LAN=1).",
                file=sys.stderr,
            )
            return False
        print(
            f"[splitch] SECURITY WARNING: {component} binding to {host} without authentication "
            "(--allow-unauthenticated enabled).",
            file=sys.stderr,
        )

    if require_agent_token:
        from backend.shared.cluster_join import resolve_router_public_key

        has_auth = bool(
            os.getenv("SPLITCH_AGENT_TOKEN", "").strip()
            or resolve_router_public_key()
        )
    else:
        has_auth = True
    if require_agent_token and not has_auth:
        if not override:
            print(
                f"[splitch] REFUSED: {component} cannot bind non-loopback address '{host}' "
                "without SPLITCH_ROUTER_PUBLIC_KEY or SPLITCH_AGENT_TOKEN.\n"
                "[splitch] Generate router Ed25519 keys:  splitch secret init-agent-keys\n"
                "[splitch] Or explicitly override on a private LAN with --allow-unauthenticated "
                "(or SPLITCH_ALLOW_UNAUTH_LAN=1).",
                file=sys.stderr,
            )
            return False
        print(
            f"[splitch] SECURITY WARNING: {component} binding to {host} without agent auth "
            "(--allow-unauthenticated enabled; remote mutating tools remain disabled).",
            file=sys.stderr,
        )
    return True


def _ensure_local_router_keys(data_dir: Path) -> tuple[str | None, bool, Path]:
    """Ensure router API key hash and Ed25519 keypair exist on disk (no keyless mode).

    Does NOT write SPLITCH_API_KEY_HASH into os.environ so `backend.router.app`
    detects `key_source = 'auto_generated'` and allows live key rotation.
    """
    created_key = False
    raw_key: str | None = None
    if not (
        os.getenv("SPLITCH_API_KEY", "").strip()
        or os.getenv("SPLITCH_API_KEY_HASH", "").strip()
    ):
        raw_key, _, created_key = ensure_router_api_key(data_dir)
    priv_path = data_dir / "router_ed25519.pem"
    if not priv_path.is_file() and not os.getenv("SPLITCH_ROUTER_PRIVATE_KEY", "").strip():
        generate_ed25519_keypair(priv_path, data_dir / "router_ed25519.pub")
    return raw_key, created_key, priv_path
