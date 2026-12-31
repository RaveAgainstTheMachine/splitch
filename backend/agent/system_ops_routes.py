"""Authenticated node-local `/system/*` routes mounted on `splitch-agent`."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query

from backend.shared.models.platform import (
    SandboxPosture,
    ServiceRestartResponse,
    SystemLogResponse,
    SystemServicesResponse,
)
from backend.shared.system_ops import (
    _query_services_sync,
    _read_logs_sync,
    _restart_service_sync,
    collect_sandbox_posture_sync,
)

AgentLogTarget = Literal["agent", "llama", "tray"]
AgentServiceTarget = Literal["agent", "llama"]


def build_system_ops_agent_router(main_getter: Callable[[], Any]) -> APIRouter:
    """Build `/system/services`, `/system/logs`, `/system/services/{target}/restart`, `/system/posture`."""
    router = APIRouter(tags=["system"])

    @router.get("/system/services", response_model=SystemServicesResponse)
    async def agent_system_services() -> SystemServicesResponse:
        m = main_getter()
        return await asyncio.to_thread(
            _query_services_sync,
            targets=("agent", "llama"),
            scope="node",
            node_id=str(getattr(m, "NODE_ID", "") or ""),
        )

    @router.get("/system/logs", response_model=SystemLogResponse)
    async def agent_system_logs(
        target: Annotated[AgentLogTarget, Query()] = "agent",
        tail: Annotated[int, Query(ge=1, le=1000)] = 200,
    ) -> SystemLogResponse:
        if target not in ("agent", "llama", "tray"):
            raise HTTPException(status_code=400, detail=f"Unsupported agent log target: {target}")
        m = main_getter()
        return await asyncio.to_thread(
            _read_logs_sync,
            target,
            tail,
            scope="node",
            node_id=str(getattr(m, "NODE_ID", "") or ""),
        )

    @router.post("/system/services/{target}/restart", response_model=ServiceRestartResponse)
    async def agent_restart_service(target: AgentServiceTarget) -> ServiceRestartResponse:
        if target not in ("agent", "llama"):
            raise HTTPException(status_code=400, detail=f"Unsupported agent service target: {target}")
        return await asyncio.to_thread(_restart_service_sync, target)

    @router.get("/system/posture", response_model=SandboxPosture)
    async def agent_system_posture() -> SandboxPosture:
        m = main_getter()
        return await asyncio.to_thread(
            collect_sandbox_posture_sync,
            node_id=str(getattr(m, "NODE_ID", "") or "local"),
            tools_enabled=bool(getattr(m, "ENABLE_TOOLS", False)),
            workspace_root=str(getattr(m, "WORKSPACE_ROOT", "") or ""),
            sandbox_mode=str(getattr(m, "CMD_SANDBOX", "required") or "required"),
            allow_net=bool(getattr(m, "CMD_SANDBOX_ALLOW_NET", False)),
        )

    return router
