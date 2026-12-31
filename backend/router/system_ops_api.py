"""Authenticated, secret-redacted system logs, OS service status/restart, and sandbox posture API.

Powers Settings -> System & Diagnostics -> Services & Logs (router host or any worker node) and
Settings -> Security & Secrets -> Audit & Sandboxes.
"""

from __future__ import annotations

import asyncio
import platform
import sys
from collections.abc import Callable
from typing import Annotated, Any

import httpx
from fastapi import APIRouter, HTTPException, Query, Request

from backend.shared.models.platform import (
    ClusterPostureResponse,
    SandboxPosture,
    ServiceRestartResponse,
    SystemLogResponse,
    SystemServicesResponse,
)
from backend.shared.system_ops import (
    LogTarget,
    ServiceTarget,
    _query_services_sync,
    _read_logs_sync,
    _restart_service_sync,
    redact_log_line,
)

__all__ = [
    "LogTarget",
    "ServiceTarget",
    "build_system_ops_router",
    "redact_log_line",
]


def _resolve_target_node(cluster: Any | None, node_id: str | None) -> Any | None:
    """Return None for router host (`node_id` omitted/empty/`__router__`), else node state or 404."""
    cleaned = (node_id or "").strip()
    if not cleaned or cleaned == "__router__":
        return None
    if cluster is None:
        raise HTTPException(status_code=404, detail=f"Node '{cleaned}' not found")
    nodes = getattr(cluster, "nodes", None) or {}
    node = nodes.get(cleaned)
    if node is None:
        raise HTTPException(status_code=404, detail=f"Node '{cleaned}' not found")
    return node


def _agent_request_headers(
    cluster: Any | None,
    internal_auth_headers_getter: Callable[..., dict[str, str]] | None,
    node_id: str,
    method: str,
    path: str,
    query: str = "",
) -> dict[str, str]:
    headers: dict[str, str] = {}
    if cluster is not None and hasattr(cluster, "agent_headers"):
        headers.update(
            cluster.agent_headers(method, path, target_node_id=node_id, query=query)
        )
    if internal_auth_headers_getter is not None:
        extra = internal_auth_headers_getter(node_id)
        if isinstance(extra, dict):
            headers.update(extra)
    return headers


def _verify_opt_for_node(cluster: Any | None) -> Any:
    if cluster is not None and hasattr(cluster, "httpx_verify"):
        return cluster.httpx_verify
    return True


def _local_router_posture() -> SandboxPosture:
    return SandboxPosture(
        node_id="__router__",
        host_label=platform.node() or "router",
        platform=sys.platform,
        tools_enabled=False,
        workspace_root="",
        sandbox_backend="none",
        sandbox_available=False,
        acl_configured=False,
        acl_default="deny",
        acl_rule_count=0,
        online=True,
    )


