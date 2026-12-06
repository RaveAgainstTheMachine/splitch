"""REST API routes for Splitch persistent long-term memory (`/api/memories`)."""

from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import PlainTextResponse

from backend.router.memory_store import MemoryStore
from backend.shared.models import (
    MemoryCreateRequest,
    MemoryRecord,
    MemorySearchResponse,
    MemoryUpdateRequest,
)


def build_memory_router(data_dir: Path, *, store: MemoryStore | None = None) -> APIRouter:
    """Build `/api/memories` CRUD + FTS5 search + Markdown export router."""
    router = APIRouter(prefix="/api", tags=["memory"])
    mem_store = store or MemoryStore(data_dir / "chats.db")

    @router.get("/memories", response_model=MemorySearchResponse)
    async def list_or_search_memories(
        scope: str | None = None,
        kind: str | None = None,
        q: str = "",
        limit: int = 100,
    ) -> MemorySearchResponse:
        query = q.strip()
        if query:
            scopes = [scope] if scope else None
            items = await asyncio.to_thread(
                mem_store.search_fts, query, scopes=scopes, limit=limit
            )
            if kind:
                items = [m for m in items if m.kind == kind]
            return MemorySearchResponse(query=query, items=items)
        items = await asyncio.to_thread(
            mem_store.list_memories, scope=scope, kind=kind, limit=limit
        )
        return MemorySearchResponse(query="", items=items)

    @router.post("/memories", response_model=MemoryRecord)
    async def create_memory(req: MemoryCreateRequest) -> MemoryRecord:
        try:
            return await asyncio.to_thread(mem_store.add_memory, req)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.patch("/memories/{memory_id}", response_model=MemoryRecord)
    async def patch_memory(memory_id: str, patch: MemoryUpdateRequest) -> MemoryRecord:
        try:
            updated = await asyncio.to_thread(mem_store.update_memory, memory_id, patch)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not updated:
            raise HTTPException(status_code=404, detail="Memory not found")
        return updated

    @router.delete("/memories/{memory_id}")
    async def delete_memory(memory_id: str) -> dict:
        deleted = await asyncio.to_thread(mem_store.delete_memory, memory_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Memory not found")
        return {"ok": True, "deleted": memory_id}

    @router.get("/memories/export", response_class=PlainTextResponse)
    async def export_memories(scope: str | None = None) -> PlainTextResponse:
        md = await asyncio.to_thread(mem_store.export_markdown, scope=scope)
        return PlainTextResponse(
            content=md,
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="splitch-memories.md"'},
        )

    return router
