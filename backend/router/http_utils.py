"""Shared HTTP helper utilities for router-to-agent proxy endpoints."""

from __future__ import annotations

import contextlib

import httpx
from fastapi import HTTPException


def extract_agent_error_detail(resp: httpx.Response, *, max_len: int = 300) -> str:
    """Extract upstream agent error detail from JSON body or raw text fallback."""
    detail = resp.text[:max_len]
    with contextlib.suppress(ValueError):
        parsed = resp.json()
        if isinstance(parsed, dict) and "detail" in parsed:
            detail = str(parsed["detail"])
    return detail


def raise_for_agent_error(resp: httpx.Response, *, max_len: int = 300) -> None:
    """Raise FastAPI HTTPException preserving upstream agent status code and JSON detail."""
    if resp.status_code < 400:
        return
    raise HTTPException(
        status_code=resp.status_code,
        detail=extract_agent_error_detail(resp, max_len=max_len),
    )
