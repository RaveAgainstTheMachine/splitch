"""REST API routes for Splitch persistent long-term memory (`/api/memories`)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING

from fastapi import APIRouter, HTTPException
from fastapi.responses import PlainTextResponse

from backend.router.memory_store import MemoryStore, compute_embedding
from backend.shared.models import (
    MemoryCreateRequest,
    MemoryRecord,
    MemorySearchResponse,
    MemoryUpdateRequest,
)

if TYPE_CHECKING:
    from backend.router.telemetry import ClusterState


def build_memory_router(
    data_dir: Path,
    *,
    store: MemoryStore | None = None,
    cluster: ClusterState | None = None,
) -> APIRouter:
    """Build `/api/memories` CRUD + hybrid FTS5/vector search + Markdown export router."""
    router = APIRouter(prefix="/api", tags=["memory"])
    mem_store = store or MemoryStore(data_dir / "chats.db")

    @router.get("/memories", response_model=MemorySearchResponse)
    async def list_or_search_memories(
        scope: str | None = None,
        kind: str | None = None,
        q: str = "",
        stale_only: bool = False,
        limit: int = 100,
    ) -> MemorySearchResponse:
        query = q.strip()
        if query and not stale_only:
            scopes = [scope] if scope else None
            emb = await compute_embedding(cluster, query)
            scored = await asyncio.to_thread(
                mem_store.hybrid_search,
                query,
                query_vec=(emb[1] if emb else None),
                scopes=scopes,
                limit=limit,
            )
            items = [m for m, _score in scored]
            if kind:
                items = [m for m in items if m.kind == kind]
            return MemorySearchResponse(query=query, items=items)
        items = await asyncio.to_thread(
            mem_store.list_memories,
            scope=scope,
            kind=kind,
            stale_only=stale_only,
            limit=limit,
        )
        return MemorySearchResponse(query="", items=items)

    @router.post("/memories", response_model=MemoryRecord)
    async def create_memory(req: MemoryCreateRequest) -> MemoryRecord:
        try:
            emb = await compute_embedding(cluster, req.content)
            rec, _merged = await asyncio.to_thread(
                mem_store.add_or_merge_memory, req, embedding=emb
            )
            return rec
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.patch("/memories/{memory_id}", response_model=MemoryRecord)
    async def patch_memory(memory_id: str, patch: MemoryUpdateRequest) -> MemoryRecord:
        try:
            updated = await asyncio.to_thread(mem_store.update_memory, memory_id, patch)
            if updated and patch.content is not None:
                emb = await compute_embedding(cluster, updated.content)
                if emb is not None:
                    await asyncio.to_thread(mem_store.upsert_embedding, updated.id, emb[0], emb[1])
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not updated:
            raise HTTPException(status_code=404, detail="Memory not found")
        return updated

    @router.delete("/memories/stale")
    async def purge_stale_memories(scope: str | None = None) -> dict:
        deleted_count = await asyncio.to_thread(
            mem_store.delete_stale_memories, scope=scope
        )
        return {"ok": True, "deleted_count": deleted_count}

    @router.delete("/memories/{memory_id}")
    async def delete_memory(memory_id: str) -> dict:
        deleted = await asyncio.to_thread(mem_store.delete_memory, memory_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Memory not found")
        return {"ok": True, "deleted": memory_id}

    @router.get("/memories/export", response_class=PlainTextResponse)
    @router.post("/memories/export-markdown", response_class=PlainTextResponse)
    async def export_memories(scope: str | None = None) -> PlainTextResponse:
        md = await asyncio.to_thread(mem_store.export_markdown, scope=scope)
        return PlainTextResponse(
            content=md,
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="splitch-memories.md"'},
        )

    return router
