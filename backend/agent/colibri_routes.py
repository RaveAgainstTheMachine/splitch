"""Agent-side loopback Colibri sidecar routes (`/colibri/*`)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import APIRouter

from backend.shared.colibri_manager import (
    ColibriNodeStatus,
    ColibriSidecarManager,
    ColibriStartRequest,
)

colibri_manager = ColibriSidecarManager()


def build_colibri_agent_router(main_getter: Callable[[], Any]) -> APIRouter:
    router = APIRouter(prefix="/colibri", tags=["colibri"])

    @router.get("/status", response_model=ColibriNodeStatus)
    async def colibri_status() -> ColibriNodeStatus:
        m = main_getter()
        return await colibri_manager.status(m.NODE_ID)

    @router.post("/start", response_model=ColibriNodeStatus)
    async def colibri_start(req: ColibriStartRequest) -> ColibriNodeStatus:
        m = main_getter()
        return await colibri_manager.start(m.NODE_ID, model=req.model, port=req.port)

    @router.post("/stop", response_model=ColibriNodeStatus)
    async def colibri_stop() -> ColibriNodeStatus:
        m = main_getter()
        return await colibri_manager.stop(m.NODE_ID)

    return router
