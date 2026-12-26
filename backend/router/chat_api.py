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
import re
import time
import uuid
from pathlib import Path

import httpx
from fastapi import APIRouter, HTTPException
from fastapi.responses import PlainTextResponse, StreamingResponse

from backend.router.chat_context import (
    adjust_reasoning_effort_on_error as _adjust_reasoning_effort_on_error,
)
from backend.router.chat_context import (
    build_rules_audit,
    fetch_workspace_rules_text,
    load_chat_rules,
    load_scopes,
    norm_ws_key,
    run_compaction,
    save_chat_rules,
    save_scopes,
)
from backend.router.chat_context import (
    matches_cmd_prefix_or_pattern as _matches_cmd_prefix_or_pattern,  # noqa: F401
)
from backend.router.chat_context import (
    requires_tool_approval as _requires_tool_approval,
)
from backend.router.chat_context import (
    sse_event as _sse,  # noqa: F401
)
from backend.router.chat_mcp import (
    call_mcp_tool as _call_mcp_tool,
)
from backend.router.chat_mcp import (
    resolve_exec_node,
)
from backend.router.chat_store import ChatStore
from backend.router.chat_stream_runner import stream_chat_events
from backend.router.media_api import MediaService
from backend.router.memory_distiller import MemoryDistillScheduler
from backend.router.memory_store import MemoryStore
from backend.router.swarm import SwarmManager
from backend.router.telemetry import ClusterState
from backend.shared.models import (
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
    ForkConversationRequest,
    ForkConversationResponse,
    GitCheckpointRestoreResponse,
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
    WorkspaceScopeUpdate,
    WorktreeActionResponse,
    WorktreeDiffResponse,
)


