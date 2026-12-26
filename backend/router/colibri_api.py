"""Router control-plane endpoints for Managed Colibri Engine (`/api/colibri/*`)."""

from __future__ import annotations

import asyncio

import httpx
from fastapi import APIRouter, HTTPException, Query

from backend.router.http_utils import raise_for_agent_error
from backend.router.telemetry import ClusterState
from backend.shared.colibri_manager import (
    ColibriFitReport,
    ColibriNodeStatus,
    ColibriStartRequest,
    assess_colibri_fit,
)


def build_colibri_router(cluster: ClusterState) -> APIRouter:
    router = APIRouter(prefix="/api/colibri", tags=["colibri"])

    @router.get("/status", response_model=list[ColibriNodeStatus])
    async def get_cluster_colibri_status() -> list[ColibriNodeStatus]:
        out: list[ColibriNodeStatus] = []

        async def _fetch(node_id: str, agent_url: str) -> None:
            try:
                async with httpx.AsyncClient(
                    timeout=6.0, auth=cluster.agent_auth(), verify=cluster.httpx_verify
                ) as client:
                    r = await client.get(f"{agent_url}/colibri/status")
                    if r.status_code == 200:
                        out.append(ColibriNodeStatus.model_validate(r.json()))
                        return
            except (httpx.HTTPError, ValueError):
                pass
            out.append(ColibriNodeStatus(node_id=node_id, error="Agent unreachable"))

        await asyncio.gather(
            *(_fetch(n.node_id, n.agent_url) for n in cluster.nodes.values() if n.online)
        )
        out.sort(key=lambda s: s.node_id)
        return out

    @router.get("/nodes/{node_id}/fit", response_model=ColibriFitReport)
    async def get_colibri_node_fit(
        node_id: str,
        params_b: float = Query(..., gt=0.05, le=1000.0),
        quant: str = Query(default="Q4_K_M", max_length=24),
    ) -> ColibriFitReport:
        node = cluster.nodes.get(node_id)
        if node is None:
            raise HTTPException(status_code=404, detail=f"Node '{node_id}' not found")
        return assess_colibri_fit(node, params_b=params_b, quant=quant)

    async def _proxy_node_post(
        node_id: str, agent_path: str, payload: dict | None = None, *, timeout: float = 20.0
    ) -> dict:
        node = cluster.nodes.get(node_id)
        if not node or not node.online:
            raise HTTPException(status_code=503, detail=f"Node '{node_id}' is offline")
        try:
            async with cluster.agent_http(timeout=timeout) as client:
                r = await client.post(
                    f"{node.agent_url}{agent_path}", json=payload or {}, timeout=timeout
                )
                raise_for_agent_error(r, max_len=400)
                return r.json()
        except HTTPException:
            raise
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @router.post("/nodes/{node_id}/start", response_model=ColibriNodeStatus)
    async def start_colibri_on_node(node_id: str, req: ColibriStartRequest) -> dict:
        node = cluster.nodes.get(node_id)
        if node is not None and cluster.control.gaming_mode and node.yield_on_gaming:
            raise HTTPException(
                status_code=503,
                detail=f"Node '{node_id}' is yielded during Gaming Mode; Colibri start blocked",
            )
        return await _proxy_node_post(node_id, "/colibri/start", req.model_dump(), timeout=20.0)

    @router.post("/nodes/{node_id}/stop", response_model=ColibriNodeStatus)
    async def stop_colibri_on_node(node_id: str) -> dict:
        return await _proxy_node_post(node_id, "/colibri/stop", {}, timeout=15.0)

    return router
