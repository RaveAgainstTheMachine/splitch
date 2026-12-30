"""Router-native multi-agent SwarmManager for parallel local cluster orchestration."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import posixpath
import secrets
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from backend.router.chat_context import (
    compute_static_prefix_hash,
    is_tainting_tool,
    is_turn_tainted,
)
from backend.router.chat_store import (
    APPROVAL_REQUIRED_TOOLS,
    WORKSPACE_TOOLS_SCHEMA,
    ChatStore,
)
from backend.router.policy import estimate_node_model_vram_mb, resolve_route
from backend.router.telemetry import ClusterState
from backend.router.web_search import WEB_TOOLS_SCHEMA, execute_web_fetch, execute_web_search
from backend.shared.models import (
    ConversationSummary,
    McpServerConfig,
    SwarmAgentRecord,
    SwarmBoardPost,
    SwarmRunRecord,
    SwarmWorkerMessage,
    WorkspaceMode,
)
from backend.shared.secrets import sign_tool_approval_ed25519
from backend.shared.security import sign_tool_approval
from backend.shared.tasks import spawn_bg

logger = logging.getLogger("splitch.swarm")

SWARM_BOARD_TOOLS_SCHEMA: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "board_post",
            "description": (
                "Post an update, artifact, decision, blocker, or handoff to the shared swarm blackboard. "
                "Any waiting peer listed in `mentions` (or 'all') is automatically woken with your message."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "content": {"type": "string", "description": "Message or handoff artifact content."},
                    "kind": {
                        "type": "string",
                        "enum": ["update", "artifact", "decision", "blocker", "handoff"],
                        "default": "update",
                    },
                    "mentions": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Peer roles or agent IDs to wake/notify (or ['all']).",
                    },
                },
                "required": ["content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "board_read",
            "description": "Read recent posts from the shared swarm blackboard.",
            "parameters": {
                "type": "object",
                "properties": {
                    "since_id": {"type": "string", "description": "Only return posts after this post ID."},
                    "kind": {
                        "type": "string",
                        "enum": ["update", "artifact", "decision", "blocker", "handoff"],
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "release_lock",
            "description": "Release an advisory file write lock held by you in shared workspace mode.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Workspace-relative file path to unlock (omit to release all locks).",
                    }
                },
            },
        },
    },
]

_SSE_TO_WS_EVENT: dict[str, str] = {
    "swarm_agent_token": "token",
    "swarm_agent_reasoning": "reasoning",
    "swarm_agent_update": "agent_state",
    "board_post": "board_post",
}


MAX_WORKERS_PER_RUN = 16
MAX_WORKER_WAKE_TURNS = 12


class SwarmManager:
    """Manages async Swarm worker execution, concurrency limits, approvals, and SSE events."""

    def __init__(
        self,
        cluster: ClusterState,
        store: ChatStore,
        pending_approvals: dict[str, asyncio.Future[bool]],
        approval_checker: Callable[..., bool],
        adjust_reasoning_fn: Callable[[dict[str, Any], str], dict[str, Any] | None],
        mcp_caller: Callable[..., Any],
    ) -> None:
        self.cluster = cluster
        self.store = store
        self.pending_approvals = pending_approvals
        self._requires_tool_approval = approval_checker
        self._adjust_reasoning = adjust_reasoning_fn
        self._call_mcp_tool = mcp_caller
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._run_agents: dict[str, list[str]] = {}
        self._queues: dict[str, asyncio.Queue[tuple[str, dict[str, Any]]]] = {}
        self._ws_listeners: dict[str, set[Any]] = {}
        self._ws_seq: dict[str, int] = {}
        self._worker_inboxes: dict[str, asyncio.Queue[str | None]] = {}
        self._ready_events: dict[str, asyncio.Event] = {}
        self._keep_alive_flags: dict[str, bool] = {}
        self._worker_tainted: dict[str, bool] = {}
        self._run_finished: set[str] = set()
        self._run_convs: dict[str, ConversationSummary] = {}
        self._run_mcps: dict[str, tuple[dict[str, McpServerConfig], list[dict[str, Any]]]] = {}
        self._node_sems: dict[str, asyncio.Semaphore] = {}
        self._file_locks: dict[str, dict[str, str]] = {}
        self._sem_limit: int = 0
        self._sem: asyncio.Semaphore | None = None

    @staticmethod
    def _norm_lock_path(raw_path: str, workspace_root: str | Path | None = None) -> str:
        cleaned = (raw_path or "").replace("\\", "/").strip()
        if not cleaned:
            return ""
        norm = posixpath.normpath("/" + cleaned).lstrip("/")
        if norm in ("", "."):
            return ""
        if workspace_root is not None:
            with contextlib.suppress(OSError, ValueError):
                ws_base = Path(workspace_root).resolve()
                resolved = (ws_base / norm).resolve()
                if resolved.is_relative_to(ws_base):
                    return str(resolved.relative_to(ws_base)).replace("\\", "/")
        return norm

    def _resolve_exec_node(self, agent: SwarmAgentRecord, conv: ConversationSummary) -> Any:
        from backend.router.chat_mcp import resolve_exec_node

        bound_id = (conv.exec_node or "").strip()
        if bound_id:
            return resolve_exec_node(self.cluster, bound_id)
        return resolve_exec_node(self.cluster, (agent.node_id or "").strip())

    async def acquire_file_lock(
        self, run_id: str, agent_id: str, raw_path: str
    ) -> tuple[bool, SwarmAgentRecord | None]:
        norm = self._norm_lock_path(raw_path)
        if not norm:
            return True, None
        locks = self._file_locks.setdefault(run_id, {})
        owner_id = locks.get(norm)
        if owner_id and owner_id != agent_id:
            owner_task = self._tasks.get(owner_id)
            task_dead = owner_task is not None and owner_task.done()
            owner = await asyncio.to_thread(self.store.get_swarm_agent, owner_id)
            active_statuses = (
                "queued",
                "running",
                "waiting",
                "blocked",
                "waiting_approval",
            )
            if not task_dead and owner and owner.status in active_statuses:
                return False, owner
            if owner_id in locks.values():
                logger.warning(
                    "Evicting stale file lock '%s' from inactive/terminal agent %s in run %s",
                    norm,
                    owner_id,
                    run_id,
                )
                locks.pop(norm, None)
                if owner is not None and owner.held_locks:
                    rem = [p for p in owner.held_locks if p != norm]
                    await self._update_and_emit(owner_id, run_id, held_locks=rem)
        locks[norm] = agent_id
        held = sorted(p for p, oid in locks.items() if oid == agent_id)
        await self._update_and_emit(agent_id, run_id, held_locks=held)
        return True, None

    async def release_file_locks(
        self, run_id: str, agent_id: str, raw_path: str | None = None
    ) -> list[str]:
        locks = self._file_locks.get(run_id)
        if not locks:
            return []
        released: list[str] = []
        if raw_path:
            norm = self._norm_lock_path(raw_path)
            if locks.get(norm) == agent_id:
                locks.pop(norm, None)
                released.append(norm)
        else:
            for p, oid in list(locks.items()):
                if oid == agent_id:
                    locks.pop(p, None)
                    released.append(p)
        if released:
            held = sorted(p for p, oid in locks.items() if oid == agent_id)
            await self._update_and_emit(agent_id, run_id, held_locks=held)
        return released

    def _get_semaphore(self) -> asyncio.Semaphore:
        limit = max(1, min(6, int(self.cluster.config.router.max_parallel_agents)))
        if self._sem is None or self._sem_limit != limit:
            self._sem = asyncio.Semaphore(limit)
            self._sem_limit = limit
        return self._sem

    def get_queue(self, run_id: str) -> asyncio.Queue[tuple[str, dict[str, Any]]]:
        q = self._queues.get(run_id)
        if q is None:
            q = asyncio.Queue()
            self._queues[run_id] = q
        return q

    def _get_node_semaphore(self, node_id: str) -> asyncio.Semaphore:
        sem = self._node_sems.get(node_id)
        if sem is None:
            sem = asyncio.Semaphore(2)
            self._node_sems[node_id] = sem
        return sem

    def register_ws(self, run_id: str, ws: Any) -> None:
        self._ws_listeners.setdefault(run_id, set()).add(ws)

    def unregister_ws(self, run_id: str, ws: Any) -> None:
        listeners = self._ws_listeners.get(run_id)
        if listeners is not None:
            listeners.discard(ws)
            if not listeners:
                self._ws_listeners.pop(run_id, None)

    async def build_ws_snapshot(self, run_id: str) -> dict[str, Any]:
        agents = await asyncio.to_thread(self.store.list_swarm_agents, run_id)
        posts = await asyncio.to_thread(self.store.list_swarm_posts, run_id)
        return {
            "run_id": run_id,
            "agent_id": "",
            "seq": self._ws_seq.get(run_id, 0),
            "event": "snapshot",
            "data": {
                "agents": [a.model_dump(mode="json") for a in agents],
                "posts": [p.model_dump(mode="json") for p in posts],
            },
        }

    def _emit(self, run_id: str, event: str, payload: dict[str, Any]) -> None:
        q = self._queues.get(run_id)
        if q is not None:
            q.put_nowait((event, payload))
        listeners = self._ws_listeners.get(run_id)
        if listeners:
            seq = self._ws_seq.get(run_id, 0) + 1
            self._ws_seq[run_id] = seq
            ws_ev = _SSE_TO_WS_EVENT.get(event, event)
            if event == "swarm_agent_tool":
                ws_ev = "tool_call" if payload.get("kind") == "call" else "tool_result"
            frame = {
                "run_id": run_id,
                "agent_id": str(payload.get("agent_id") or payload.get("id") or ""),
                "seq": seq,
                "event": ws_ev,
                "data": payload,
            }
            for ws in list(listeners):
                try:
                    spawn_bg(self._send_ws_frame(ws, run_id, frame))
                except RuntimeError:
                    break

    async def _send_ws_frame(self, ws: Any, run_id: str, frame: dict[str, Any]) -> None:
        try:
            await ws.send_json(frame)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Swarm WS frame send failed for run %s: %s", run_id, exc)
            self.unregister_ws(run_id, ws)

    async def start_run(self, conv: ConversationSummary) -> SwarmRunRecord:
        run = await asyncio.to_thread(self.store.create_swarm_run, conv.id)
        self._run_agents[run.id] = []
        self._run_convs[run.id] = conv
        self.get_queue(run.id)
        self._emit(run.id, "swarm_run_started", run.model_dump())
        return run

    async def finish_run(self, run_id: str, status: str = "done") -> None:
        for aid in list(self._run_agents.get(run_id, [])):
            inbox = self._worker_inboxes.get(aid)
            if inbox is not None:
                inbox.put_nowait(None)
        tasks = [
            self._tasks[aid]
            for aid in list(self._run_agents.get(run_id, []))
            if aid in self._tasks and not self._tasks[aid].done()
        ]
        if tasks:
            with contextlib.suppress(TimeoutError, Exception):
                await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=2.0)
        self._run_finished.add(run_id)
        await asyncio.to_thread(self.store.update_swarm_run_status, run_id, status)
        agents = await asyncio.to_thread(self.store.list_swarm_agents, run_id)
        self._emit(
            run_id,
            "swarm_run_done",
            {"run_id": run_id, "status": status, "agents": [a.model_dump() for a in agents]},
        )
        self._file_locks.pop(run_id, None)
        self._run_convs.pop(run_id, None)
        self._run_mcps.pop(run_id, None)

    async def spawn_worker(
        self,
        *,
        run_id: str,
        conv: ConversationSummary,
        role: str,
        task: str,
        model: str = "auto",
        node_id: str = "",
        readonly: bool = True,
        workspace_mode: WorkspaceMode = "shared",
        depends_on: list[str] | None = None,
        keep_alive: bool = False,
        mcp_map: dict[str, McpServerConfig] | None = None,
        mcp_tools: list[dict[str, Any]] | None = None,
        parent_tainted: bool = False,
    ) -> SwarmAgentRecord:
        existing_agents = self._run_agents.get(run_id, [])
        if len(existing_agents) >= MAX_WORKERS_PER_RUN:
            raise ValueError(
                f"Swarm worker limit reached for run '{run_id}' (max {MAX_WORKERS_PER_RUN})"
            )
        eff_readonly = True if conv.agent_mode == "plan" else bool(readonly)
        eff_workspace_mode: WorkspaceMode = (
            "shared" if eff_readonly else workspace_mode
        )
        max_rounds = max(1, min(16, int(self.cluster.config.router.max_agent_steps)))
        self._run_convs[run_id] = conv
        self._run_mcps[run_id] = (mcp_map or {}, mcp_tools or [])
        agent = await asyncio.to_thread(
            self.store.create_swarm_agent,
            run_id=run_id,
            conversation_id=conv.id,
            role=role.strip()[:48] or "Worker",
            task=task.strip(),
            model=(model or "auto").strip() or "auto",
            node_id=(node_id or "").strip(),
            readonly=eff_readonly,
            workspace_mode=eff_workspace_mode,
            depends_on=depends_on,
            max_rounds=max_rounds,
        )
        self._run_agents.setdefault(run_id, []).append(agent.id)
        self._ready_events[agent.id] = asyncio.Event()
        self._worker_inboxes[agent.id] = asyncio.Queue()
        self._keep_alive_flags[agent.id] = bool(keep_alive)
        self._worker_tainted[agent.id] = bool(parent_tainted)
        self._emit(run_id, "swarm_agent_update", agent.model_dump())

        t = asyncio.create_task(
            self._run_worker(
                agent=agent,
                conv=conv,
                mcp_map=mcp_map or {},
                mcp_tools=mcp_tools or [],
            )
        )
        self._tasks[agent.id] = t
        return agent

    async def cancel_agent(self, agent_id: str) -> SwarmAgentRecord | None:
        inbox = self._worker_inboxes.get(agent_id)
        if inbox is not None:
            inbox.put_nowait(None)
        task = self._tasks.get(agent_id)
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        rec = await asyncio.to_thread(self.store.get_swarm_agent, agent_id)
        if rec and rec.status in ("queued", "running", "waiting", "blocked", "waiting_approval"):
            rec = await asyncio.to_thread(
                self.store.update_swarm_agent,
                agent_id,
                status="cancelled",
                phase="cancelled",
                active_tool=None,
            )
            if rec:
                self._emit(rec.run_id, "swarm_agent_update", rec.model_dump())
        ev = self._ready_events.get(agent_id)
        if ev is not None:
            ev.set()
        if rec:
            await self.release_file_locks(rec.run_id, agent_id)
        return rec

    async def cancel_run(self, run_id: str) -> None:
        db_agents = await asyncio.to_thread(self.store.list_swarm_agents, run_id)
        agent_ids = list(
            dict.fromkeys([*self._run_agents.get(run_id, []), *(a.id for a in db_agents)])
        )
        for aid in agent_ids:
            await self.cancel_agent(aid)
        # Ensure all remaining locks in this run are purged even if an agent never ran.
        self._file_locks.pop(run_id, None)
        for ag in db_agents:
            ev = self._ready_events.get(ag.id)
            if ev is not None:
                ev.set()
            if ag.status in ("queued", "running", "waiting", "blocked", "waiting_approval") or ag.held_locks:
                await self._update_and_emit(
                    ag.id,
                    run_id,
                    status="cancelled",
                    phase="cancelled",
                    active_tool=None,
                    held_locks=[],
                )
        await self.finish_run(run_id, "cancelled")
        self._queues.pop(run_id, None)
        self._run_agents.pop(run_id, None)

    async def wait_agents(
        self,
        run_id: str,
        agent_ids: list[str] | None = None,
        timeout_s: float = 180.0,
    ) -> list[SwarmAgentRecord]:
        target_ids = agent_ids or list(self._run_agents.get(run_id, []))
        target_set = set(target_ids)
        deadline = time.monotonic() + max(5.0, min(600.0, float(timeout_s)))
        settled_states = ("done", "waiting", "error", "cancelled")
        while True:
            all_agents = await asyncio.to_thread(self.store.list_swarm_agents, run_id)
            subset = [a for a in all_agents if a.id in target_set] if agent_ids else all_agents
            pending_evs = [
                self._ready_events[a.id]
                for a in subset
                if a.status not in settled_states and a.id in self._ready_events
            ]
            if not pending_evs:
                return subset
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return subset
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    asyncio.gather(*(ev.wait() for ev in pending_evs)),
                    timeout=remaining,
                )

    async def post_to_board(
        self,
        *,
        run_id: str,
        author_id: str,
        author_role: str,
        content: str,
        kind: str = "update",
        mentions: list[str] | None = None,
    ) -> SwarmBoardPost:
        valid_kind = kind if kind in ("update", "artifact", "decision", "blocker", "handoff") else "update"
        post = await asyncio.to_thread(
            self.store.add_swarm_post,
            run_id=run_id,
            author_id=author_id,
            author_role=author_role,
            kind=valid_kind,
            mentions=mentions or [],
            content=content.strip(),
        )
        self._emit(run_id, "board_post", post.model_dump(mode="json"))

        if post.mentions:
            norm_mentions = {m.lstrip("@").strip().lower() for m in post.mentions if m.strip()}
            agents = await asyncio.to_thread(self.store.list_swarm_agents, run_id)
            wake_all = "all" in norm_mentions
            for peer in agents:
                if peer.id == author_id or peer.status != "waiting":
                    continue
                if wake_all or peer.id.lower() in norm_mentions or peer.role.lower() in norm_mentions:
                    if self._worker_tainted.get(author_id, False):
                        self._worker_tainted[peer.id] = True
                    await self.steer_agent(
                        peer.id,
                        f"[Board {post.kind} from @{author_role}]: {post.content}",
                    )
        return post

    async def steer_agent(self, agent_id: str, content: str) -> SwarmAgentRecord | None:
        rec = await asyncio.to_thread(self.store.get_swarm_agent, agent_id)
        if rec is None:
            return None
        if rec.run_id in self._run_finished or rec.status == "cancelled":
            return rec
        ev = self._ready_events.get(agent_id)
        if ev is not None:
            ev.clear()
        inbox = self._worker_inboxes.get(agent_id)
        task = self._tasks.get(agent_id)
        if inbox is not None and task is not None and not task.done():
            updated = await self._update_and_emit(
                agent_id, rec.run_id, status="running", phase="steered", active_tool=None
            )
            inbox.put_nowait(content.strip())
            return updated or rec
        conv = self._run_convs.get(rec.run_id) or await asyncio.to_thread(
            self.store.get_conversation, rec.conversation_id
        )
        if conv is None:
            return rec
        mcp_map, mcp_tools = self._run_mcps.get(rec.run_id, ({}, []))
        self._ready_events[agent_id] = asyncio.Event()
        self._worker_inboxes[agent_id] = asyncio.Queue()
        self._keep_alive_flags[agent_id] = True
        updated = await self._update_and_emit(
            agent_id, rec.run_id, status="running", phase="steered", active_tool=None
        )
        t = asyncio.create_task(
            self._run_worker(
                agent=updated or rec,
                conv=conv,
                mcp_map=mcp_map,
                mcp_tools=mcp_tools,
                resume_prompt=content.strip(),
            )
        )
        self._tasks[agent_id] = t
        return updated or rec

    async def _update_and_emit(self, agent_id: str, run_id: str, **fields: Any) -> SwarmAgentRecord | None:
        rec = await asyncio.to_thread(self.store.update_swarm_agent, agent_id, **fields)
        if rec is not None:
            self._emit(run_id, "swarm_agent_update", rec.model_dump())
            if rec.status in ("done", "waiting", "error", "cancelled"):
                ev = self._ready_events.get(agent_id)
                if ev is not None:
                    ev.set()
            elif rec.status == "running":
                ev = self._ready_events.get(agent_id)
                if ev is not None:
                    ev.clear()
        return rec

    async def _execute_worker_tool(
        self,
        *,
        agent: SwarmAgentRecord,
        conv: ConversationSummary,
        t_name: str,
        parsed_args: dict[str, Any],
        mcp_map: dict[str, McpServerConfig],
    ) -> tuple[bool, str, dict[str, Any]]:
        if agent.readonly and t_name in APPROVAL_REQUIRED_TOOLS:
            return False, f"Tool '{t_name}' is blocked for read-only worker '{agent.role}'.", {}

        if t_name == "board_post":
            content = str(parsed_args.get("content") or "").strip()
            if not content:
                return False, "Missing 'content' for board_post.", {}
            post = await self.post_to_board(
                run_id=agent.run_id,
                author_id=agent.id,
                author_role=agent.role,
                content=content,
                kind=str(parsed_args.get("kind") or "update"),
                mentions=[str(m) for m in (parsed_args.get("mentions") or []) if str(m).strip()],
            )
            return True, json.dumps({"ok": True, "post_id": post.id, "mentions": post.mentions}), {}
        if t_name == "board_read":
            posts = await asyncio.to_thread(
                self.store.list_swarm_posts,
                agent.run_id,
                since_id=(str(parsed_args.get("since_id") or "").strip() or None),
                kind=(str(parsed_args.get("kind") or "").strip() or None),
            )
            return True, json.dumps([p.model_dump(mode="json") for p in posts]), {}
        if t_name == "release_lock":
            released = await self.release_file_locks(
                agent.run_id, agent.id, str(parsed_args.get("path") or "").strip() or None
            )
            return True, json.dumps({"ok": True, "released": released}), {}
        if t_name == "web_search":
            if not conv.web_search_enabled:
                return False, "Web search is disabled for this conversation.", {}
            ok, out = await execute_web_search(
                str(parsed_args.get("query", "")),
                int(parsed_args.get("max_results") or 6),
            )
            return ok, out, {}
        if t_name == "web_fetch":
            if not conv.web_search_enabled:
                return False, "Web search/fetch is disabled for this conversation.", {}
            ok, out = await execute_web_fetch(str(parsed_args.get("url", "")))
            return ok, out, {}
        target_subpath = agent.worktree_subpath or conv.workspace_subpath

        if not conv.tools_enabled:
            return False, "Workspace tools are disabled for this conversation.", {}

        if agent.workspace_mode == "shared" and t_name in ("write_file", "edit_file"):
            lock_path = str(parsed_args.get("path") or "").strip()
            ok_lock, owner = await self.acquire_file_lock(agent.run_id, agent.id, lock_path)
            if not ok_lock:
                norm_p = self._norm_lock_path(lock_path)
                owner_role = owner.role if owner else "peer"
                owner_id = owner.id if owner else "unknown"
                return (
                    False,
                    f"[LOCK CONFLICT] '{norm_p}' is currently locked by @{owner_role} ({owner_id}). Coordinate via board_post before editing.",
                    {},
                )

        if t_name.startswith("mcp__"):
            if agent.readonly or conv.agent_mode == "plan":
                return False, f"MCP tool '{t_name}' is blocked for read-only worker '{agent.role}'.", {}
            parts = t_name.split("__", 2)
            srv_id = parts[1] if len(parts) == 3 else ""
            real_tool = parts[2] if len(parts) == 3 else t_name
            srv_cfg = mcp_map.get(srv_id)
            if not srv_cfg:
                return False, f"MCP server '{srv_id}' not enabled for this chat.", {}
            exec_node = self._resolve_exec_node(agent, conv)
            if srv_cfg.transport == "stdio" and (
                exec_node is None or not exec_node.online
            ):
                bound_lbl = (conv.exec_node or agent.node_id or "auto").strip()
                return (
                    False,
                    f"Execution node '{bound_lbl}' is offline; refusing router-local MCP execution.",
                    {},
                )
            out = await self._call_mcp_tool(
                srv_cfg,
                real_tool,
                parsed_args,
                target_subpath,
                vault=self.cluster.vault,
                exec_node=exec_node,
                cluster=self.cluster,
            )
            return (not out.startswith("MCP error:")), out, {}

        exec_node = self._resolve_exec_node(agent, conv)
        if not exec_node or not exec_node.online:
            pref_id = (conv.exec_node or agent.node_id or "auto").strip()
            return False, f"Execution node '{pref_id}' is offline.", {}

        try:
            approval_nonce = secrets.token_hex(8)
            target_node = (
                exec_node.telemetry.node_id
                if (exec_node.telemetry and exec_node.telemetry.node_id)
                else exec_node.node_id
            )
            tool_headers: dict[str, str] = {
                "X-Splitch-Router-Approved": "1",
                "X-Splitch-Approval-Nonce": approval_nonce,
                "X-Splitch-Approval-Node": target_node,
            }
            if self.cluster.router_private_key is not None:
                ts_hdr, sig_hdr = sign_tool_approval_ed25519(
                    self.cluster.router_private_key,
                    t_name,
                    parsed_args,
                    target_subpath,
                    nonce=approval_nonce,
                    target_node_id=target_node,
                )
                tool_headers["X-Splitch-Approval-Ts"] = ts_hdr
                tool_headers["X-Splitch-Approval-Sig"] = sig_hdr
            elif self.cluster.agent_token:
                ts_hdr, sig_hdr = sign_tool_approval(
                    self.cluster.agent_token,
                    t_name,
                    parsed_args,
                    target_subpath,
                    nonce=approval_nonce,
                    target_node_id=target_node,
                )
                tool_headers["X-Splitch-Approval-Ts"] = ts_hdr
                tool_headers["X-Splitch-Approval-Sig"] = sig_hdr
            r = await self.cluster.proxy_client.post(
                f"{exec_node.agent_url}/tools/execute",
                json={
                    "tool": t_name,
                    "arguments": parsed_args,
                    "workspace_subpath": target_subpath,
                },
                headers=tool_headers,
                auth=self.cluster.agent_auth(),
                timeout=90.0,
            )
            if r.status_code >= 400:
                return False, f"Agent tool error HTTP {r.status_code}: {r.text[:300]}", {}
            res_data = r.json()
            return (
                bool(res_data.get("ok")),
                str(res_data.get("output") or ""),
                {
                    "diff": res_data.get("diff"),
                    "verification": res_data.get("verification"),
                    "sandbox": res_data.get("sandbox"),
                },
            )
        except (httpx.HTTPError, ValueError) as exc:
            return False, f"Tool execution failed: {exc}", {}

    async def _run_worker(
        self,
        *,
        agent: SwarmAgentRecord,
        conv: ConversationSummary,
        mcp_map: dict[str, McpServerConfig],
        mcp_tools: list[dict[str, Any]],
        resume_prompt: str | None = None,
    ) -> None:
        run_id = agent.run_id
        try:
            if (
                agent.workspace_mode == "worktree"
                and not agent.worktree_subpath
                and not agent.readonly
                and conv.agent_mode != "plan"
            ):
                async with self._get_semaphore():
                    exec_node = self._resolve_exec_node(agent, conv)
                    if not exec_node or not exec_node.online:
                        raise RuntimeError("No online execution node available to create git worktree")
                    wt_resp = await self.cluster.proxy_client.post(
                        f"{exec_node.agent_url}/workspace/worktree/create",
                        json={
                            "subpath": conv.workspace_subpath,
                            "agent_id": agent.id,
                            "run_id": run_id,
                        },
                        auth=self.cluster.agent_auth(),
                        timeout=15.0,
                    )
                if wt_resp.status_code >= 400:
                    raise RuntimeError(f"Worktree creation failed HTTP {wt_resp.status_code}: {wt_resp.text[:200]}")
                wt_body = wt_resp.json()
                if not wt_body.get("ok"):
                    raise RuntimeError(str(wt_body.get("detail") or "Worktree creation failed"))
                wt_sub = str(wt_body.get("worktree_subpath") or "")
                updated_ag = await self._update_and_emit(
                    agent.id, run_id, worktree_subpath=wt_sub
                )
                if updated_ag is not None:
                    agent = updated_ag

            tools_payload: list[dict[str, Any]] = list(SWARM_BOARD_TOOLS_SCHEMA)
            if conv.tools_enabled:
                for schema in WORKSPACE_TOOLS_SCHEMA:
                    fn_name = schema.get("function", {}).get("name", "")
                    if agent.readonly and fn_name in APPROVAL_REQUIRED_TOOLS:
                        continue
                    tools_payload.append(schema)
                tools_payload.extend(mcp_tools)
            if conv.web_search_enabled:
                tools_payload.extend(WEB_TOOLS_SCHEMA)

            sys_prompt = (
                f"You are a focused Splitch Swarm Worker acting as '{agent.role}'. "
                "Complete your assigned task concisely and accurately using your tools when needed. "
                "Use `board_post` to share handoffs/artifacts or `@mention` peers, and `board_read` to check updates. "
                + ("You are READ-ONLY and cannot modify files or run shell commands. " if agent.readonly else "")
                + "Return a crisp, structured summary of your findings or changes."
            )

            if resume_prompt is not None:
                history = await asyncio.to_thread(self.store.list_swarm_agent_messages, agent.id)
                openai_msgs: list[dict[str, Any]] = [{"role": "system", "content": sys_prompt}]
                for hm in history:
                    if hm.role == "user":
                        openai_msgs.append({"role": "user", "content": hm.content})
                    elif hm.role == "assistant":
                        msg_d: dict[str, Any] = {"role": "assistant", "content": hm.content or None}
                        if hm.tool_calls:
                            msg_d["tool_calls"] = hm.tool_calls
                        openai_msgs.append(msg_d)
                    elif hm.role == "tool":
                        openai_msgs.append(
                            {
                                "role": "tool",
                                "tool_call_id": hm.tool_call_id or "",
                                "name": hm.tool_name or "",
                                "content": hm.content,
                            }
                        )
                await asyncio.to_thread(
                    self.store.add_swarm_agent_message,
                    SwarmWorkerMessage(
                        id=uuid.uuid4().hex[:12],
                        agent_id=agent.id,
                        role="user",
                        content=resume_prompt,
                        created_at=time.time(),
                    ),
                )
                openai_msgs.append({"role": "user", "content": resume_prompt})
            else:
                initial_task = agent.task
                if agent.depends_on:
                    peers = await asyncio.to_thread(self.store.list_swarm_agents, run_id)
                    dep_keys = {d.lstrip("@").strip().lower() for d in agent.depends_on if d.strip()}
                    dep_peers = [
                        p
                        for p in peers
                        if p.id != agent.id
                        and (p.id.lower() in dep_keys or p.role.lower() in dep_keys)
                    ]
                    dep_events = [
                        self._ready_events[p.id]
                        for p in dep_peers
                        if p.id in self._ready_events
                    ]
                    if dep_events:
                        with contextlib.suppress(TimeoutError):
                            await asyncio.wait_for(
                                asyncio.gather(*(ev.wait() for ev in dep_events)),
                                timeout=300.0,
                            )
                    posts = await asyncio.to_thread(self.store.list_swarm_posts, run_id)
                    dep_ids = {p.id for p in dep_peers}
                    if any(self._worker_tainted.get(did, False) for did in dep_ids):
                        self._worker_tainted[agent.id] = True
                    handoffs = [
                        f"[Handoff from @{p.author_role} ({p.kind})]: {p.content}"
                        for p in posts
                        if p.author_id in dep_ids and p.kind in ("artifact", "handoff", "decision")
                    ]
                    if handoffs:
                        initial_task = f"{initial_task}\n\n" + "\n".join(handoffs[-6:])
                    await self._update_and_emit(
                        agent.id, run_id, status="running", phase="unblocked", active_tool=None
                    )

                await asyncio.to_thread(
                    self.store.add_swarm_agent_message,
                    SwarmWorkerMessage(
                        id=uuid.uuid4().hex[:12],
                        agent_id=agent.id,
                        role="user",
                        content=initial_task,
                        created_at=time.time(),
                    ),
                )
                openai_msgs = [
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": initial_task},
                ]

            wake_turns = 0
            while True:
                completed_cleanly, final_text, tps = await self._run_single_turn(
                    agent=agent,
                    conv=conv,
                    openai_msgs=openai_msgs,
                    tools_payload=tools_payload,
                    mcp_map=mcp_map,
                )
                if not completed_cleanly:
                    await self._update_and_emit(
                        agent.id,
                        run_id,
                        status="done",
                        phase="done",
                        active_tool=None,
                        result=final_text or "Reached max worker steps.",
                    )
                    return

                if not self._keep_alive_flags.get(agent.id, False) or wake_turns >= MAX_WORKER_WAKE_TURNS:
                    await self._update_and_emit(
                        agent.id,
                        run_id,
                        status="done",
                        phase="done",
                        active_tool=None,
                        result=final_text,
                        tokens_per_sec=tps,
                    )
                    return

                wake_turns += 1

                await self._update_and_emit(
                    agent.id,
                    run_id,
                    status="waiting",
                    phase="waiting for steering",
                    active_tool=None,
                    result=final_text,
                    tokens_per_sec=tps,
                )
                inbox = self._worker_inboxes.setdefault(agent.id, asyncio.Queue())
                next_msg = await inbox.get()
                if next_msg is None:
                    await self._update_and_emit(
                        agent.id,
                        run_id,
                        status="done",
                        phase="done",
                        active_tool=None,
                        result=final_text,
                    )
                    return
                await asyncio.to_thread(
                    self.store.add_swarm_agent_message,
                    SwarmWorkerMessage(
                        id=uuid.uuid4().hex[:12],
                        agent_id=agent.id,
                        role="user",
                        content=next_msg,
                        created_at=time.time(),
                    ),
                )
                openai_msgs.append({"role": "user", "content": next_msg})
        except asyncio.CancelledError:
            await self._update_and_emit(
                agent.id, run_id, status="cancelled", phase="cancelled", active_tool=None
            )
            raise
        except (httpx.HTTPError, OSError, RuntimeError, ValueError) as exc:
            await self._update_and_emit(
                agent.id, run_id, status="error", phase="error", active_tool=None, error=str(exc)
            )
        finally:
            await self.release_file_locks(run_id, agent.id)

    async def _run_single_turn(
        self,
        *,
        agent: SwarmAgentRecord,
        conv: ConversationSummary,
        openai_msgs: list[dict[str, Any]],
        tools_payload: list[dict[str, Any]],
        mcp_map: dict[str, McpServerConfig],
    ) -> tuple[bool, str, float | None]:
        run_id = agent.run_id
        sem = self._get_semaphore()
        final_text = ""
        tps: float | None = None
        sys_text = ""
        if openai_msgs and openai_msgs[0].get("role") == "system":
            sys_text = str(openai_msgs[0].get("content") or "")
        worker_pfx_hash, _ = compute_static_prefix_hash(sys_text, tools_payload)
        for rnd in range(agent.max_rounds):
                nodes_pool = (
                    {agent.node_id: self.cluster.nodes[agent.node_id]}
                    if agent.node_id and agent.node_id in self.cluster.nodes
                    else self.cluster.nodes
                )
                req_body: dict[str, Any] = {
                    "model": agent.model,
                    "messages": openai_msgs,
                    "stream": True,
                }
                if tools_payload:
                    req_body["tools"] = tools_payload

                pfx_affinity: list[str] = []
                if worker_pfx_hash:
                    for n in nodes_pool.values():
                        if n.telemetry and n.telemetry.kv_cache_keys:
                            for k in n.telemetry.kv_cache_keys:
                                if (
                                    k.startswith("pfx_")
                                    and k.endswith(f"_{worker_pfx_hash}")
                                    and k not in pfx_affinity
                                ):
                                    pfx_affinity.append(k)

                decision, skip_reasons = resolve_route(
                    endpoint="/v1/chat/completions",
                    requested_model=agent.model,
                    body=req_body,
                    nodes=nodes_pool,
                    aliases=self.cluster.aliases,
                    control=self.cluster.control,
                    guards=self.cluster.config.guards,
                    heavy_char_threshold=self.cluster.config.router.auto_heavy_char_threshold,
                    reserved_vram_mb=self.cluster.reserved_vram_mb,
                    active_model_slots=self.cluster.active_model_slots,
                    kv_affinity_keys=tuple(pfx_affinity),
                )
                if decision is None:
                    raise RuntimeError(f"No eligible node for worker '{agent.role}': {skip_reasons}")

                req_body["model"] = decision.target_model
                if (
                    rnd == 0
                    and worker_pfx_hash
                    and decision.node.telemetry is not None
                    and decision.node.telemetry.engine == "llama-server"
                    and not decision.use_strata_proxy
                ):
                    req_body["cache_prompt"] = True
                    safe_slug = (
                        "".join(
                            c if c.isalnum() or c in "._-" else "_"
                            for c in decision.target_model
                        ).strip("._")[:64]
                        or "default"
                    )
                    pfx_key = f"pfx_{safe_slug}_{worker_pfx_hash}"
                    if pfx_key in set(decision.node.telemetry.kv_cache_keys or ()):
                        with contextlib.suppress(httpx.HTTPError, OSError):
                            await self.cluster.proxy_client.post(
                                f"{decision.node.agent_url}/kv/restore",
                                json={
                                    "key": pfx_key,
                                    "model": decision.target_model,
                                    "slot_id": 0,
                                },
                                auth=self.cluster.agent_auth(),
                                timeout=8.0,
                            )
                await self._update_and_emit(
                    agent.id,
                    run_id,
                    status="running",
                    round=rnd + 1,
                    phase="thinking",
                    node_id=decision.node.node_id,
                    model=decision.target_model,
                    active_tool=None,
                )

                started = time.perf_counter()
                content_buf: list[str] = []
                reasoning_buf: list[str] = []
                tool_calls_acc: dict[int, dict[str, Any]] = {}
                approx_tokens = 0
                comp_tokens_real: int | None = None

                async with sem, self._get_node_semaphore(decision.node.node_id):
                    self.cluster.acquire_gpu_slot(
                        decision.node,
                        decision.target_model,
                        estimate_node_model_vram_mb(decision.node, decision.target_model),
                    )
                    try:
                        for attempt in range(2):
                            target_url, upstream_auth = self.cluster.resolve_upstream_target(
                                decision, "/v1/chat/completions"
                            )
                            async with self.cluster.proxy_client.stream(
                                "POST",
                                target_url,
                                json=req_body,
                                auth=upstream_auth,
                            ) as upstream:
                                if upstream.status_code >= 400:
                                    err_body = (await upstream.aread()).decode("utf-8", errors="replace")[:400]
                                    if attempt == 0:
                                        retry_body = self._adjust_reasoning(req_body, err_body)
                                        if retry_body is not None:
                                            req_body = retry_body
                                            continue
                                    raise RuntimeError(f"Upstream HTTP {upstream.status_code}: {err_body}")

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
                                    if isinstance(usage, dict) and isinstance(usage.get("completion_tokens"), int):
                                        comp_tokens_real = usage["completion_tokens"]
                                    choices = chunk.get("choices") or []
                                    if not choices:
                                        continue
                                    delta = choices[0].get("delta") or {}
                                    rc = delta.get("reasoning_content")
                                    if rc:
                                        approx_tokens += 1
                                        reasoning_buf.append(rc)
                                        self._emit(run_id, "swarm_agent_token", {"agent_id": agent.id, "kind": "reasoning", "text": rc})
                                    txt = delta.get("content")
                                    if txt:
                                        approx_tokens += 1
                                        content_buf.append(txt)
                                        self._emit(run_id, "swarm_agent_token", {"agent_id": agent.id, "kind": "token", "text": txt})
                                    for tc in delta.get("tool_calls") or []:
                                        if not isinstance(tc, dict):
                                            continue
                                        idx = int(tc.get("index", 0))
                                        slot = tool_calls_acc.setdefault(
                                            idx,
                                            {
                                                "id": tc.get("id") or f"call_{uuid.uuid4().hex[:8]}",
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
                    finally:
                        decision.node.last_splitch_work_ts = time.time()
                        self.cluster.release_gpu_slot(decision.node, decision.target_model)

                elapsed_s = max(0.01, time.perf_counter() - started)
                final_tokens = comp_tokens_real if comp_tokens_real is not None else approx_tokens
                tps = round(final_tokens / elapsed_s, 1) if final_tokens > 0 else None
                assembled_tools = [tool_calls_acc[k] for k in sorted(tool_calls_acc.keys())]
                final_text = "".join(content_buf)

                await asyncio.to_thread(
                    self.store.add_swarm_agent_message,
                    SwarmWorkerMessage(
                        id=uuid.uuid4().hex[:12],
                        agent_id=agent.id,
                        role="assistant",
                        content=final_text,
                        reasoning="".join(reasoning_buf),
                        tool_calls=assembled_tools,
                        meta={"node": decision.node.node_id, "model": decision.target_model, "tokens_per_sec": tps},
                        created_at=time.time(),
                    ),
                )

                if not assembled_tools:
                    if final_text:
                        openai_msgs.append({"role": "assistant", "content": final_text})
                    return True, final_text, tps

                openai_msgs.append(
                    {
                        "role": "assistant",
                        "content": final_text or None,
                        "tool_calls": assembled_tools,
                    }
                )

                for tc in assembled_tools:
                    t_id = tc["id"]
                    t_name = tc["function"]["name"]
                    raw_args = tc["function"]["arguments"]
                    try:
                        parsed_args = json.loads(raw_args) if raw_args else {}
                    except ValueError:
                        parsed_args = {}

                    await self._update_and_emit(
                        agent.id, run_id, phase="tool", active_tool=t_name, tokens_per_sec=tps
                    )
                    self._emit(
                        run_id,
                        "swarm_agent_tool",
                        {"agent_id": agent.id, "kind": "call", "id": t_id, "name": t_name, "arguments": parsed_args},
                    )

                    is_external_mcp = False
                    external_target: str | None = None
                    if t_name.startswith("mcp__"):
                        _mp = t_name.split("__", 2)
                        _ms = mcp_map.get(_mp[1] if len(_mp) == 3 else "")
                        if _ms and _ms.egress != "local":
                            is_external_mcp = True
                            external_target = _ms.egress_target or _ms.url or _ms.id

                    swarm_target_sandbox: str | None = None
                    if not is_external_mcp and t_name == "run_command":
                        _pnode = self._resolve_exec_node(agent, conv)
                        swarm_target_sandbox = (
                            (_pnode.telemetry.cmd_sandbox or "unknown")
                            if (_pnode is not None and _pnode.telemetry)
                            else "unknown"
                        )

                    # Swarm worker prompts (`agent.task`) are LLM-authored, never human-typed URLs.
                    swarm_tainted = (
                        self._worker_tainted.get(agent.id, False)
                        or is_turn_tainted(openai_msgs)
                    )
                    if is_tainting_tool(t_name):
                        self._worker_tainted[agent.id] = True
                    approved = True
                    if not (agent.readonly and t_name in APPROVAL_REQUIRED_TOOLS) and self._requires_tool_approval(
                        t_name,
                        parsed_args,
                        is_external_mcp=is_external_mcp,
                        conv_auto_approve=conv.auto_approve,
                        router_cfg=self.cluster.config.router,
                        has_local_file_reads=swarm_tainted,
                        turn_tainted=swarm_tainted,
                        user_mentioned_urls=set(),
                        target_sandbox=swarm_target_sandbox,
                    ):
                        approval_id = uuid.uuid4().hex[:10]
                        fut: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
                        self.pending_approvals[approval_id] = fut
                        await self._update_and_emit(
                            agent.id,
                            run_id,
                            status="waiting_approval",
                            phase="approval",
                            active_tool=t_name,
                        )
                        self._emit(
                            run_id,
                            "approval_required",
                            {
                                "approval_id": approval_id,
                                "tool_call_id": t_id,
                                "name": t_name,
                                "arguments": parsed_args,
                                "exec_node": f"EXTERNAL MCP ({external_target})" if is_external_mcp else (agent.node_id or conv.exec_node or "auto"),
                                "sandbox": swarm_target_sandbox,
                                "swarm_agent_id": agent.id,
                                "swarm_role": agent.role,
                            },
                        )
                        try:
                            approved = await asyncio.wait_for(fut, timeout=300.0)
                        except TimeoutError:
                            approved = False
                        finally:
                            self.pending_approvals.pop(approval_id, None)
                        await self._update_and_emit(
                            agent.id, run_id, status="running", phase="tool", active_tool=t_name
                        )

                    if not approved:
                        tool_ok, tool_out, tool_meta = False, "Tool execution denied by user.", {}
                    else:
                        tool_ok, tool_out, tool_meta = await self._execute_worker_tool(
                            agent=agent,
                            conv=conv,
                            t_name=t_name,
                            parsed_args=parsed_args,
                            mcp_map=mcp_map,
                        )

                    await asyncio.to_thread(
                        self.store.add_swarm_agent_message,
                        SwarmWorkerMessage(
                            id=uuid.uuid4().hex[:12],
                            agent_id=agent.id,
                            role="tool",
                            content=tool_out,
                            tool_call_id=t_id,
                            tool_name=t_name,
                            meta={"ok": tool_ok, **tool_meta},
                            created_at=time.time(),
                        ),
                    )
                    self._emit(
                        run_id,
                        "swarm_agent_tool",
                        {"agent_id": agent.id, "kind": "result", "id": t_id, "name": t_name, "ok": tool_ok, "output": tool_out},
                    )
                    openai_msgs.append(
                        {"role": "tool", "tool_call_id": t_id, "name": t_name, "content": tool_out}
                    )

        return False, final_text, tps
