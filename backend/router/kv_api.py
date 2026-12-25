"""
Router control-plane endpoints for Tiered KV-Prefix Paging (`/api/kv/*`).
"""

from __future__ import annotations

import asyncio
import hashlib
import time

import httpx
from fastapi import APIRouter, HTTPException

from backend.router.telemetry import ClusterState
from backend.shared.models import (
    KvMigrateRequest,
    KvMigrateResponse,
    KvSlotActionResponse,
    KvSlotForkRequest,
    KvSlotRestoreRequest,
    KvSlotSaveRequest,
    NodeKvCacheStatus,
)


async def migrate_kv_snapshot(
    cluster: ClusterState,
    *,
    source_node_id: str,
    target_node_id: str,
    key: str,
    target_key: str = "",
    model: str = "",
    timeout_s: float = 20.0,
) -> KvMigrateResponse:
    """
    Safely migrate a `.kv` snapshot from `source_node_id` to `target_node_id`.
    Fails closed when engine build, context length, or target model availability do not match.
    """
    t0 = time.perf_counter()
    eff_target_key = (target_key or key).strip()

    def _fail(detail: str) -> KvMigrateResponse:
        return KvMigrateResponse(
            ok=False,
            source_node_id=source_node_id,
            target_node_id=target_node_id,
            key=key,
            target_key=eff_target_key,
            model=model,
            elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            detail=detail,
        )

    if source_node_id == target_node_id:
        return _fail("Source and target nodes must be different")
    src = cluster.nodes.get(source_node_id)
    dst = cluster.nodes.get(target_node_id)
    if src is None or not src.online or src.telemetry is None:
        return _fail(f"Source node '{source_node_id}' is offline or unknown")
    if dst is None or not dst.online or dst.telemetry is None:
        return _fail(f"Target node '{target_node_id}' is offline or unknown")
    if src.telemetry.engine != "llama-server" or dst.telemetry.engine != "llama-server":
        return _fail("Cross-node KV migration requires llama-server on both source and target nodes")

    src_build = (src.telemetry.engine_build or "").strip()
    dst_build = (dst.telemetry.engine_build or "").strip()
    if not src_build or not dst_build:
        return _fail(
            f"Missing engine build metadata: source='{src_build or 'missing'}', "
            f"target='{dst_build or 'missing'}'"
        )
    if src_build != dst_build:
        return _fail(f"Engine build mismatch: source '{src_build}' != target '{dst_build}'")

    src_ctx = int(src.telemetry.context_length or 0)
    dst_ctx = int(dst.telemetry.context_length or 0)
    if src_ctx <= 0 or dst_ctx <= 0:
        return _fail(
            f"Missing context length metadata: source={src_ctx}, target={dst_ctx}"
        )
    if src_ctx != dst_ctx:
        return _fail(f"Context length mismatch: source {src_ctx} != target {dst_ctx}")

    if model and dst.telemetry.models and not any(m.id == model for m in dst.telemetry.models):
        return _fail(f"Model '{model}' is not available on target node '{target_node_id}'")

    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_s, connect=3.0),
            verify=cluster.httpx_verify,
        ) as client:
            r_get = await client.get(
                f"{src.agent_url}/kv/entries/{key}/blob",
                auth=cluster.agent_auth(),
            )
            if r_get.status_code >= 400:
                return _fail(f"Source export failed (HTTP {r_get.status_code}): {r_get.text[:240]}")

            blob_model = (r_get.headers.get("x-splitch-kv-model") or model).strip()
            if not blob_model:
                return _fail("Missing KV snapshot model metadata")
            if dst.telemetry.models and not any(m.id == blob_model for m in dst.telemetry.models):
                return _fail(
                    f"Model '{blob_model}' is not available on target node '{target_node_id}'"
                )

            export_sha = (r_get.headers.get("x-splitch-kv-sha256") or "").strip().lower()
            if len(export_sha) != 64 or any(c not in "0123456789abcdef" for c in export_sha):
                return _fail("Missing or invalid SHA-256 header from source KV export")
            actual_sha = hashlib.sha256(r_get.content).hexdigest()
            if actual_sha != export_sha:
                return _fail("KV snapshot SHA-256 mismatch during router relay")

            export_build = (r_get.headers.get("x-splitch-kv-build") or "").strip()
            if not export_build:
                return _fail("Missing engine build metadata from source KV export")

            try:
                export_ctx = int((r_get.headers.get("x-splitch-kv-context") or "").strip())
            except ValueError:
                export_ctx = 0
            if export_ctx <= 0:
                return _fail("Missing context length metadata from source KV export")

            import_headers = {
                "X-Splitch-KV-Key": eff_target_key,
                "X-Splitch-KV-Model": blob_model,
                "X-Splitch-KV-Kind": r_get.headers.get("x-splitch-kv-kind", ""),
                "X-Splitch-KV-Tokens": r_get.headers.get("x-splitch-kv-tokens", "0"),
                "X-Splitch-KV-Prefix-Hash": r_get.headers.get("x-splitch-kv-prefix-hash", ""),
                "X-Splitch-KV-Build": export_build,
                "X-Splitch-KV-Context": str(export_ctx),
                "X-Splitch-KV-Sha256": export_sha,
            }
            r_put = await client.post(
                f"{dst.agent_url}/kv/import",
                content=r_get.content,
                headers=import_headers,
                auth=cluster.agent_auth(),
            )
            if r_put.status_code >= 400:
                return _fail(f"Target import failed (HTTP {r_put.status_code}): {r_put.text[:240]}")
            res_body = KvSlotActionResponse.model_validate(r_put.json())
    except (httpx.HTTPError, ValueError) as exc:
        return _fail(f"Migration transport error: {exc}")

    if not res_body.ok:
        return _fail(res_body.detail or "Target agent rejected KV import")

    if eff_target_key not in dst.telemetry.kv_cache_keys:
        dst.telemetry.kv_cache_keys.append(eff_target_key)

    return KvMigrateResponse(
        ok=True,
        source_node_id=source_node_id,
        target_node_id=target_node_id,
        key=key,
        target_key=eff_target_key,
        model=res_body.model or model,
        size_bytes=res_body.size_bytes,
        n_tokens=res_body.n_tokens,
        elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2),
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

    @router.post("/api/kv/migrate", response_model=KvMigrateResponse)
    async def migrate_node_kv(req: KvMigrateRequest) -> KvMigrateResponse:
        _require_node(req.source_node_id)
        _require_node(req.target_node_id)
        return await migrate_kv_snapshot(
            cluster,
            source_node_id=req.source_node_id,
            target_node_id=req.target_node_id,
            key=req.key,
            target_key=req.target_key,
            model=req.model,
        )

    return router
