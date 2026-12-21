"""
Router control-plane endpoints for Tiered KV-Prefix Paging (`/api/kv/*`).
"""

from __future__ import annotations

import asyncio

import httpx
from fastapi import APIRouter, HTTPException

from backend.router.telemetry import ClusterState
from backend.shared.models import (
    KvSlotActionResponse,
    KvSlotForkRequest,
    KvSlotRestoreRequest,
    KvSlotSaveRequest,
    NodeKvCacheStatus,
)


def build_kv_router(cluster: ClusterState) -> APIRouter:
    router = APIRouter()

    def _require_node(node_id: str):
        node = cluster.nodes.get(node_id)
        if node is None:
            raise HTTPException(status_code=404, detail=f"Node '{node_id}' not found")
        if not node.online:
            raise HTTPException(status_code=503, detail=f"Node '{node_id}' is offline")
        return node

    @router.get("/api/kv/status", response_model=list[NodeKvCacheStatus])
    async def list_kv_status() -> list[NodeKvCacheStatus]:
        async def _fetch(node):
            if not node.online:
                return NodeKvCacheStatus(node_id=node.node_id, enabled=False)
            try:
                async with httpx.AsyncClient(
                    timeout=httpx.Timeout(6.0, connect=2.0),
                    verify=cluster.httpx_verify,
                ) as client:
                    r = await client.get(
                        f"{node.agent_url}/kv/status",
                        auth=cluster.agent_auth(),
                    )
                    if r.status_code == 200:
                        return NodeKvCacheStatus.model_validate(r.json())
            except (httpx.HTTPError, ValueError):
                pass
            return NodeKvCacheStatus(node_id=node.node_id, enabled=False)

        results = await asyncio.gather(*(_fetch(n) for n in cluster.nodes.values()))
        return sorted(results, key=lambda s: s.node_id)

    @router.post("/api/kv/nodes/{node_id}/save", response_model=KvSlotActionResponse)
    async def save_node_kv(node_id: str, req: KvSlotSaveRequest) -> KvSlotActionResponse:
        node = _require_node(node_id)
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(20.0, connect=3.0),
                verify=cluster.httpx_verify,
            ) as client:
                r = await client.post(
                    f"{node.agent_url}/kv/save",
                    json=req.model_dump(),
                    auth=cluster.agent_auth(),
                )
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=f"Agent unreachable: {exc}") from exc
        if r.status_code >= 400:
            raise HTTPException(status_code=r.status_code, detail=r.text[:400])
        return KvSlotActionResponse.model_validate(r.json())

    @router.post("/api/kv/nodes/{node_id}/restore", response_model=KvSlotActionResponse)
    async def restore_node_kv(node_id: str, req: KvSlotRestoreRequest) -> KvSlotActionResponse:
        node = _require_node(node_id)
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(20.0, connect=3.0),
                verify=cluster.httpx_verify,
            ) as client:
                r = await client.post(
                    f"{node.agent_url}/kv/restore",
                    json=req.model_dump(),
                    auth=cluster.agent_auth(),
                )
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=f"Agent unreachable: {exc}") from exc
        if r.status_code >= 400:
            raise HTTPException(status_code=r.status_code, detail=r.text[:400])
        return KvSlotActionResponse.model_validate(r.json())

    @router.post("/api/kv/nodes/{node_id}/fork", response_model=KvSlotActionResponse)
    async def fork_node_kv(node_id: str, req: KvSlotForkRequest) -> KvSlotActionResponse:
        node = _require_node(node_id)
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(20.0, connect=3.0),
                verify=cluster.httpx_verify,
            ) as client:
                r = await client.post(
                    f"{node.agent_url}/kv/fork",
                    json=req.model_dump(),
                    auth=cluster.agent_auth(),
                )
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=f"Agent unreachable: {exc}") from exc
        if r.status_code >= 400:
            raise HTTPException(status_code=r.status_code, detail=r.text[:400])
        return KvSlotActionResponse.model_validate(r.json())

    @router.delete("/api/kv/nodes/{node_id}/entries/{key}", response_model=KvSlotActionResponse)
    async def delete_node_kv_entry(node_id: str, key: str) -> KvSlotActionResponse:
        node = _require_node(node_id)
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(10.0, connect=3.0),
                verify=cluster.httpx_verify,
            ) as client:
                r = await client.delete(
                    f"{node.agent_url}/kv/entries/{key}",
                    auth=cluster.agent_auth(),
                )
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=f"Agent unreachable: {exc}") from exc
        if r.status_code >= 400:
            raise HTTPException(status_code=r.status_code, detail=r.text[:400])
        return KvSlotActionResponse.model_validate(r.json())

    @router.post("/api/kv/nodes/{node_id}/clear", response_model=KvSlotActionResponse)
    async def clear_node_kv(node_id: str) -> KvSlotActionResponse:
        node = _require_node(node_id)
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(15.0, connect=3.0),
                verify=cluster.httpx_verify,
            ) as client:
                r = await client.post(
                    f"{node.agent_url}/kv/clear",
                    json={},
                    auth=cluster.agent_auth(),
                )
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=f"Agent unreachable: {exc}") from exc
        if r.status_code >= 400:
            raise HTTPException(status_code=r.status_code, detail=r.text[:400])
        return KvSlotActionResponse.model_validate(r.json())

    return router