def build_system_ops_router(
    assert_ui_update_allowed: Callable[[Request], None],
    cluster: Any | None = None,
    internal_auth_headers_getter: Callable[[str], dict[str, str]] | None = None,
) -> APIRouter:
    """Mount `/api/system/logs`, `/api/system/services`, `/api/system/services/{target}/restart`, and `/api/system/posture`."""
    router = APIRouter(tags=["system"])

    @router.get("/api/system/logs", response_model=SystemLogResponse)
    async def get_system_logs(
        target: Annotated[LogTarget, Query()] = "agent",
        tail: Annotated[int, Query(ge=1, le=1000)] = 200,
        node_id: Annotated[str | None, Query()] = None,
    ) -> SystemLogResponse:
        node = _resolve_target_node(cluster, node_id)
        if node is None:
            return await asyncio.to_thread(_read_logs_sync, target, tail, scope="router", node_id=None)

        if target == "router":
            raise HTTPException(
                status_code=400,
                detail="Log target 'router' is only available on the router host",
            )
        agent_url = str(getattr(node, "agent_url", "") or "").rstrip("/")
        path = "/system/logs"
        query = f"target={target}&tail={tail}"
        headers = _agent_request_headers(
            cluster, internal_auth_headers_getter, node.node_id, "GET", path, query=query
        )
        try:
            async with httpx.AsyncClient(timeout=8.0, verify=_verify_opt_for_node(cluster)) as client:
                resp = await client.get(
                    f"{agent_url}{path}",
                    params={"target": target, "tail": tail},
                    headers=headers,
                )
        except httpx.HTTPError as exc:
            raise HTTPException(
                status_code=502,
                detail=f"Node '{node.node_id}' agent unreachable: {exc}",
            ) from exc
        if resp.status_code >= 400:
            raise HTTPException(
                status_code=resp.status_code if resp.status_code < 500 else 502,
                detail=f"Node '{node.node_id}' returned HTTP {resp.status_code}: {resp.text[:240]}",
            )
        data = SystemLogResponse.model_validate(resp.json())
        return data.model_copy(update={"node_id": node.node_id, "scope": "node", "redacted": True})

    @router.get("/api/system/services", response_model=SystemServicesResponse)
    async def get_system_services(
        node_id: Annotated[str | None, Query()] = None,
    ) -> SystemServicesResponse:
        node = _resolve_target_node(cluster, node_id)
        if node is None:
            return await asyncio.to_thread(_query_services_sync, scope="router", node_id=None)

        agent_url = str(getattr(node, "agent_url", "") or "").rstrip("/")
        path = "/system/services"
        headers = _agent_request_headers(
            cluster, internal_auth_headers_getter, node.node_id, "GET", path
        )
        try:
            async with httpx.AsyncClient(timeout=8.0, verify=_verify_opt_for_node(cluster)) as client:
                resp = await client.get(f"{agent_url}{path}", headers=headers)
        except httpx.HTTPError as exc:
            raise HTTPException(
                status_code=502,
                detail=f"Node '{node.node_id}' agent unreachable: {exc}",
            ) from exc
        if resp.status_code >= 400:
            raise HTTPException(
                status_code=resp.status_code if resp.status_code < 500 else 502,
                detail=f"Node '{node.node_id}' returned HTTP {resp.status_code}: {resp.text[:240]}",
            )
        data = SystemServicesResponse.model_validate(resp.json())
        return data.model_copy(update={"node_id": node.node_id, "scope": "node"})

    @router.post("/api/system/services/{target}/restart", response_model=ServiceRestartResponse)
    async def restart_system_service(
        target: ServiceTarget,
        request: Request,
        node_id: Annotated[str | None, Query()] = None,
    ) -> ServiceRestartResponse:
        assert_ui_update_allowed(request)
        if target not in ("router", "agent", "llama"):
            raise HTTPException(status_code=400, detail=f"Unsupported service target: {target}")
        node = _resolve_target_node(cluster, node_id)
        if node is None:
            return await asyncio.to_thread(_restart_service_sync, target)

        if target == "router":
            raise HTTPException(
                status_code=400,
                detail="Service 'router' can only be restarted on the router host",
            )
        agent_url = str(getattr(node, "agent_url", "") or "").rstrip("/")
        path = f"/system/services/{target}/restart"
        headers = _agent_request_headers(
            cluster, internal_auth_headers_getter, node.node_id, "POST", path
        )
        try:
            async with httpx.AsyncClient(timeout=15.0, verify=_verify_opt_for_node(cluster)) as client:
                resp = await client.post(f"{agent_url}{path}", headers=headers)
        except httpx.HTTPError as exc:
            raise HTTPException(
                status_code=502,
                detail=f"Node '{node.node_id}' agent unreachable: {exc}",
            ) from exc
        if resp.status_code >= 400:
            raise HTTPException(
                status_code=resp.status_code if resp.status_code < 500 else 502,
                detail=f"Node '{node.node_id}' returned HTTP {resp.status_code}: {resp.text[:240]}",
            )
        return ServiceRestartResponse.model_validate(resp.json())

    @router.get("/api/system/posture", response_model=ClusterPostureResponse)
    async def get_cluster_posture() -> ClusterPostureResponse:
        if cluster is None:
            return ClusterPostureResponse(nodes=[_local_router_posture()])
        nodes_map = getattr(cluster, "nodes", None) or {}
        if not nodes_map:
            return ClusterPostureResponse(nodes=[])

        async def _probe_node(node: Any) -> SandboxPosture:
            nid = str(getattr(node, "node_id", ""))
            dname = str(getattr(node, "display_name", "") or nid)
            if not bool(getattr(node, "online", False)):
                return SandboxPosture(
                    node_id=nid,
                    host_label=dname,
                    online=False,
                    error="Node is offline",
                )
            agent_url = str(getattr(node, "agent_url", "") or "").rstrip("/")
            path = "/system/posture"
            headers = _agent_request_headers(
                cluster, internal_auth_headers_getter, nid, "GET", path
            )
            try:
                async with httpx.AsyncClient(timeout=3.0, verify=_verify_opt_for_node(cluster)) as client:
                    resp = await client.get(f"{agent_url}{path}", headers=headers)
                if resp.status_code >= 400:
                    return SandboxPosture(
                        node_id=nid,
                        host_label=dname,
                        online=False,
                        error=f"HTTP {resp.status_code}",
                    )
                posture = SandboxPosture.model_validate(resp.json())
                return posture.model_copy(update={"node_id": nid, "online": True})
            except (httpx.HTTPError, ValueError) as exc:
                return SandboxPosture(
                    node_id=nid,
                    host_label=dname,
                    online=False,
                    error=str(exc)[:200],
                )

        results = await asyncio.gather(*(_probe_node(n) for n in nodes_map.values()))
        return ClusterPostureResponse(nodes=list(results))

    return router
