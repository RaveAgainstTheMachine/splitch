"""Authentication, session token lifecycle, and CSRF origin helpers for the Splitch router."""

from __future__ import annotations

import asyncio
import hmac
import secrets
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from fastapi import Request

from backend.shared.secrets import hash_secret_sha256, verify_secret_hash, write_private_text

SESSION_COOKIE_NAME = "splitch_session"
SESSION_TTL_S = 86400.0
SESSION_TOKENS: dict[str, float] = {}
INTERNAL_SESSION_TOKEN = secrets.token_urlsafe(32)
WS_TICKET_TTL_S = 30.0
WS_TICKETS: dict[str, float] = {}
_WS_TICKET_MAX = 256


def prune_expired_ws_tickets(now: float | None = None) -> None:
    cur = time.time() if now is None else now
    expired = [k for k, exp in WS_TICKETS.items() if exp <= cur]
    for k in expired:
        WS_TICKETS.pop(k, None)


def issue_ws_ticket(ttl_s: float = WS_TICKET_TTL_S) -> str:
    """Issue a short-lived single-use ticket for WebSocket authentication."""
    now = time.time()
    prune_expired_ws_tickets(now)
    if len(WS_TICKETS) >= _WS_TICKET_MAX:
        oldest = min(WS_TICKETS.items(), key=lambda kv: kv[1])[0]
        WS_TICKETS.pop(oldest, None)
    ticket = f"wst_{secrets.token_urlsafe(24)}"
    WS_TICKETS[ticket] = now + max(1.0, float(ttl_s))
    return ticket


def consume_ws_ticket(candidate: str) -> bool:
    """Atomically consume a WebSocket ticket; returns True only once before expiry."""
    cleaned = candidate.strip()
    if not cleaned:
        return False
    now = time.time()
    prune_expired_ws_tickets(now)
    exp = WS_TICKETS.pop(cleaned, None)
    return exp is not None and exp > now


def verify_api_key(candidate: str, *, api_key: str, api_key_hash: str) -> bool:
    cleaned = candidate.strip()
    if not cleaned:
        return False
    if api_key_hash and verify_secret_hash(cleaned, api_key_hash):
        return True
    return bool(api_key and hmac.compare_digest(cleaned, api_key))


def prune_expired_sessions(now: float | None = None) -> None:
    cur = time.time() if now is None else now
    expired = [k for k, exp in SESSION_TOKENS.items() if exp <= cur]
    for k in expired:
        SESSION_TOKENS.pop(k, None)


def issue_session_token() -> str:
    now = time.time()
    prune_expired_sessions(now)
    if len(SESSION_TOKENS) >= 512:
        oldest = min(SESSION_TOKENS.items(), key=lambda kv: kv[1])[0]
        SESSION_TOKENS.pop(oldest, None)
    tok = secrets.token_urlsafe(32)
    SESSION_TOKENS[tok] = now + SESSION_TTL_S
    return tok


def verify_session_token(candidate: str) -> bool:
    cleaned = candidate.strip()
    if not cleaned:
        return False
    now = time.time()
    prune_expired_sessions(now)
    if hmac.compare_digest(cleaned, INTERNAL_SESSION_TOKEN):
        return True
    exp = SESSION_TOKENS.get(cleaned)
    if exp is None or exp <= now:
        SESSION_TOKENS.pop(cleaned, None)
        return False
    SESSION_TOKENS[cleaned] = now + SESSION_TTL_S
    return True


def revoke_session_token(candidate: str) -> None:
    cleaned = candidate.strip()
    if cleaned:
        SESSION_TOKENS.pop(cleaned, None)


def revoke_all_sessions(*, keep_token: str | None = None) -> int:
    """Revoke all active browser session tokens, optionally preserving `keep_token`."""
    keep = (keep_token or "").strip()
    to_remove = [tok for tok in SESSION_TOKENS if tok != keep]
    for tok in to_remove:
        SESSION_TOKENS.pop(tok, None)
    return len(to_remove)


_ROUTER_KEY_FILE = "router_api_key.key"
_ROUTER_HASH_FILE = "router_api_key.hash"


