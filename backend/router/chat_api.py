"""
Splitch Agent Chat Backend:
- SQLite WAL persistence (off-thread via asyncio.to_thread, zero event-loop blocking)
- Native OpenAI streaming (tokens + reasoning_content + native tool_calls)
- Routes every turn through Splitch's real resolve_route() policy + Gaming Mode failover
- Workspace-sandboxed tool execution via target node's splitch-agent + HITL approval gates
- Injects selected Skills (SKILL.md) and live MCP server tools
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import secrets
import time
import uuid
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, HTTPException
from fastapi.responses import PlainTextResponse, StreamingResponse

from backend.router.chat_context import (
    MEMORY_TOOL_NAMES,
    build_rules_audit,
    execute_discovery_tool,
    execute_memory_tool,
    fetch_workspace_rules_text,
    load_chat_rules,
    load_scopes,
    norm_ws_key,
    prepare_chat_turn,
    run_compaction,
    save_chat_rules,
    save_scopes,
)
from backend.router.chat_context import (
    adjust_reasoning_effort_on_error as _adjust_reasoning_effort_on_error,
)
from backend.router.chat_context import (
    matches_cmd_prefix_or_pattern as _matches_cmd_prefix_or_pattern,  # noqa: F401
)
from backend.router.chat_context import (
    requires_tool_approval as _requires_tool_approval,
)
from backend.router.chat_context import (
    sse_event as _sse,
)
from backend.router.chat_mcp import (
    call_mcp_tool as _call_mcp_tool,
)
from backend.router.chat_mcp import (
    resolve_exec_node,
)
from backend.router.chat_store import APPROVAL_REQUIRED_TOOLS, ChatStore
from backend.router.media_api import MediaService
from backend.router.memory_distiller import MemoryDistillScheduler
from backend.router.memory_store import MemoryStore
from backend.router.policy import estimate_node_model_vram_mb, resolve_route
from backend.router.swarm import SwarmManager
from backend.router.telemetry import ClusterState
from backend.router.web_search import execute_web_fetch, execute_web_search
from backend.shared.models import (
    AgentStepItem,
    ApprovalDecision,
    ArtifactApproveRequest,
    ArtifactCommentRequest,
    ArtifactRecord,
    ArtifactUpdateRequest,
    ArtifactVersionRecord,
    ChatMessageRecord,
    ChatRulesConfig,
    ChatSendRequest,
    CompactResponse,
    ConversationBulkRequest,
    ConversationBulkResponse,
    ConversationCreate,
    ConversationSummary,
    ConversationUpdate,
    MediaGenerateRequest,
    MemoryCreateRequest,
    RulesAuditSnapshot,
    ScopedExtensionsConfig,
    ScopeRule,
    SwarmAgentRecord,
    SwarmAgentSteerRequest,
    SwarmBoardPost,
    SwarmBoardPostCreate,
    SwarmRunRecord,
    SwarmWorkerMessage,
    SwarmWorktreeSummaryItem,
    SwarmWorktreeSummaryResponse,
    TraceEntry,
    WorkspaceScopeUpdate,
    WorktreeActionResponse,
    WorktreeDiffResponse,
)
from backend.shared.secrets import sign_tool_approval_ed25519
from backend.shared.security import sign_tool_approval
from backend.shared.tasks import spawn_bg


def build_chat_router(
    cluster: ClusterState,
    data_dir: Path,
    skills_dir: Path,
    media_service: MediaService | None = None,
    memory_store: MemoryStore | None = None,
) -> APIRouter:
    router = APIRouter(prefix="/api/chat", tags=["chat"])
    store = ChatStore(data_dir / "chats.db")
    mem_store = memory_store or MemoryStore(data_dir / "chats.db")
    distill_scheduler = MemoryDistillScheduler()
    scopes_file = data_dir / "workspace_scopes.json"
    pending_approvals: dict[str, asyncio.Future[bool]] = {}
    swarm_mgr = SwarmManager(
        cluster,
        store,
        pending_approvals,
        _requires_tool_approval,
        _adjust_reasoning_effort_on_error,
        _call_mcp_tool,
    )

    @router.get("/scopes", response_model=ScopedExtensionsConfig)
    async def get_scopes() -> ScopedExtensionsConfig:
        return await asyncio.to_thread(load_scopes, scopes_file)

    @router.get("/rules", response_model=ChatRulesConfig)
    async def get_chat_rules() -> ChatRulesConfig:
        return await asyncio.to_thread(load_chat_rules, data_dir)

    @router.put("/rules", response_model=ChatRulesConfig)
    async def put_chat_rules(cfg: ChatRulesConfig) -> ChatRulesConfig:
        return await asyncio.to_thread(save_chat_rules, data_dir, cfg)

    @router.get("/rules/audit", response_model=RulesAuditSnapshot)
    async def get_chat_rules_audit(
        conv_id: str = "",
        workspace_subpath: str = "",
        agent_mode: str = "build",
        tools_enabled: bool = True,
        auto_approve: bool = False,
    ) -> RulesAuditSnapshot:
        rules_cfg = await asyncio.to_thread(load_chat_rules, data_dir)
        conv_obj = await asyncio.to_thread(store.get_conversation, conv_id) if conv_id else None
        subpath = conv_obj.workspace_subpath if conv_obj is not None else workspace_subpath
        mode = conv_obj.agent_mode if conv_obj is not None else agent_mode
        t_en = conv_obj.tools_enabled if conv_obj is not None else tools_enabled
        auto_ap = conv_obj.auto_approve if conv_obj is not None else auto_approve
        sys_p = conv_obj.system_prompt if conv_obj is not None else ""
        target_node = resolve_exec_node(
            cluster, conv_obj.exec_node if conv_obj is not None else ""
        )
        ws_label, ws_text = await fetch_workspace_rules_text(cluster, target_node, subpath)
        return build_rules_audit(
            rules_cfg=rules_cfg,
            system_prompt=sys_p,
            workspace_rules_label=ws_label,
            workspace_rules_text=ws_text,
            cluster=cluster,
            exec_node=target_node,
            agent_mode=mode,
            tools_enabled=t_en,
            auto_approve=auto_ap,
        )

    @router.put("/scopes/global", response_model=ScopedExtensionsConfig)
    async def update_global_scope(rule: ScopeRule) -> ScopedExtensionsConfig:
        def _upd() -> ScopedExtensionsConfig:
            cfg = load_scopes(scopes_file)
            cfg.global_scope = ScopeRule(
                skills=list(dict.fromkeys(rule.skills)),
                mcps=list(dict.fromkeys(rule.mcps)),
            )
            return save_scopes(data_dir, scopes_file, cfg)

        return await asyncio.to_thread(_upd)

    @router.put("/scopes/workspace", response_model=ScopedExtensionsConfig)
    async def update_workspace_scope(req: WorkspaceScopeUpdate) -> ScopedExtensionsConfig:
        def _upd() -> ScopedExtensionsConfig:
            cfg = load_scopes(scopes_file)
            key = norm_ws_key(req.workspace)
            skills = list(dict.fromkeys(req.skills))
            mcps = list(dict.fromkeys(req.mcps))
            if not skills and not mcps:
                cfg.workspaces.pop(key, None)
            else:
                cfg.workspaces[key] = ScopeRule(skills=skills, mcps=mcps)
            return save_scopes(data_dir, scopes_file, cfg)

        return await asyncio.to_thread(_upd)

    @router.get("/conversations", response_model=list[ConversationSummary])
    async def list_conversations() -> list[ConversationSummary]:
        return await asyncio.to_thread(store.list_conversations)

    @router.post("/conversations", response_model=ConversationSummary)
    async def create_conversation(req: ConversationCreate) -> ConversationSummary:
        if req.swarm_enabled is None:
            req = req.model_copy(update={"swarm_enabled": len(cluster.nodes) > 1})
        return await asyncio.to_thread(store.create_conversation, req)

    @router.get("/conversations/{conv_id}/swarms", response_model=list[SwarmRunRecord])
    async def list_conversation_swarms(conv_id: str) -> list[SwarmRunRecord]:
        return await asyncio.to_thread(store.list_swarm_runs, conv_id)

    @router.get("/swarms/agents/{agent_id}/messages", response_model=list[SwarmWorkerMessage])
    async def list_swarm_agent_messages(agent_id: str) -> list[SwarmWorkerMessage]:
        return await asyncio.to_thread(store.list_swarm_agent_messages, agent_id)

    @router.post("/swarms/agents/{agent_id}/cancel")
    async def cancel_swarm_agent(agent_id: str) -> dict:
        rec = await swarm_mgr.cancel_agent(agent_id)
        if not rec:
            raise HTTPException(status_code=404, detail="Swarm agent not found")
        return {"ok": True, "agent": rec.model_dump()}

    @router.post("/swarm/{run_id}/agents/{agent_id}/message", response_model=SwarmAgentRecord)
    async def steer_swarm_agent(
        run_id: str, agent_id: str, req: SwarmAgentSteerRequest
    ) -> SwarmAgentRecord:
        text = req.content.strip()
        if not text:
            raise HTTPException(status_code=400, detail="Steering message cannot be empty")
        rec = await asyncio.to_thread(store.get_swarm_agent, agent_id)
        if rec is None or rec.run_id != run_id:
            raise HTTPException(status_code=404, detail="Swarm agent not found in run")
        updated = await swarm_mgr.steer_agent(agent_id, text)
        if updated is None:
            raise HTTPException(status_code=404, detail="Swarm agent not found")
        return updated

    @router.get("/swarm/{run_id}/board", response_model=list[SwarmBoardPost])
    async def list_swarm_board(
        run_id: str, since_id: str | None = None, kind: str | None = None
    ) -> list[SwarmBoardPost]:
        return await asyncio.to_thread(
            store.list_swarm_posts, run_id, since_id=since_id, kind=kind
        )

    @router.post("/swarm/{run_id}/board", response_model=SwarmBoardPost)
    async def post_swarm_board(run_id: str, req: SwarmBoardPostCreate) -> SwarmBoardPost:
        text = req.content.strip()
        if not text:
            raise HTTPException(status_code=400, detail="Board post cannot be empty")
        return await swarm_mgr.post_to_board(
            run_id=run_id,
            author_id="user",
            author_role="User",
            content=text,
            kind=req.kind,
            mentions=req.mentions,
        )

    @router.get("/swarm/{run_id}/worktrees", response_model=SwarmWorktreeSummaryResponse)
    async def list_swarm_worktrees(run_id: str) -> SwarmWorktreeSummaryResponse:
        agents = await asyncio.to_thread(store.list_swarm_agents, run_id)
        wt_agents = [a for a in agents if a.workspace_mode == "worktree"]
        if not wt_agents:
            return SwarmWorktreeSummaryResponse(run_id=run_id, items=[])
        conv = await asyncio.to_thread(store.get_conversation, wt_agents[0].conversation_id)
        base_subpath = conv.workspace_subpath if conv else ""
        items: list[SwarmWorktreeSummaryItem] = []
        path_counts: dict[str, int] = {}
        for ag in wt_agents:
            exec_node = swarm_mgr._resolve_exec_node(ag, conv) if conv else None
            if exec_node is None or not exec_node.online:
                continue
            try:
                r = await cluster.proxy_client.get(
                    f"{exec_node.agent_url}/workspace/worktree/diff",
                    params={"subpath": base_subpath, "agent_id": ag.id},
                    auth=cluster.agent_auth(),
                    timeout=10.0,
                )
                if r.status_code == 200:
                    d = WorktreeDiffResponse.model_validate(r.json())
                    for f in d.files:
                        path_counts[f.path] = path_counts.get(f.path, 0) + 1
                    items.append(
                        SwarmWorktreeSummaryItem(
                            agent_id=ag.id,
                            role=ag.role,
                            node_id=ag.node_id,
                            worktree_subpath=d.worktree_subpath or ag.worktree_subpath,
                            branch=d.branch,
                            files=d.files,
                            diff=d.diff,
                        )
                    )
            except (httpx.HTTPError, ValueError):
                continue
        for item in items:
            item.overlaps = [f.path for f in item.files if path_counts.get(f.path, 0) > 1]
        return SwarmWorktreeSummaryResponse(run_id=run_id, items=items)

    @router.post("/swarm/{run_id}/worktrees/{agent_id}/merge", response_model=WorktreeActionResponse)
    async def merge_swarm_worktree(
        run_id: str, agent_id: str, strategy: str = "squash"
    ) -> WorktreeActionResponse:
        ag = await asyncio.to_thread(store.get_swarm_agent, agent_id)
        if ag is None or ag.run_id != run_id:
            raise HTTPException(status_code=404, detail="Swarm agent not found in run")
        conv = await asyncio.to_thread(store.get_conversation, ag.conversation_id)
        if conv is None:
            raise HTTPException(status_code=404, detail="Conversation not found")
        exec_node = swarm_mgr._resolve_exec_node(ag, conv)
        if exec_node is None or not exec_node.online:
            raise HTTPException(status_code=503, detail="Execution node offline")
        strat = "ff" if strategy == "ff" else "squash"
        r = await cluster.proxy_client.post(
            f"{exec_node.agent_url}/workspace/worktree/merge",
            json={"subpath": conv.workspace_subpath, "agent_id": ag.id, "strategy": strat},
            auth=cluster.agent_auth(),
            timeout=15.0,
        )
        if r.status_code >= 400:
            raise HTTPException(status_code=r.status_code, detail=r.text[:300])
        return WorktreeActionResponse.model_validate(r.json())

    @router.delete("/swarm/{run_id}/worktrees/{agent_id}", response_model=WorktreeActionResponse)
    async def delete_swarm_worktree(run_id: str, agent_id: str) -> WorktreeActionResponse:
        ag = await asyncio.to_thread(store.get_swarm_agent, agent_id)
        if ag is None or ag.run_id != run_id:
            raise HTTPException(status_code=404, detail="Swarm agent not found in run")
        conv = await asyncio.to_thread(store.get_conversation, ag.conversation_id)
        if conv is None:
            raise HTTPException(status_code=404, detail="Conversation not found")
        exec_node = swarm_mgr._resolve_exec_node(ag, conv)
        if exec_node is None or not exec_node.online:
            raise HTTPException(status_code=503, detail="Execution node offline")
        r = await cluster.proxy_client.delete(
            f"{exec_node.agent_url}/workspace/worktree/{ag.id}",
            params={"subpath": conv.workspace_subpath},
            auth=cluster.agent_auth(),
            timeout=15.0,
        )
        if r.status_code >= 400:
            raise HTTPException(status_code=r.status_code, detail=r.text[:300])
        return WorktreeActionResponse.model_validate(r.json())

    @router.get("/conversations/{conv_id}/artifacts", response_model=list[ArtifactRecord])
    async def list_conversation_artifacts(conv_id: str) -> list[ArtifactRecord]:
        return await asyncio.to_thread(store.list_artifacts, conv_id)

    @router.get(
        "/conversations/{conv_id}/artifacts/{art_id}/versions",
        response_model=list[ArtifactVersionRecord],
    )
    async def list_conversation_artifact_versions(
        conv_id: str, art_id: str
    ) -> list[ArtifactVersionRecord]:
        art = await asyncio.to_thread(store.get_artifact, conv_id, art_id)
        if art is None:
            raise HTTPException(status_code=404, detail="Artifact not found")
        return await asyncio.to_thread(store.list_artifact_versions, conv_id, art_id)

    @router.patch(
        "/conversations/{conv_id}/artifacts/{art_id}",
        response_model=ArtifactRecord,
    )
    async def update_conversation_artifact(
        conv_id: str, art_id: str, req: ArtifactUpdateRequest
    ) -> ArtifactRecord:
        updated = await asyncio.to_thread(store.update_artifact, conv_id, art_id, req)
        if updated is None:
            raise HTTPException(status_code=404, detail="Artifact not found")
        return updated

    @router.delete("/conversations/{conv_id}/artifacts/{art_id}")
    async def delete_conversation_artifact(conv_id: str, art_id: str) -> dict:
        deleted = await asyncio.to_thread(store.delete_artifact, conv_id, art_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Artifact not found")
        return {"ok": True, "deleted": art_id}

    @router.get("/conversations/{conv_id}/artifacts/{art_id}/export", response_class=PlainTextResponse)
    async def export_conversation_artifact(conv_id: str, art_id: str) -> PlainTextResponse:
        art = await asyncio.to_thread(store.get_artifact, conv_id, art_id)
        if art is None:
            raise HTTPException(status_code=404, detail="Artifact not found")
        if art.kind == "html":
            return PlainTextResponse(
                content=art.content,
                media_type="text/html; charset=utf-8",
                headers={"Content-Disposition": f'attachment; filename="{art.slug}"'},
            )
        frontmatter = (
            f"---\n"
            f"title: {json.dumps(art.title)}\n"
            f"slug: {json.dumps(art.slug)}\n"
            f"kind: {art.kind}\n"
            f"status: {art.status}\n"
            f"version: {art.current_version}\n"
            f"---\n\n"
        )
        filename = art.slug if art.slug.endswith(".md") else f"{art.slug}.md"
        return PlainTextResponse(
            content=frontmatter + art.content,
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @router.post("/conversations/{conv_id}/artifacts/{art_id}/approve")
    async def approve_conversation_artifact(
        conv_id: str, art_id: str, req: ArtifactApproveRequest | None = None
    ) -> dict:
        art = await asyncio.to_thread(store.set_artifact_status, conv_id, art_id, "approved")
        if art is None:
            raise HTTPException(status_code=404, detail="Artifact not found")
        updated_conv = await asyncio.to_thread(
            store.update_conversation, conv_id, ConversationUpdate(agent_mode="build")
        )
        if updated_conv and updated_conv.swarm_enabled:
            runs = await asyncio.to_thread(store.list_swarm_runs, conv_id)
            if runs:
                await swarm_mgr.post_to_board(
                    run_id=runs[-1].id,
                    author_id="coordinator",
                    author_role="Coordinator",
                    kind="artifact",
                    content=f"Approved plan '{art.slug}' (v{art.current_version}):\n{art.content[:1200]}",
                )
        return {
            "ok": True,
            "execute": bool(req.execute) if req is not None else True,
            "artifact": art.model_dump(mode="json"),
            "conversation": updated_conv.model_dump(mode="json") if updated_conv else None,
        }

    @router.post("/conversations/{conv_id}/artifacts/{art_id}/comment")
    async def comment_conversation_artifact(
        conv_id: str, art_id: str, req: ArtifactCommentRequest
    ) -> dict:
        comment = req.comment.strip()
        if not comment:
            raise HTTPException(status_code=400, detail="Comment cannot be empty")
        art = await asyncio.to_thread(store.get_artifact, conv_id, art_id)
        if art is None:
            raise HTTPException(status_code=404, detail="Artifact not found")
        loc = f" ({req.line_range.strip()})" if req.line_range.strip() else ""
        prompt = (
            f"Feedback on artifact `{art.slug}` v{art.current_version}{loc}: {comment}\n"
            f"Please revise `{art.slug}` via `write_artifact(..., request_approval=True)`."
        )
        return {"ok": True, "artifact": art.model_dump(mode="json"), "prompt": prompt}

    @router.post("/conversations/bulk-delete", response_model=ConversationBulkResponse)
    async def bulk_delete_conversations(
        req: ConversationBulkRequest,
    ) -> ConversationBulkResponse:
        affected = await asyncio.to_thread(store.soft_delete_conversations, req.ids)
        return ConversationBulkResponse(ok=True, affected_count=len(affected), ids=affected)

    @router.post("/conversations/bulk-restore", response_model=ConversationBulkResponse)
    async def bulk_restore_conversations(
        req: ConversationBulkRequest,
    ) -> ConversationBulkResponse:
        affected = await asyncio.to_thread(store.restore_conversations, req.ids)
        return ConversationBulkResponse(ok=True, affected_count=len(affected), ids=affected)

    @router.post(
        "/conversations/bulk-permanent-delete", response_model=ConversationBulkResponse
    )
    async def bulk_permanent_delete_conversations(
        req: ConversationBulkRequest,
    ) -> ConversationBulkResponse:
        affected = await asyncio.to_thread(store.hard_delete_conversations, req.ids)
        return ConversationBulkResponse(ok=True, affected_count=len(affected), ids=affected)

    @router.patch("/conversations/{conv_id}", response_model=ConversationSummary)
    async def update_conversation(
        conv_id: str, patch: ConversationUpdate
    ) -> ConversationSummary:
        res = await asyncio.to_thread(store.update_conversation, conv_id, patch)
        if not res:
            raise HTTPException(status_code=404, detail="Conversation not found")
        return res

    @router.delete("/conversations/{conv_id}")
    async def delete_conversation(conv_id: str) -> dict:
        deleted = await asyncio.to_thread(store.soft_delete_conversation, conv_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Conversation not found")
        return {"ok": True, "trashed": conv_id}

    @router.get("/trash", response_model=list[ConversationSummary])
    async def list_trash() -> list[ConversationSummary]:
        return await asyncio.to_thread(store.list_trash)

    @router.post("/conversations/{conv_id}/restore", response_model=ConversationSummary)
    async def restore_conversation(conv_id: str) -> ConversationSummary:
        restored = await asyncio.to_thread(store.restore_conversation, conv_id)
        if not restored:
            raise HTTPException(status_code=404, detail="Conversation not found in trash")
        return restored

    @router.delete("/conversations/{conv_id}/permanent")
    async def permanent_delete_conversation(conv_id: str) -> dict:
        deleted = await asyncio.to_thread(store.hard_delete_conversation, conv_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Conversation not found")
        return {"ok": True, "deleted": conv_id}

    @router.delete("/trash")
    async def empty_trash() -> dict:
        count = await asyncio.to_thread(store.empty_trash)
        return {"ok": True, "deleted_count": count}

    @router.get("/conversations/{conv_id}/messages", response_model=list[ChatMessageRecord])
    async def get_messages(conv_id: str) -> list[ChatMessageRecord]:
        if not await asyncio.to_thread(store.get_conversation, conv_id):
            raise HTTPException(status_code=404, detail="Conversation not found")
        return await asyncio.to_thread(store.list_messages, conv_id)

    @router.delete("/messages/{message_id}")
    async def trim_message(message_id: str) -> dict:
        conv_id = await asyncio.to_thread(store.trim_from_message, message_id)
        if not conv_id:
            raise HTTPException(status_code=404, detail="Message not found")
        return {"ok": True, "conversation_id": conv_id}

    @router.post("/approvals/{approval_id}")
    async def resolve_approval(approval_id: str, decision: ApprovalDecision) -> dict:
        fut = pending_approvals.get(approval_id)
        if fut is None or fut.done():
            raise HTTPException(status_code=404, detail="Approval request expired or not found")
        fut.set_result(decision.approved)
        return {"ok": True, "approved": decision.approved}

    @router.post("/conversations/{conv_id}/compact", response_model=CompactResponse)
    async def compact_conversation(conv_id: str, keep_recent: int = 4) -> CompactResponse:
        conv = await asyncio.to_thread(store.get_conversation, conv_id)
        if not conv:
            raise HTTPException(status_code=404, detail="Conversation not found")
        return await run_compaction(
            cluster,
            store,
            conv,
            keep_recent=max(2, min(keep_recent, 12)),
            memory_store=mem_store,
        )

    @router.delete("/conversations/{conv_id}/compact", response_model=ConversationSummary)
    async def clear_conversation_compaction(conv_id: str) -> ConversationSummary:
        cleared = await asyncio.to_thread(store.clear_compaction, conv_id)
        if not cleared:
            raise HTTPException(status_code=404, detail="Conversation not found")
        return cleared

    @router.post("/conversations/{conv_id}/send")
    async def send_chat(conv_id: str, req: ChatSendRequest) -> StreamingResponse:
        conv = await asyncio.to_thread(store.get_conversation, conv_id)
        if not conv:
            raise HTTPException(status_code=404, detail="Conversation not found")

        user_msg = ChatMessageRecord(
            id=uuid.uuid4().hex[:12],
            conversation_id=conv_id,
            role="user",
            content=req.content,
            images=req.images,
            created_at=time.time(),
        )
        await asyncio.to_thread(store.add_message, user_msg)

        # Auto-title new conversations from first user message
        if conv.title == "New Chat" and req.content.strip():
            short_title = req.content.strip().splitlines()[0][:54]
            await asyncio.to_thread(
                store.update_conversation, conv_id, ConversationUpdate(title=short_title)
            )

        async def _event_stream() -> AsyncGenerator[bytes, None]:
            yield _sse("user_saved", user_msg.model_dump())

            stripped_req = req.content.strip()
            if stripped_req == "/remember" or stripped_req.startswith("/remember "):
                fact_raw = stripped_req[len("/remember"):].strip()
                scope = f"project:{norm_ws_key(conv.workspace_subpath)}"
                if fact_raw.lower().startswith("global "):
                    scope = "global"
                    fact_raw = fact_raw[7:].strip()
                if conv.memory_mode != "read_write":
                    reply_txt = f"Memory is currently `{conv.memory_mode}` for this conversation."
                elif not fact_raw:
                    reply_txt = "Usage: `/remember <fact>` (or `/remember global <fact>`)."
                else:
                    try:
                        rec = await asyncio.to_thread(
                            mem_store.add_memory,
                            MemoryCreateRequest(scope=scope, kind="core", content=fact_raw, importance=0.85),
                            source_conv_id=conv_id,
                        )
                        reply_txt = f"Remembered in `{rec.scope}` (`core`, id `{rec.id}`): {rec.content}"
                    except ValueError as exc:
                        reply_txt = f"Could not save memory: {exc}"
                asst_msg = ChatMessageRecord(
                    id=uuid.uuid4().hex[:12],
                    conversation_id=conv_id,
                    role="assistant",
                    content=reply_txt,
                    meta={"memory_shortcut": True},
                    created_at=time.time(),
                )
                await asyncio.to_thread(store.add_message, asst_msg)
                yield _sse("token", {"text": reply_txt})
                yield _sse("done", {"message": asst_msg.model_dump()})
                return

            prep_events, turn = await prepare_chat_turn(
                conv=conv,
                cluster=cluster,
                store=store,
                data_dir=data_dir,
                skills_dir=skills_dir,
                scopes_file=scopes_file,
                media_service=media_service,
                memory_store=mem_store,
                user_prompt=req.content,
                mentions=req.mentions,
                invoke_skills=req.invoke_skills,
            )
            for pkt in prep_events:
                yield pkt
            active_conv = turn.active_conv
            eff_skills = turn.eff_skills
            mcp_map = turn.mcp_map
            mcp_tools_only = turn.mcp_tools_only
            tools_payload = turn.tools_payload
            openai_msgs = turn.openai_msgs
            turn_rules_audit = turn.rules_audit

            active_swarm_run: SwarmRunRecord | None = None

            def _drain_swarm(run_id: str) -> list[bytes]:
                q = swarm_mgr.get_queue(run_id)
                out: list[bytes] = []
                while not q.empty():
                    ev, pl = q.get_nowait()
                    out.append(_sse(ev, pl))
                return out

            max_rounds = max(1, min(32, int(cluster.config.router.max_agent_steps)))
            exec_node = resolve_exec_node(cluster, active_conv.exec_node)

            # Sticky auto-routing: avoid downgrading to `fast` mid-conversation on short
            # follow-ups ("Continue", "enabled") once a session has escalated to `heavy`.
            effective_requested_model = conv.model
            if conv.model.strip() in ("auto", "splitch/auto", "") and "heavy" in cluster.aliases:
                heavy_alias = cluster.aliases["heavy"]
                prior_msgs = await asyncio.to_thread(store.list_messages, conv_id)
                prior_used_heavy = bool(active_conv.compacted_summary.strip()) or any(
                    m.role == "assistant"
                    and isinstance(m.meta, dict)
                    and (
                        m.meta.get("resolved_model") == heavy_alias.primary_model
                        or m.meta.get("resolved_alias") == "heavy"
                    )
                    for m in prior_msgs[-12:]
                )
                if prior_used_heavy:
                    effective_requested_model = "heavy"

            seen_tool_calls: dict[str, int] = {}
            seen_file_memories: set[str] = set()
            consecutive_loop_guards = 0
            disable_tools_next_round = False
            turn_read_local = False
            blocked_count = 0
            verified_edits = 0

            try:
                for _round in range(max_rounds):
                    req_body: dict[str, Any] = {
                        "model": conv.model,
                        "messages": openai_msgs,
                        "stream": True,
                        "stream_options": {"include_usage": True},
                    }
                    if req.temperature is not None:
                        req_body["temperature"] = req.temperature
                    if req.top_p is not None:
                        req_body["top_p"] = req.top_p
                    if req.top_k is not None:
                        req_body["top_k"] = req.top_k
                    if req.min_p is not None:
                        req_body["min_p"] = req.min_p
                    if req.repeat_penalty is not None:
                        req_body["repeat_penalty"] = req.repeat_penalty
                    if req.max_tokens is not None:
                        req_body["max_tokens"] = req.max_tokens
                    if req.seed is not None:
                        req_body["seed"] = req.seed
                    if req.stop:
                        req_body["stop"] = req.stop
                    if req.reasoning_effort is not None:
                        req_body["reasoning_effort"] = (
                            "none" if req.reasoning_effort == "off" else req.reasoning_effort
                        )
                    if req.enable_thinking is not None:
                        req_body["chat_template_kwargs"] = {"enable_thinking": req.enable_thinking}
                    if tools_payload and not disable_tools_next_round:
                        req_body["tools"] = tools_payload

                    exclude_nodes: set[str] = set()
                    max_failovers = max(2, len(cluster.nodes) + 1)
                    upstream_ok = False
                    compacted_on_overflow = False
                    last_err_msg = ""

                    for _failover_idx in range(max_failovers):
                        decision, skip_reasons = resolve_route(
                            endpoint="/v1/chat/completions",
                            requested_model=effective_requested_model,
                            body=req_body,
                            nodes=cluster.nodes,
                            aliases=cluster.aliases,
                            control=cluster.control,
                            guards=cluster.config.guards,
                            heavy_char_threshold=cluster.config.router.auto_heavy_char_threshold,
                            exclude_nodes=exclude_nodes or None,
                            reserved_vram_mb=cluster.reserved_vram_mb,
                            active_model_slots=cluster.active_model_slots,
                        )
                        if decision is None:
                            if last_err_msg:
                                yield _sse("error", {"message": last_err_msg})
                            else:
                                yield _sse(
                                    "error",
                                    {"message": f"No eligible Splitch node available: {skip_reasons}"},
                                )
                            return

                        req_body["model"] = decision.target_model
                        is_llama_primary = (
                            decision.node.telemetry is not None
                            and decision.node.telemetry.engine == "llama-server"
                            and not decision.use_strata_proxy
                        )
                        kv_restored_info: dict[str, Any] | None = None
                        if is_llama_primary and _round == 0:
                            req_body["cache_prompt"] = True
                            req_body["id_slot"] = 0
                            kv_map: dict[str, tuple[str, str]] = getattr(
                                cluster, "_last_kv_conv_by_node", None
                            ) or {}
                            cluster._last_kv_conv_by_node = kv_map
                            prev_entry = kv_map.get(decision.node.node_id)
                            if (
                                prev_entry is not None
                                and prev_entry[0] != conv_id
                                and prev_entry[1] == decision.target_model
                            ):
                                with contextlib.suppress(httpx.HTTPError, OSError):
                                    await cluster.proxy_client.post(
                                        f"{decision.node.agent_url}/kv/save",
                                        json={
                                            "key": f"conv_{prev_entry[0]}",
                                            "model": prev_entry[1],
                                            "slot_id": 0,
                                        },
                                        auth=cluster.agent_auth(),
                                        timeout=8.0,
                                    )
                            if prev_entry is None or prev_entry[0] != conv_id:
                                known_keys = set(decision.node.telemetry.kv_cache_keys or ())
                                safe_slug = (
                                    "".join(
                                        c if c.isalnum() or c in "._-" else "_"
                                        for c in decision.target_model
                                    ).strip("._")[:64]
                                    or "default"
                                )
                                for cand_key in (
                                    f"conv_{conv_id}",
                                    f"evict_{safe_slug}_slot0",
                                ):
                                    if cand_key not in known_keys:
                                        continue
                                    with contextlib.suppress(httpx.HTTPError, OSError, ValueError):
                                        r_kv = await cluster.proxy_client.post(
                                            f"{decision.node.agent_url}/kv/restore",
                                            json={
                                                "key": cand_key,
                                                "model": decision.target_model,
                                                "slot_id": 0,
                                            },
                                            auth=cluster.agent_auth(),
                                            timeout=10.0,
                                        )
                                        if r_kv.status_code == 200:
                                            kv_body = r_kv.json()
                                            if kv_body.get("ok"):
                                                kv_restored_info = {
                                                    "restored": True,
                                                    "key": cand_key,
                                                    "n_tokens": kv_body.get("n_tokens", 0),
                                                    "elapsed_ms": kv_body.get("elapsed_ms", 0.0),
                                                }
                                                break
                            kv_map[decision.node.node_id] = (conv_id, decision.target_model)

                        meta_payload: dict[str, Any] = {
                            "node": decision.node.node_id,
                            "model": decision.target_model,
                            "fallback_reason": decision.fallback_reason,
                            "round": _round + 1,
                            "max_rounds": max_rounds,
                        }
                        if kv_restored_info:
                            meta_payload["kv_cache"] = kv_restored_info
                        meta_payload["rules_audit"] = turn_rules_audit.model_copy(
                            update={
                                "blocked_count": blocked_count,
                                "verified_edits": verified_edits,
                            }
                        ).model_dump()
                        yield _sse("meta", meta_payload)

                        started = time.perf_counter()
                        ttft_ms: float | None = None
                        content_buf: list[str] = []
                        reasoning_buf: list[str] = []
                        tool_calls_acc: dict[int, dict[str, Any]] = {}
                        approx_tokens = 0
                        prompt_tokens_real: int | None = None
                        completion_tokens_real: int | None = None
                        total_tokens_real: int | None = None
                        status_code = 200
                        retry_next_node = False

                        cluster.acquire_gpu_slot(
                            decision.node,
                            decision.target_model,
                            estimate_node_model_vram_mb(decision.node, decision.target_model),
                        )
                        try:
                            for attempt in range(2):
                                target_url, upstream_auth = cluster.resolve_upstream_target(
                                    decision, "/v1/chat/completions"
                                )
                                async with cluster.proxy_client.stream(
                                    "POST",
                                    target_url,
                                    json=req_body,
                                    auth=upstream_auth,
                                ) as upstream:
                                    status_code = upstream.status_code
                                    if status_code >= 400:
                                        err_body = (await upstream.aread()).decode(
                                            "utf-8", errors="replace"
                                        )[:400]
                                        if attempt == 0:
                                            retry_body = _adjust_reasoning_effort_on_error(
                                                req_body, err_body
                                            )
                                            if retry_body is not None:
                                                req_body = retry_body
                                                continue
                                        err_low = err_body.lower()
                                        if (
                                            status_code == 400
                                            and active_conv.auto_compact
                                            and not compacted_on_overflow
                                            and (
                                                "exceed_context_size_error" in err_low
                                                or "exceeds the available context size" in err_low
                                            )
                                        ):
                                            compacted_on_overflow = True
                                            try:
                                                c_res = await run_compaction(
                                                    cluster,
                                                    store,
                                                    active_conv,
                                                    keep_recent=6,
                                                    memory_store=mem_store,
                                                )
                                                if c_res.compacted:
                                                    refreshed = await asyncio.to_thread(
                                                        store.get_conversation, conv.id
                                                    )
                                                    if refreshed:
                                                        active_conv = refreshed
                                                    yield _sse("compacted", c_res.model_dump())
                                                    _, rebuilt_turn = await prepare_chat_turn(
                                                        conv=active_conv,
                                                        cluster=cluster,
                                                        store=store,
                                                        data_dir=data_dir,
                                                        skills_dir=skills_dir,
                                                        scopes_file=scopes_file,
                                                        media_service=media_service,
                                                        memory_store=mem_store,
                                                    )
                                                    openai_msgs = rebuilt_turn.openai_msgs
                                                    req_body["messages"] = openai_msgs
                                                    retry_next_node = True
                                                    break
                                            except HTTPException:
                                                pass
                                        last_err_msg = f"Upstream HTTP {status_code}: {err_body}"
                                        if status_code in (502, 503, 504):
                                            exclude_nodes.add(decision.node.node_id)
                                            retry_next_node = True
                                            break
                                        yield _sse("error", {"message": last_err_msg})
                                        return

                                    upstream_ok = True
                                    async for line in upstream.aiter_lines():
                                        if not line.startswith("data: "):
                                            continue
                                        raw_data = line[6:].strip()
                                        if not raw_data or raw_data == "[DONE]":
                                            continue
                                        try:
                                            chunk = json.loads(raw_data)
                                        except ValueError:
                                            continue

                                        usage = chunk.get("usage")
                                        if isinstance(usage, dict):
                                            if isinstance(usage.get("prompt_tokens"), int):
                                                prompt_tokens_real = usage["prompt_tokens"]
                                            if isinstance(usage.get("completion_tokens"), int):
                                                completion_tokens_real = usage["completion_tokens"]
                                            if isinstance(usage.get("total_tokens"), int):
                                                total_tokens_real = usage["total_tokens"]

                                        choices = chunk.get("choices") or []
                                        if not choices:
                                            continue
                                        delta = choices[0].get("delta") or {}

                                        rc = delta.get("reasoning_content")
                                        if rc:
                                            if ttft_ms is None:
                                                ttft_ms = round(
                                                    (time.perf_counter() - started) * 1000.0, 1
                                                )
                                            approx_tokens += 1
                                            reasoning_buf.append(rc)
                                            yield _sse("reasoning", {"text": rc})

                                        txt = delta.get("content")
                                        if txt:
                                            if ttft_ms is None:
                                                ttft_ms = round(
                                                    (time.perf_counter() - started) * 1000.0, 1
                                                )
                                            approx_tokens += 1
                                            content_buf.append(txt)
                                            yield _sse("token", {"text": txt})

                                        for tc in delta.get("tool_calls") or []:
                                            if not isinstance(tc, dict):
                                                continue
                                            idx = int(tc.get("index", 0))
                                            slot = tool_calls_acc.setdefault(
                                                idx,
                                                {
                                                    "id": tc.get("id")
                                                    or f"call_{uuid.uuid4().hex[:8]}",
                                                    "type": "function",
                                                    "function": {"name": "", "arguments": ""},
                                                },
                                            )
                                            if tc.get("id"):
                                                slot["id"] = tc["id"]
                                            fn = tc.get("function") or {}
                                            if fn.get("name"):
                                                slot["function"]["name"] += fn["name"]
                                            if fn.get("arguments"):
                                                slot["function"]["arguments"] += fn["arguments"]
                                    break
                        except httpx.HTTPError as exc:
                            if not upstream_ok:
                                last_err_msg = f"Stream error: {exc}"
                                exclude_nodes.add(decision.node.node_id)
                                retry_next_node = True
                            else:
                                yield _sse("error", {"message": f"Stream error: {exc}"})
                                return
                        finally:
                            decision.node.last_splitch_work_ts = time.time()
                            cluster.release_gpu_slot(decision.node, decision.target_model)

                        if upstream_ok or not retry_next_node:
                            break

                    if not upstream_ok:
                        yield _sse("error", {"message": last_err_msg or "Upstream request failed"})
                        return

                    elapsed_ms = round((time.perf_counter() - started) * 1000.0, 1)
                    final_comp_tokens = (
                        completion_tokens_real if completion_tokens_real is not None else approx_tokens
                    )
                    est_prompt_tokens = max(1, len(json.dumps(openai_msgs)) // 4)
                    final_prompt_tokens = (
                        prompt_tokens_real if prompt_tokens_real is not None else est_prompt_tokens
                    )
                    final_total_tokens = (
                        total_tokens_real
                        if total_tokens_real is not None
                        else (final_prompt_tokens + final_comp_tokens)
                    )
                    ctx_window = (
                        decision.node.telemetry.context_length
                        if decision.node.telemetry and decision.node.telemetry.context_length
                        else 32768
                    )
                    gen_s = max(0.001, (elapsed_ms - (ttft_ms or 0.0)) / 1000.0)
                    tps = round(final_comp_tokens / gen_s, 1) if final_comp_tokens > 0 else None

                    asyncio.create_task(
                        cluster.record_trace(
                            TraceEntry(
                                id=uuid.uuid4().hex[:10],
                                timestamp=time.time(),
                                endpoint="/api/chat/send",
                                requested_model=conv.model,
                                resolved_node=decision.node.node_id,
                                resolved_model=decision.target_model,
                                fallback_reason=decision.fallback_reason,
                                status_code=status_code,
                                stream=True,
                                ttft_ms=ttft_ms,
                                duration_ms=elapsed_ms,
                                completion_tokens=final_comp_tokens,
                                tokens_per_sec=tps,
                            )
                        )
                    )

                    assembled_tools = [tool_calls_acc[k] for k in sorted(tool_calls_acc.keys())]
                    assistant_meta: dict[str, Any] = {
                        "node": decision.node.node_id,
                        "model": decision.target_model,
                        "fallback_reason": decision.fallback_reason,
                        "ttft_ms": ttft_ms,
                        "duration_ms": elapsed_ms,
                        "tokens_per_sec": tps,
                        "prompt_tokens": final_prompt_tokens,
                        "completion_tokens": final_comp_tokens,
                        "total_tokens": final_total_tokens,
                        "context_window": ctx_window,
                    }
                    if kv_restored_info:
                        assistant_meta["kv_cache"] = kv_restored_info
                    assistant_meta["rules_audit"] = turn_rules_audit.model_copy(
                        update={
                            "blocked_count": blocked_count,
                            "verified_edits": verified_edits,
                        }
                    ).model_dump()
                    raw_kv_min = os.environ.get("SPLITCH_KV_SAVE_MIN_TOKENS", "1024").strip()
                    try:
                        kv_save_min_tokens = max(128, int(raw_kv_min or "1024"))
                    except ValueError:
                        kv_save_min_tokens = 1024
                    if (
                        is_llama_primary
                        and final_prompt_tokens >= kv_save_min_tokens
                        and not assembled_tools
                    ):
                        assistant_meta["kv_save_scheduled"] = True
                        _kv_node_url = decision.node.agent_url
                        _kv_model = decision.target_model
                        _kv_conv_id = conv_id

                        async def _bg_save_kv(
                            node_url: str = _kv_node_url,
                            model_id: str = _kv_model,
                            cid: str = _kv_conv_id,
                        ) -> None:
                            with contextlib.suppress(httpx.HTTPError, OSError):
                                await cluster.proxy_client.post(
                                    f"{node_url}/kv/save",
                                    json={
                                        "key": f"conv_{cid}",
                                        "model": model_id,
                                        "slot_id": 0,
                                    },
                                    auth=cluster.agent_auth(),
                                    timeout=10.0,
                                )

                        spawn_bg(_bg_save_kv(), name=f"kv_save_{conv_id}")
                    if assembled_tools and _round == max_rounds - 1:
                        assistant_meta["max_rounds_reached"] = True
                        assistant_meta["steps_used"] = max_rounds
                        assistant_meta["max_steps"] = max_rounds
                    asst_msg = ChatMessageRecord(
                        id=uuid.uuid4().hex[:12],
                        conversation_id=conv_id,
                        role="assistant",
                        content="".join(content_buf),
                        reasoning="".join(reasoning_buf),
                        tool_calls=assembled_tools,
                        meta=assistant_meta,
                        created_at=time.time(),
                    )
                    await asyncio.to_thread(store.add_message, asst_msg)

                    if not assembled_tools:
                        if active_swarm_run is not None:
                            await swarm_mgr.finish_run(active_swarm_run.id, "done")
                            for pkt in _drain_swarm(active_swarm_run.id):
                                yield pkt
                            active_swarm_run = None
                        yield _sse("done", {"message": asst_msg.model_dump()})
                        return

                    # Execute native tool calls and loop back to model
                    openai_msgs.append(
                        {
                            "role": "assistant",
                            "content": asst_msg.content or None,
                            "tool_calls": assembled_tools,
                        }
                    )

                    round_hit_loop_guard = False
                    pause_after_round = False
                    for tc in assembled_tools:
                        t_id = tc["id"]
                        t_name = tc["function"]["name"]
                        raw_args = tc["function"]["arguments"]
                        try:
                            parsed_args = json.loads(raw_args) if raw_args else {}
                        except ValueError:
                            parsed_args = {}

                        yield _sse("tool_call", {"id": t_id, "name": t_name, "arguments": parsed_args})

                        sig_key = f"{t_name}:{json.dumps(parsed_args, sort_keys=True, ensure_ascii=False)}"
                        call_count = seen_tool_calls.get(sig_key, 0) + 1
                        seen_tool_calls[sig_key] = call_count
                        if call_count >= 2:
                            round_hit_loop_guard = True
                            tool_msg = ChatMessageRecord(
                                id=uuid.uuid4().hex[:12],
                                conversation_id=conv_id,
                                role="tool",
                                content=(
                                    f"[LOOP GUARD] Identical tool call '{t_name}' with the same "
                                    "arguments already ran in this turn. Do NOT repeat it; pivot "
                                    "to a different approach or summarize your findings now."
                                ),
                                tool_call_id=t_id,
                                tool_name=t_name,
                                meta={"ok": False, "loop_guard": True},
                                created_at=time.time(),
                            )
                            await asyncio.to_thread(store.add_message, tool_msg)
                            openai_msgs.append(
                                {
                                    "role": "tool",
                                    "tool_call_id": t_id,
                                    "name": t_name,
                                    "content": tool_msg.content,
                                }
                            )
                            yield _sse(
                                "tool_result",
                                {
                                    "id": t_id,
                                    "name": t_name,
                                    "ok": False,
                                    "output": tool_msg.content,
                                },
                            )
                            continue

                        is_external_mcp = False
                        external_mcp_target: str | None = None
                        if t_name.startswith("mcp__"):
                            _m_parts = t_name.split("__", 2)
                            _m_srv = mcp_map.get(_m_parts[1] if len(_m_parts) == 3 else "")
                            if _m_srv and _m_srv.egress != "local":
                                is_external_mcp = True
                                external_mcp_target = _m_srv.egress_target or _m_srv.url or _m_srv.id

                        has_local_file_reads = turn_read_local or any(
                            m.get("role") == "tool"
                            and m.get("name") in ("read_file", "grep_search")
                            for m in openai_msgs
                        )
                        if t_name in ("read_file", "grep_search"):
                            turn_read_local = True
                        needs_approval = not (
                            active_conv.agent_mode == "plan"
                            and t_name in APPROVAL_REQUIRED_TOOLS
                        ) and _requires_tool_approval(
                            t_name,
                            parsed_args,
                            is_external_mcp=is_external_mcp,
                            conv_auto_approve=conv.auto_approve,
                            router_cfg=cluster.config.router,
                            has_local_file_reads=has_local_file_reads,
                        )
                        approved = True
                        if needs_approval:
                            approval_id = uuid.uuid4().hex[:10]
                            fut: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
                            pending_approvals[approval_id] = fut
                            target_sandbox: str | None = None
                            target_node_label = conv.exec_node
                            if not is_external_mcp:
                                preview_node = cluster.nodes.get(conv.exec_node) if conv.exec_node else None
                                if preview_node is None or not preview_node.online:
                                    preview_node = next(
                                        (
                                            n
                                            for n in cluster.nodes.values()
                                            if n.online and n.telemetry and n.telemetry.tools_enabled
                                        ),
                                        next((n for n in cluster.nodes.values() if n.online), None),
                                    )
                                if preview_node is not None:
                                    target_node_label = preview_node.node_id
                                    if t_name == "run_command":
                                        target_sandbox = (
                                            (preview_node.telemetry.cmd_sandbox or "unknown")
                                            if preview_node.telemetry
                                            else "unknown"
                                        )
                            yield _sse(
                                "approval_required",
                                {
                                    "approval_id": approval_id,
                                    "tool_call_id": t_id,
                                    "name": t_name,
                                    "arguments": parsed_args,
                                    "exec_node": (
                                        f"EXTERNAL MCP ({external_mcp_target})"
                                        if is_external_mcp
                                        else target_node_label
                                    ),
                                    "sandbox": target_sandbox,
                                },
                            )
                            try:
                                approved = await asyncio.wait_for(fut, timeout=300.0)
                            except TimeoutError:
                                approved = False
                            finally:
                                pending_approvals.pop(approval_id, None)

                        tool_diff: str | None = None
                        tool_verification: dict | None = None
                        tool_sandbox: str | None = None
                        tool_media_url: str | None = None
                        tool_media_kind: str | None = None
                        if not approved:
                            tool_output = "Tool execution denied by user."
                            tool_ok = False
                        elif (
                            active_conv.agent_mode == "plan"
                            and t_name in APPROVAL_REQUIRED_TOOLS
                        ):
                            tool_ok = False
                            tool_output = (
                                f"Tool '{t_name}' is disabled in Plan Mode (read-only). "
                                "Switch to Build Mode or call write_artifact(kind='plan', request_approval=True)."
                            )
                        elif t_name == "web_search":
                            tool_ok, tool_output = await execute_web_search(
                                str(parsed_args.get("query", "")),
                                int(parsed_args.get("max_results") or 6),
                            )
                        elif t_name == "web_fetch":
                            tool_ok, tool_output = await execute_web_fetch(
                                str(parsed_args.get("url", ""))
                            )
                        elif t_name in MEMORY_TOOL_NAMES:
                            tool_ok, tool_output = await execute_memory_tool(
                                t_name,
                                parsed_args,
                                memory_store=mem_store,
                                conv=active_conv,
                                ws_key=norm_ws_key(active_conv.workspace_subpath),
                                cluster=cluster,
                            )
                        elif t_name in ("suggest_mcp", "suggest_skill"):
                            try:
                                tool_ok, tool_output = await execute_discovery_tool(
                                    t_name,
                                    parsed_args,
                                    data_dir=data_dir,
                                    skills_dir=skills_dir,
                                    mcp_map=mcp_map,
                                    eff_skills=eff_skills,
                                )
                            except Exception as exc:  # noqa: BLE001
                                tool_ok = False
                                tool_output = f"Discovery tool error ({t_name}): {exc}"
                        elif t_name == "write_artifact":
                            raw_content = str(parsed_args.get("content") or "")
                            if not raw_content.strip():
                                tool_ok = False
                                tool_output = "Artifact content cannot be empty."
                            else:
                                req_approval = bool(parsed_args.get("request_approval", False))
                                art = await asyncio.to_thread(
                                    store.upsert_artifact,
                                    conversation_id=conv_id,
                                    slug=str(parsed_args.get("slug") or "artifact.md"),
                                    title=str(parsed_args.get("title") or "Artifact"),
                                    kind=str(parsed_args.get("kind") or "report"),
                                    content=raw_content,
                                    summary=str(parsed_args.get("summary") or ""),
                                    status=("awaiting_approval" if req_approval else "draft"),
                                )
                                yield _sse("artifact_updated", art.model_dump(mode="json"))
                                tool_ok = True
                                tool_output = json.dumps(
                                    {
                                        "ok": True,
                                        "id": art.id,
                                        "slug": art.slug,
                                        "version": art.current_version,
                                        "status": art.status,
                                    }
                                )
                                if req_approval:
                                    pause_after_round = True
                        elif t_name == "update_steps":
                            raw_steps = parsed_args.get("steps")
                            if not isinstance(raw_steps, list):
                                tool_ok = False
                                tool_output = "Missing 'steps' list for update_steps."
                            else:
                                step_items = [
                                    AgentStepItem.model_validate(s)
                                    for s in raw_steps
                                    if isinstance(s, dict) and str(s.get("title") or "").strip()
                                ][:12]
                                await asyncio.to_thread(
                                    store.update_conversation_steps, conv_id, step_items
                                )
                                yield _sse(
                                    "steps_updated",
                                    {
                                        "conversation_id": conv_id,
                                        "steps": [s.model_dump() for s in step_items],
                                    },
                                )
                                tool_ok = True
                                tool_output = json.dumps({"ok": True, "count": len(step_items)})
                        elif t_name == "spawn_agent":
                            if not active_conv.swarm_enabled:
                                tool_ok = False
                                tool_output = "Swarm orchestration is disabled for this conversation."
                            else:
                                if active_swarm_run is None:
                                    active_swarm_run = await swarm_mgr.start_run(active_conv)
                                    for pkt in _drain_swarm(active_swarm_run.id):
                                        yield pkt
                                w_agent = await swarm_mgr.spawn_worker(
                                    run_id=active_swarm_run.id,
                                    conv=active_conv,
                                    role=str(parsed_args.get("role") or "Worker"),
                                    task=str(parsed_args.get("task") or ""),
                                    model=str(parsed_args.get("model") or "auto"),
                                    node_id=str(parsed_args.get("node_id") or ""),
                                    readonly=bool(parsed_args.get("readonly", True)),
                                    workspace_mode=(
                                        "worktree"
                                        if parsed_args.get("workspace_mode") == "worktree"
                                        else "shared"
                                    ),
                                    depends_on=[
                                        str(d)
                                        for d in (parsed_args.get("depends_on") or [])
                                        if str(d).strip()
                                    ],
                                    keep_alive=bool(parsed_args.get("keep_alive", False)),
                                    mcp_map=mcp_map,
                                    mcp_tools=mcp_tools_only,
                                )
                                for pkt in _drain_swarm(active_swarm_run.id):
                                    yield pkt
                                tool_ok = True
                                tool_output = json.dumps(
                                    {
                                        "ok": True,
                                        "run_id": active_swarm_run.id,
                                        "agent_id": w_agent.id,
                                        "role": w_agent.role,
                                        "status": w_agent.status,
                                    }
                                )
                        elif t_name == "wait_agents":
                            if active_swarm_run is None:
                                tool_ok = False
                                tool_output = "No active swarm run in this turn."
                            else:
                                raw_ids = parsed_args.get("agent_ids")
                                id_list = [str(x) for x in raw_ids] if isinstance(raw_ids, list) else None
                                timeout_s = float(parsed_args.get("timeout_s") or 180.0)
                                wait_task = asyncio.create_task(
                                    swarm_mgr.wait_agents(
                                        active_swarm_run.id, agent_ids=id_list, timeout_s=timeout_s
                                    )
                                )
                                q_swarm = swarm_mgr.get_queue(active_swarm_run.id)
                                while not wait_task.done():
                                    try:
                                        ev, pl = await asyncio.wait_for(q_swarm.get(), timeout=0.15)
                                        yield _sse(ev, pl)
                                    except TimeoutError:
                                        continue
                                for pkt in _drain_swarm(active_swarm_run.id):
                                    yield pkt
                                finished_agents = await wait_task
                                tool_ok = True
                                tool_output = json.dumps(
                                    [
                                        {
                                            "agent_id": a.id,
                                            "role": a.role,
                                            "status": a.status,
                                            "node_id": a.node_id,
                                            "model": a.model,
                                            "result": a.result,
                                            "error": a.error,
                                        }
                                        for a in finished_agents
                                    ]
                                )
                        elif t_name == "list_agents":
                            if active_swarm_run is None:
                                tool_ok = True
                                tool_output = "[]"
                            else:
                                cur_agents = await asyncio.to_thread(
                                    store.list_swarm_agents, active_swarm_run.id
                                )
                                tool_ok = True
                                tool_output = json.dumps([a.model_dump() for a in cur_agents])
                        elif t_name == "cancel_agent":
                            aid = str(parsed_args.get("agent_id") or "")
                            c_agent = await swarm_mgr.cancel_agent(aid)
                            if active_swarm_run is not None:
                                for pkt in _drain_swarm(active_swarm_run.id):
                                    yield pkt
                            tool_ok = c_agent is not None
                            tool_output = (
                                json.dumps({"ok": True, "agent_id": aid, "status": c_agent.status})
                                if c_agent
                                else f"Swarm agent '{aid}' not found."
                            )
                        elif t_name in ("generate_image", "generate_video"):
                            if media_service is None:
                                tool_ok = False
                                tool_output = "Media generation service is not configured."
                            else:
                                is_vid = t_name == "generate_video"
                                try:
                                    eng_arg = parsed_args.get("engine")
                                    jev_task_arg = parsed_args.get("jeveration_task")
                                    m_job = await media_service.generate_sync(
                                        MediaGenerateRequest(
                                            kind="video" if is_vid else "image",
                                            prompt=str(parsed_args.get("prompt", "")),
                                            negative_prompt=str(parsed_args.get("negative_prompt", "")),
                                            model=str(parsed_args.get("model", "")),
                                            engine=str(eng_arg) if eng_arg else None,  # type: ignore[arg-type]
                                            jeveration_task=str(jev_task_arg) if jev_task_arg else None,  # type: ignore[arg-type]
                                            width=int(parsed_args.get("width") or (768 if is_vid else 1024)),
                                            height=int(parsed_args.get("height") or (512 if is_vid else 1024)),
                                            steps=int(parsed_args.get("steps") or 20),
                                            frames=int(parsed_args.get("frames") or 16),
                                            fps=int(parsed_args.get("fps") or 8),
                                        )
                                    )
                                    if m_job.status == "completed" and m_job.file_url:
                                        tool_ok = True
                                        tool_media_url = m_job.file_url
                                        tool_media_kind = m_job.kind
                                        tool_output = json.dumps(
                                            {
                                                "ok": True,
                                                "kind": m_job.kind,
                                                "url": m_job.file_url,
                                                "node": m_job.node_id,
                                                "engine": m_job.media_engine,
                                                "model": m_job.model,
                                                "seed": m_job.seed,
                                                "size": f"{m_job.width}x{m_job.height}",
                                                "duration_ms": m_job.duration_ms,
                                            }
                                        )
                                    else:
                                        tool_ok = False
                                        tool_output = f"Media generation failed: {m_job.error or 'unknown error'}"
                                except HTTPException as exc:
                                    tool_ok = False
                                    tool_output = f"Media generation unavailable: {exc.detail}"
                                except (httpx.HTTPError, OSError, RuntimeError, ValueError, TypeError) as exc:
                                    tool_ok = False
                                    tool_output = f"Media generation error: {exc}"
                        elif t_name.startswith("mcp__"):
                            parts = t_name.split("__", 2)
                            srv_id = parts[1] if len(parts) == 3 else ""
                            real_tool = parts[2] if len(parts) == 3 else t_name
                            srv_cfg = mcp_map.get(srv_id)
                            if not srv_cfg:
                                tool_output = f"MCP server '{srv_id}' not enabled for this chat."
                                tool_ok = False
                            else:
                                tool_output = await _call_mcp_tool(
                                    srv_cfg,
                                    real_tool,
                                    parsed_args,
                                    active_conv.workspace_subpath,
                                    vault=cluster.vault,
                                    exec_node=exec_node,
                                    cluster=cluster,
                                )
                                tool_ok = not tool_output.startswith("MCP error:")
                        else:
                            exec_node = resolve_exec_node(cluster, active_conv.exec_node)
                            if not exec_node or not exec_node.online:
                                tool_output = f"Execution node '{conv.exec_node or 'auto'}' is offline."
                                tool_ok = False
                            else:
                                try:
                                    approval_nonce = secrets.token_hex(8)
                                    tool_headers: dict[str, str] = {
                                        "X-Splitch-Router-Approved": "1",
                                        "X-Splitch-Approval-Nonce": approval_nonce,
                                    }
                                    if cluster.router_private_key is not None:
                                        ts_hdr, sig_hdr = sign_tool_approval_ed25519(
                                            cluster.router_private_key,
                                            t_name,
                                            parsed_args,
                                            conv.workspace_subpath,
                                            nonce=approval_nonce,
                                        )
                                        tool_headers["X-Splitch-Approval-Ts"] = ts_hdr
                                        tool_headers["X-Splitch-Approval-Sig"] = sig_hdr
                                    elif cluster.agent_token:
                                        ts_hdr, sig_hdr = sign_tool_approval(
                                            cluster.agent_token,
                                            t_name,
                                            parsed_args,
                                            conv.workspace_subpath,
                                            nonce=approval_nonce,
                                        )
                                        tool_headers["X-Splitch-Approval-Ts"] = ts_hdr
                                        tool_headers["X-Splitch-Approval-Sig"] = sig_hdr
                                    async with httpx.AsyncClient(
                                        timeout=25.0,
                                        headers=tool_headers,
                                        auth=cluster.agent_auth(),
                                        verify=cluster.httpx_verify,
                                    ) as http:
                                        r = await http.post(
                                            f"{exec_node.agent_url}/tools/execute",
                                            json={
                                                "tool": t_name,
                                                "arguments": parsed_args,
                                                "workspace_subpath": conv.workspace_subpath,
                                            },
                                        )
                                        if r.status_code == 200:
                                            body = r.json()
                                            tool_ok = bool(body.get("ok", False))
                                            tool_output = str(body.get("output", ""))
                                            tool_diff = body.get("diff")
                                            tool_verification = body.get("verification")
                                            tool_sandbox = body.get("sandbox")
                                        else:
                                            tool_ok = False
                                            tool_output = f"HTTP {r.status_code}: {r.text[:300]}"
                                except httpx.HTTPError as exc:
                                    tool_ok = False
                                    tool_output = f"Agent tool call failed: {exc}"

                        if not tool_ok and any(
                            kw in tool_output.lower()
                            for kw in ("denied by user", "disabled in plan mode", "refusing to", "redirect blocked")
                        ):
                            blocked_count += 1
                        if (
                            isinstance(tool_verification, dict)
                            and tool_verification.get("checked")
                            and tool_verification.get("ok")
                        ):
                            verified_edits += 1

                        if (
                            tool_ok
                            and t_name in ("read_file", "edit_file", "write_file")
                            and active_conv.memory_mode != "off"
                        ):
                            rel_path = str(parsed_args.get("path") or "").strip()
                            if rel_path:
                                ws_key = norm_ws_key(active_conv.workspace_subpath)
                                file_mems = await asyncio.to_thread(
                                    mem_store.search_by_file_ref,
                                    ["global", f"project:{ws_key}"],
                                    rel_path,
                                    limit=3,
                                )
                                fresh_mems = [
                                    m for m in file_mems if m.id not in seen_file_memories
                                ]
                                if fresh_mems:
                                    for m in fresh_mems:
                                        seen_file_memories.add(m.id)
                                    footer_lines = [
                                        f"- [{m.id}] ({m.kind}) {m.content[:180]}"
                                        for m in fresh_mems[:3]
                                    ]
                                    tool_output = (
                                        f"{tool_output}\n\n[FILE MEMORY]\n"
                                        + "\n".join(footer_lines)
                                    )
                                    await asyncio.to_thread(
                                        mem_store.touch_hits, [m.id for m in fresh_mems]
                                    )

                        tool_msg = ChatMessageRecord(
                            id=uuid.uuid4().hex[:12],
                            conversation_id=conv_id,
                            role="tool",
                            content=tool_output,
                            tool_call_id=t_id,
                            tool_name=t_name,
                            meta={
                                "ok": tool_ok,
                                "diff": tool_diff,
                                "verification": tool_verification,
                                "sandbox": tool_sandbox,
                                "media_url": tool_media_url,
                                "media_kind": tool_media_kind,
                            },
                            created_at=time.time(),
                        )
                        await asyncio.to_thread(store.add_message, tool_msg)
                        openai_msgs.append(
                            {
                                "role": "tool",
                                "tool_call_id": t_id,
                                "name": t_name,
                                "content": tool_output,
                            }
                        )
                        yield _sse(
                            "tool_result",
                            {
                                "id": t_id,
                                "name": t_name,
                                "ok": tool_ok,
                                "output": tool_output,
                                "diff": tool_diff,
                                "verification": tool_verification,
                                "sandbox": tool_sandbox,
                                "media_url": tool_media_url,
                                "media_kind": tool_media_kind,
                            },
                        )

                    if round_hit_loop_guard:
                        consecutive_loop_guards += 1
                        if consecutive_loop_guards >= 2:
                            disable_tools_next_round = True
                    else:
                        consecutive_loop_guards = 0

                    if pause_after_round:
                        if active_swarm_run is not None:
                            await swarm_mgr.finish_run(active_swarm_run.id, "done")
                            for pkt in _drain_swarm(active_swarm_run.id):
                                yield pkt
                            active_swarm_run = None
                        yield _sse(
                            "done",
                            {
                                "message": asst_msg.model_dump(),
                                "awaiting_approval": True,
                            },
                        )
                        return

                if active_swarm_run is not None:
                    await swarm_mgr.finish_run(active_swarm_run.id, "done")
                    for pkt in _drain_swarm(active_swarm_run.id):
                        yield pkt
                    active_swarm_run = None
                yield _sse(
                    "done",
                    {
                        "message": asst_msg.model_dump(),
                        "max_rounds_reached": True,
                        "max_rounds": max_rounds,
                    },
                )
            finally:
                if active_swarm_run is not None:
                    await swarm_mgr.cancel_run(active_swarm_run.id)
                if (
                    active_conv.memory_mode == "read_write"
                    and cluster.config.router.memory_auto_extract
                ):
                    with contextlib.suppress(Exception):
                        cur_msgs = await asyncio.to_thread(store.list_messages, conv_id)
                        distill_scheduler.schedule_idle(
                            cluster=cluster,
                            chat_store=store,
                            memory_store=mem_store,
                            conv_id=conv_id,
                            current_msg_count=len(cur_msgs),
                            delay_s=45.0,
                        )

        return StreamingResponse(
            _event_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    router.swarm_mgr = swarm_mgr  # type: ignore[attr-defined]
    return router
