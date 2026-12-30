"""Shared HTTP helper utilities for router-to-agent proxy endpoints."""

from __future__ import annotations

import contextlib
from typing import Any

import httpx
from fastapi import HTTPException
from fastapi.responses import StreamingResponse


class LeaseGuardedStreamingResponse(StreamingResponse):
    """StreamingResponse that deterministically releases GPU leases and closes upstream/iterator on disconnect."""

    def __init__(
        self,
        content: Any,
        *,
        lease: Any = None,
        upstream: Any = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(content, **kwargs)
        self._splitch_lease = lease
        self._splitch_upstream = upstream

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            if self._splitch_lease is not None:
                self._splitch_lease.release()
            aclose = getattr(self.body_iterator, "aclose", None)
            if callable(aclose):
                with contextlib.suppress(BaseException):
                    await aclose()
            if self._splitch_upstream is not None:
                with contextlib.suppress(BaseException):
                    await self._splitch_upstream.aclose()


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
