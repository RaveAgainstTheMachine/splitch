"""Authentication, session token lifecycle, and CSRF origin helpers for the Splitch router."""

from __future__ import annotations

import hmac
import secrets
import time
from collections.abc import Iterable
from typing import Literal
from urllib.parse import urlparse

from fastapi import Request

from backend.shared.secrets import verify_secret_hash

SESSION_COOKIE_NAME = "splitch_session"
SESSION_TTL_S = 86400.0
SESSION_TOKENS: dict[str, float] = {}
INTERNAL_SESSION_TOKEN = secrets.token_urlsafe(32)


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