def make_short_chat_title(text: str, max_len: int = 38) -> str:
    """Derive a compact, word-boundary-safe conversation title from the first prompt."""
    first_line = ""
    for raw in (text or "").splitlines():
        stripped = raw.strip()
        if stripped:
            first_line = stripped
            break
    if not first_line:
        return "New Chat"
    # Strip leading markdown heading, list, or blockquote prefixes
    cleaned = re.sub(r"^(?:[#>*+\-]+\s*)+", "", first_line)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        return "New Chat"
    if len(cleaned) <= max_len:
        return cleaned
    budget = max(1, max_len - 1)
    cut = cleaned[:budget]
    last_space = cut.rfind(" ")
    if last_space >= max(1, budget // 3):
        cut = cut[:last_space].rstrip(" ,;:-")
    else:
        cut = cut.rstrip()
    return f"{cut}…"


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
        existing = await asyncio.to_thread(store.get_conversation, conv_id)
        if not existing:
            raise HTTPException(status_code=404, detail="Conversation not found")
        changing_node = (
            patch.exec_node is not None and patch.exec_node.strip() != existing.exec_node.strip()
        )
        changing_subpath = (
            patch.workspace_subpath is not None
            and patch.workspace_subpath.strip() != existing.workspace_subpath.strip()
        )
        is_bound = bool(existing.exec_node.strip() or existing.workspace_subpath.strip())
        if (changing_node or changing_subpath) and is_bound:
            msg_count = await asyncio.to_thread(store.count_messages, conv_id)
            if msg_count > 0:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "Workspace binding is locked after the first message. "
                        "Fork this chat into another workspace instead."
                    ),
                )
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

    @router.get("/tool-output/{output_id}")
    async def get_raw_tool_output(output_id: str) -> dict:
        from backend.shared.log_compressor import default_raw_output_store

        raw = default_raw_output_store.get(output_id.strip())
        if raw is None:
            raise HTTPException(status_code=404, detail="Raw tool output not found or evicted")
        return {"ok": True, "output_id": output_id.strip(), "content": raw, "chars": len(raw)}

    @router.post("/conversations/{conv_id}/fork", response_model=ForkConversationResponse)
    async def fork_conversation(
        conv_id: str, req: ForkConversationRequest
    ) -> ForkConversationResponse:
        forked = await asyncio.to_thread(
            store.fork_conversation,
            conv_id,
            req.from_message_id,
            req.title,
            exec_node=req.exec_node,
            workspace_subpath=req.workspace_subpath,
        )
        if not forked:
            raise HTTPException(status_code=404, detail="Conversation or message not found")
        new_conv, copied_count = forked
        kv_forked = False
        kv_node_id = ""
        kv_key = f"conv_{new_conv.id}"
        src_key = f"conv_{conv_id}"

        if req.fork_kv:
            hot_map: dict[str, tuple[str, str]] = getattr(
                cluster, "_last_kv_conv_by_node", None
            ) or {}
            candidate_nodes = []
            for node in cluster.nodes.values():
                if not node.online or node.telemetry is None:
                    continue
                if node.telemetry.engine != "llama-server" or not node.telemetry.engine_healthy:
                    continue
                known = set(node.telemetry.kv_cache_keys or ())
                hot_entry = hot_map.get(node.node_id)
                if src_key in known or (hot_entry is not None and hot_entry[0] == conv_id):
                    candidate_nodes.append((node, src_key in known, hot_entry))
            for node, on_disk, hot_entry in candidate_nodes:
                if not on_disk and hot_entry is not None and hot_entry[0] == conv_id:
                    with contextlib.suppress(httpx.HTTPError, OSError):
                        await cluster.proxy_client.post(
                            f"{node.agent_url}/kv/save",
                            json={
                                "key": src_key,
                                "model": hot_entry[1],
                                "slot_id": 0,
                                "kind": "conv",
                            },
                            auth=cluster.agent_auth(),
                            timeout=8.0,
                        )
                with contextlib.suppress(httpx.HTTPError, OSError, ValueError):
                    r_fk = await cluster.proxy_client.post(
                        f"{node.agent_url}/kv/fork",
                        json={
                            "source_key": src_key,
                            "target_key": kv_key,
                            "model": hot_entry[1] if (hot_entry and hot_entry[0] == conv_id) else "",
                            "kind": "branch",
                        },
                        auth=cluster.agent_auth(),
                        timeout=10.0,
                    )
                    if r_fk.status_code == 200 and r_fk.json().get("ok"):
                        kv_forked = True
                        kv_node_id = node.node_id
                        if node.telemetry is not None and kv_key not in node.telemetry.kv_cache_keys:
                            node.telemetry.kv_cache_keys.append(kv_key)
                        break

        return ForkConversationResponse(
            ok=True,
            conversation=new_conv,
            copied_messages=copied_count,
            kv_forked=kv_forked,
            kv_node_id=kv_node_id,
            kv_key=kv_key if kv_forked else "",
        )

    @router.post("/approvals/{approval_id}")
    async def resolve_approval(approval_id: str, decision: ApprovalDecision) -> dict:
        fut = pending_approvals.get(approval_id)
        if fut is None or fut.done():
            raise HTTPException(status_code=404, detail="Approval request expired or not found")
        fut.set_result(decision.approved)
        return {"ok": True, "approved": decision.approved}

    @router.post(
        "/conversations/{conv_id}/messages/{msg_id}/undo-turn",
        response_model=GitCheckpointRestoreResponse,
    )
    async def undo_turn_checkpoint(
        conv_id: str, msg_id: str, force: bool = False
    ) -> GitCheckpointRestoreResponse:
        conv = await asyncio.to_thread(store.get_conversation, conv_id)
        if not conv:
            raise HTTPException(status_code=404, detail="Conversation not found")
        msg = await asyncio.to_thread(store.get_message, msg_id)
        if not msg or msg.conversation_id != conv_id:
            raise HTTPException(status_code=404, detail="Message not found in conversation")
        meta = dict(msg.meta or {})
        ckpt = meta.get("turn_checkpoint")
        if not isinstance(ckpt, dict) or not ckpt.get("touched_files"):
            raise HTTPException(status_code=400, detail="Message has no undoable turn checkpoint")
        if ckpt.get("undone"):
            raise HTTPException(status_code=409, detail="Turn checkpoint was already undone")

        target_node = resolve_exec_node(cluster, str(ckpt.get("node_id") or conv.exec_node))
        if not target_node or not target_node.online:
            raise HTTPException(status_code=503, detail="Workspace node is offline")

        payload = {
            "subpath": str(ckpt.get("workspace_subpath", conv.workspace_subpath)),
            "head_sha": str(ckpt.get("head_sha") or ""),
            "stash_sha": str(ckpt.get("stash_sha") or ""),
            "touched_files": list(ckpt.get("touched_files") or []),
            "existing_untracked": list(ckpt.get("existing_untracked") or []),
            "force": force,
        }
        try:
            async with cluster.agent_http(timeout=15.0) as client:
                r = await client.post(
                    f"{target_node.agent_url}/workspace/git/checkpoint/restore",
                    json=payload,
                    timeout=15.0,
                )
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=f"Agent restore failed: {exc}") from exc

        if r.status_code >= 400:
            try:
                detail = r.json().get("detail", r.text[:300])
            except ValueError:
                detail = r.text[:300]
            raise HTTPException(status_code=r.status_code, detail=detail)

        res = GitCheckpointRestoreResponse.model_validate(r.json())
        new_ckpt = dict(ckpt)
        new_ckpt["undone"] = True
        new_ckpt["backup_stash_sha"] = res.backup_stash_sha
        meta["turn_checkpoint"] = new_ckpt
        await asyncio.to_thread(store.update_message_meta, msg_id, meta)
        return res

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
            short_title = make_short_chat_title(req.content)
            await asyncio.to_thread(
                store.update_conversation, conv_id, ConversationUpdate(title=short_title)
            )

        return StreamingResponse(
            stream_chat_events(
                conv_id=conv_id,
                conv=conv,
                req=req,
                user_msg=user_msg,
                cluster=cluster,
                store=store,
                mem_store=mem_store,
                swarm_mgr=swarm_mgr,
                distill_scheduler=distill_scheduler,
                media_service=media_service,
                data_dir=data_dir,
                skills_dir=skills_dir,
                scopes_file=scopes_file,
                pending_approvals=pending_approvals,
            ),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    router.swarm_mgr = swarm_mgr  # type: ignore[attr-defined]
    return router