def read_stored_router_api_key(data_dir: Path) -> str | None:
    """Return the locally stored auto-generated router API key, if present."""
    key_path = data_dir / _ROUTER_KEY_FILE
    if not key_path.is_file():
        return None
    try:
        val = key_path.read_text(encoding="utf-8").strip()
        return val or None
    except OSError:
        return None


def rotate_router_api_key(data_dir: Path) -> tuple[str, str]:
    """Generate and persist a fresh 256-bit router API key (`sp_...`) and salted SHA-256 hash (0600)."""
    data_dir.mkdir(parents=True, exist_ok=True)
    raw_key = f"sp_{secrets.token_urlsafe(32)}"
    key_hash = hash_secret_sha256(raw_key)
    write_private_text(data_dir / _ROUTER_HASH_FILE, key_hash + "\n")
    write_private_text(data_dir / _ROUTER_KEY_FILE, raw_key + "\n")
    return raw_key, key_hash


def ensure_router_api_key(data_dir: Path) -> tuple[str | None, str, bool]:
    """Load `<data_dir>/router_api_key.hash` or auto-generate a strong keypair on first run.

    Returns `(raw_key_or_none, key_hash, created_now)`.
    """
    hash_path = data_dir / _ROUTER_HASH_FILE
    if hash_path.is_file():
        try:
            existing_hash = hash_path.read_text(encoding="utf-8").strip()
            if existing_hash:
                return read_stored_router_api_key(data_dir), existing_hash, False
        except OSError:
            pass
    raw_key, key_hash = rotate_router_api_key(data_dir)
    return raw_key, key_hash, True


def resolve_auth_method(
    request: Request,
    *,
    api_key: str,
    api_key_hash: str,
) -> Literal["open", "header", "cookie", "none"]:
    if not (api_key or api_key_hash):
        return "open"
    auth = request.headers.get("authorization", "")
    header_tok = (
        auth[7:].strip()
        if auth.lower().startswith("bearer ")
        else request.headers.get("x-api-key", "").strip()
    )
    if header_tok and verify_api_key(header_tok, api_key=api_key, api_key_hash=api_key_hash):
        return "header"
    cookie_tok = request.cookies.get(SESSION_COOKIE_NAME, "").strip()
    if cookie_tok and verify_session_token(cookie_tok):
        return "cookie"
    return "none"


async def resolve_auth_method_async(
    request: Request,
    *,
    api_key: str,
    api_key_hash: str,
) -> Literal["open", "header", "cookie", "none"]:
    """Non-blocking auth resolution that offloads legacy `scrypt$` verification to a worker thread."""
    if not (api_key or api_key_hash):
        return "open"
    auth = request.headers.get("authorization", "")
    header_tok = (
        auth[7:].strip()
        if auth.lower().startswith("bearer ")
        else request.headers.get("x-api-key", "").strip()
    )
    if header_tok:
        if api_key_hash and api_key_hash.strip().lower().startswith("scrypt$"):
            ok = await asyncio.to_thread(
                verify_api_key, header_tok, api_key=api_key, api_key_hash=api_key_hash
            )
        else:
            ok = verify_api_key(header_tok, api_key=api_key, api_key_hash=api_key_hash)
        if ok:
            return "header"
    cookie_tok = request.cookies.get(SESSION_COOKIE_NAME, "").strip()
    if cookie_tok and verify_session_token(cookie_tok):
        return "cookie"
    return "none"


def is_origin_allowed(
    request: Request,
    origin: str,
    *,
    allowed_origins: Iterable[str],
) -> bool:
    parsed = urlparse(origin.strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    norm_origin = f"{parsed.scheme}://{parsed.netloc}".lower()
    req_host = (request.headers.get("host") or request.url.netloc or "").strip().lower()
    if req_host and parsed.netloc.lower() == req_host:
        return True
    allowed_set = {
        o.strip().rstrip("/").lower()
        for o in allowed_origins
        if o and o.strip()
    }
    return norm_origin in allowed_set
