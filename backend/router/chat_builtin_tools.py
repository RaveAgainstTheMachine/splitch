"""Built-in chat tool execution (web, memory, discovery, artifacts, steps, swarm, media, MCP, agent)."""

from __future__ import annotations

import asyncio
import json
import secrets
import time
import uuid
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from fastapi import HTTPException

from backend.router.chat_context import (
    MEMORY_TOOL_NAMES,
    execute_discovery_tool,
    execute_memory_tool,
    norm_ws_key,
)
from backend.router.chat_context import sse_event as _sse
from backend.router.chat_mcp import call_mcp_tool as _call_mcp_tool
from backend.router.chat_mcp import resolve_exec_node
from backend.router.chat_store import APPROVAL_REQUIRED_TOOLS, ChatStore
from backend.router.media_api import MediaService
from backend.router.memory_store import MemoryStore
from backend.router.swarm import SwarmManager
from backend.router.telemetry import ClusterState
from backend.router.web_search import execute_web_fetch, execute_web_search
from backend.shared.models import (
    AgentStepItem,
    ChatMessageRecord,
    ConversationSummary,
    McpServerConfig,
    MediaGenerateRequest,
    MemoryCreateRequest,
    NodeStatus,
    SkillItem,
    SwarmRunRecord,
)
from backend.shared.secrets import sign_tool_approval_ed25519
from backend.shared.security import sign_tool_approval


@dataclass
class ToolExecOutcome:
    """Mutable outcome populated by `execute_chat_tool_call`."""

    ok: bool = False
    output: str = ""
    diff: str | None = None
    verification: dict | None = None
    sandbox: str | None = None
    media_url: str | None = None
    media_kind: str | None = None
    pause_after_round: bool = False
    active_swarm_run: SwarmRunRecord | None = None
    turn_mutated_files: list[str] | None = None
    turn_verifications: list[dict[str, Any]] | None = None
    walkthrough_written: bool = False


async def _handle_remember_shortcut(
    *,
    conv_id: str,
    conv: ConversationSummary,
    stripped_req: str,
    store: ChatStore,
    mem_store: MemoryStore,
) -> list[bytes]:
    """Handle `/remember <fact>` (or `/remember global <fact>`) without hitting an LLM."""
    fact_raw = stripped_req[len("/remember") :].strip()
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
    return [_sse("token", {"text": reply_txt}), _sse("done", {"message": asst_msg.model_dump()})]


async def _execute_media_tool(
    *,
    t_name: str,
    parsed_args: dict[str, Any],
    media_service: MediaService | None,
) -> tuple[bool, str, str | None, str | None]:
    """Execute `generate_image` or `generate_video` via MediaService."""
    if media_service is None:
        return False, "Media generation service is not configured.", None, None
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
            out = json.dumps(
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
            return True, out, m_job.file_url, m_job.kind
        return False, f"Media generation failed: {m_job.error or 'unknown error'}", None, None
    except HTTPException as exc:
        return False, f"Media generation unavailable: {exc.detail}", None, None
    except (httpx.HTTPError, OSError, RuntimeError, ValueError, TypeError) as exc:
        return False, f"Media generation error: {exc}", None, None


async def _execute_workspace_agent_tool(
    *,
    cluster: ClusterState,
    active_conv: ConversationSummary,
    conv: ConversationSummary,
    t_name: str,
    parsed_args: dict[str, Any],
) -> tuple[bool, str, str | None, dict[str, Any] | None, str | None]:
    """Sign and dispatch a workspace tool call to the target splitch-agent node."""
    exec_node = resolve_exec_node(cluster, active_conv.exec_node)
    if not exec_node or not exec_node.online:
        bound_id = (active_conv.exec_node or conv.exec_node or "").strip()
        if bound_id:
            return (
                False,
                f"Bound workspace node '{bound_id}' is offline — tool execution paused (no cross-node fallback).",
                None,
                None,
                None,
            )
        return False, "No online workspace node is available.", None, None, None
    try:
        approval_nonce = secrets.token_hex(8)
        target_node = (
            exec_node.telemetry.node_id
            if exec_node.telemetry and exec_node.telemetry.node_id
            else exec_node.node_id
        )
        tool_headers: dict[str, str] = {
            "X-Splitch-Router-Approved": "1",
            "X-Splitch-Approval-Nonce": approval_nonce,
            "X-Splitch-Approval-Node": target_node,
        }
        if cluster.router_private_key is not None:
            ts_hdr, sig_hdr = sign_tool_approval_ed25519(
                cluster.router_private_key,
                t_name,
                parsed_args,
                conv.workspace_subpath,
                nonce=approval_nonce,
                target_node_id=target_node,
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
                target_node_id=target_node,
            )
            tool_headers["X-Splitch-Approval-Ts"] = ts_hdr
            tool_headers["X-Splitch-Approval-Sig"] = sig_hdr
        async with cluster.agent_http(timeout=25.0) as http:
            r = await http.post(
                f"{exec_node.agent_url}/tools/execute",
                headers=tool_headers,
                timeout=25.0,
                json={
                    "tool": t_name,
                    "arguments": parsed_args,
                    "workspace_subpath": conv.workspace_subpath,
                },
            )
            if r.status_code == 200:
                body = r.json()
                return (
                    bool(body.get("ok", False)),
                    str(body.get("output", "")),
                    body.get("diff"),
                    body.get("verification"),
                    body.get("sandbox"),
                )
            return False, f"HTTP {r.status_code}: {r.text[:300]}", None, None, None
    except httpx.HTTPError as exc:
        return False, f"Agent tool call failed: {exc}", None, None, None


async def execute_chat_tool_call(
    *,
    t_name: str,
    parsed_args: dict[str, Any],
    approved: bool,
    conv_id: str,
    conv: ConversationSummary,
    active_conv: ConversationSummary,
    cluster: ClusterState,
    store: ChatStore,
    mem_store: MemoryStore,
    swarm_mgr: SwarmManager,
    media_service: MediaService | None,
    data_dir: Path,
    skills_dir: Path,
    eff_skills: list[SkillItem],
    mcp_map: dict[str, McpServerConfig],
    mcp_tools_only: list[dict[str, Any]],
    exec_node: NodeStatus | None,
    drain_swarm: Callable[[str], list[bytes]],
    outcome: ToolExecOutcome,
    parent_tainted: bool = False,
) -> AsyncGenerator[bytes, None]:
    """Execute one approved tool call, yielding incremental SSE frames into `outcome`."""
    if not approved:
        outcome.output = "Tool execution denied by user."
        outcome.ok = False
    elif (
        active_conv.agent_mode == "plan"
        and t_name in APPROVAL_REQUIRED_TOOLS
    ):
        outcome.ok = False
        outcome.output = (
            f"Tool '{t_name}' is disabled in Plan Mode (read-only). "
            "Switch to Build Mode or call write_artifact(kind='plan', request_approval=True)."
        )
    elif t_name == "web_search":
        outcome.ok, outcome.output = await execute_web_search(
            str(parsed_args.get("query", "")),
            int(parsed_args.get("max_results") or 6),
        )
    elif t_name == "web_fetch":
        outcome.ok, outcome.output = await execute_web_fetch(
            str(parsed_args.get("url", ""))
        )
    elif t_name in MEMORY_TOOL_NAMES:
        outcome.ok, outcome.output = await execute_memory_tool(
            t_name,
            parsed_args,
            memory_store=mem_store,
            conv=active_conv,
            ws_key=norm_ws_key(active_conv.workspace_subpath),
            cluster=cluster,
        )
    elif t_name in ("vault_search", "vault_read", "vault_write", "vault_add_todo"):
        if not active_conv.vault_enabled:
            outcome.ok = False
            outcome.output = "Knowledge Vault is disabled for this conversation (enable Vault in Controls)."
        else:
            from backend.router.vault_kb import execute_vault_tool

            outcome.ok, outcome.output = await execute_vault_tool(t_name, parsed_args)
    elif t_name in ("suggest_mcp", "suggest_skill"):
        try:
            outcome.ok, outcome.output = await execute_discovery_tool(
                t_name,
                parsed_args,
                data_dir=data_dir,
                skills_dir=skills_dir,
                mcp_map=mcp_map,
                eff_skills=eff_skills,
            )
        except Exception as exc:  # noqa: BLE001
            outcome.ok = False
            outcome.output = f"Discovery tool error ({t_name}): {exc}"
    elif t_name == "write_artifact":
        raw_content = str(parsed_args.get("content") or "")
        if not raw_content.strip():
            outcome.ok = False
            outcome.output = "Artifact content cannot be empty."
        else:
            kind_str = str(parsed_args.get("kind") or "report")
            if kind_str == "walkthrough":
                outcome.walkthrough_written = True
                if "## Harness Verification Receipt" not in raw_content:
                    mut_files = list(outcome.turn_mutated_files or [])
                    ver_items = list(outcome.turn_verifications or [])
                    receipt_lines = [
                        "",
                        "---",
                        "",
                        "## Harness Verification Receipt",
                        "",
                        f"- **Mutated files ({len(mut_files)}):** "
                        + (", ".join(f"`{f}`" for f in mut_files) if mut_files else "none recorded"),
                    ]
                    if ver_items:
                        receipt_lines.append("- **Post-edit checks:**")
                        for v in ver_items:
                            mark = "PASS" if v.get("ok") else "FAIL"
                            f_lbl = v.get("file") or "file"
                            chk = v.get("checker") or "check"
                            out_s = str(v.get("output") or "").strip().replace("\n", " ")[:160]
                            receipt_lines.append(f"  - `{f_lbl}` ({chk}): **{mark}**" + (f" — {out_s}" if out_s else ""))
                    else:
                        receipt_lines.append("- **Post-edit checks:** none executed")
                    raw_content = raw_content.rstrip() + "\n" + "\n".join(receipt_lines) + "\n"
            req_approval = bool(parsed_args.get("request_approval", False))
            art = await asyncio.to_thread(
                store.upsert_artifact,
                conversation_id=conv_id,
                slug=str(parsed_args.get("slug") or "artifact.md"),
                title=str(parsed_args.get("title") or "Artifact"),
                kind=kind_str,
                content=raw_content,
                summary=str(parsed_args.get("summary") or ""),
                status=("awaiting_approval" if req_approval else "draft"),
            )
            yield _sse("artifact_updated", art.model_dump(mode="json"))
            outcome.ok = True
            outcome.output = json.dumps(
                {
                    "ok": True,
                    "id": art.id,
                    "slug": art.slug,
                    "version": art.current_version,
                    "status": art.status,
                }
            )
            if req_approval:
                outcome.pause_after_round = True
    elif t_name == "update_steps":
        raw_steps = parsed_args.get("steps")
        if not isinstance(raw_steps, list):
            outcome.ok = False
            outcome.output = "Missing 'steps' list for update_steps."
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
            all_terminal = (
                bool(step_items)
                and all(s.status in ("done", "skipped") for s in step_items)
                and any(s.status == "done" for s in step_items)
            )
            mutated_files = list(outcome.turn_mutated_files or [])
            resp_payload: dict[str, Any] = {"ok": True, "count": len(step_items)}
            if all_terminal and mutated_files and not outcome.walkthrough_written:
                resp_payload["walkthrough_recommended"] = True
                resp_payload["hint"] = (
                    "All steps are complete after editing files. Call "
                    "write_artifact(slug='walkthrough.md', kind='walkthrough', ...) "
                    "to summarize changes and verification."
                )
            outcome.ok = True
            outcome.output = json.dumps(resp_payload)
    elif t_name == "spawn_agent":
        if not active_conv.swarm_enabled:
            outcome.ok = False
            outcome.output = "Swarm orchestration is disabled for this conversation."
        else:
            if outcome.active_swarm_run is None:
                outcome.active_swarm_run = await swarm_mgr.start_run(active_conv)
                for pkt in drain_swarm(outcome.active_swarm_run.id):
                    yield pkt
            try:
                w_agent = await swarm_mgr.spawn_worker(
                    run_id=outcome.active_swarm_run.id,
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
                    parent_tainted=parent_tainted,
                )
            except ValueError as exc:
                outcome.ok = False
                outcome.output = str(exc)
            else:
                for pkt in drain_swarm(outcome.active_swarm_run.id):
                    yield pkt
                outcome.ok = True
                outcome.output = json.dumps(
                    {
                        "ok": True,
                        "run_id": outcome.active_swarm_run.id,
                        "agent_id": w_agent.id,
                        "role": w_agent.role,
                        "status": w_agent.status,
                    }
                )
    elif t_name == "wait_agents":
        if outcome.active_swarm_run is None:
            outcome.ok = False
            outcome.output = "No active swarm run in this turn."
        else:
            raw_ids = parsed_args.get("agent_ids")
            id_list = [str(x) for x in raw_ids] if isinstance(raw_ids, list) else None
            timeout_s = float(parsed_args.get("timeout_s") or 180.0)
            wait_task = asyncio.create_task(
                swarm_mgr.wait_agents(
                    outcome.active_swarm_run.id, agent_ids=id_list, timeout_s=timeout_s
                )
            )
            q_swarm = swarm_mgr.get_queue(outcome.active_swarm_run.id)
            while not wait_task.done():
                try:
                    ev, pl = await asyncio.wait_for(q_swarm.get(), timeout=0.15)
                    yield _sse(ev, pl)
                except TimeoutError:
                    continue
            for pkt in drain_swarm(outcome.active_swarm_run.id):
                yield pkt
            finished_agents = await wait_task
            outcome.ok = True
            outcome.output = json.dumps(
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
        if outcome.active_swarm_run is None:
            outcome.ok = True
            outcome.output = "[]"
        else:
            cur_agents = await asyncio.to_thread(
                store.list_swarm_agents, outcome.active_swarm_run.id
            )
            outcome.ok = True
            outcome.output = json.dumps([a.model_dump() for a in cur_agents])
    elif t_name == "cancel_agent":
        aid = str(parsed_args.get("agent_id") or "").strip()
        if outcome.active_swarm_run is None:
            outcome.ok = False
            outcome.output = "No active swarm run in this turn."
        else:
            existing_ag = await asyncio.to_thread(store.get_swarm_agent, aid)
            if existing_ag is None or existing_ag.run_id != outcome.active_swarm_run.id:
                outcome.ok = False
                outcome.output = f"Swarm agent '{aid}' not found in active swarm run."
            else:
                c_agent = await swarm_mgr.cancel_agent(aid)
                for pkt in drain_swarm(outcome.active_swarm_run.id):
                    yield pkt
                outcome.ok = c_agent is not None
                outcome.output = (
                    json.dumps({"ok": True, "agent_id": aid, "status": c_agent.status})
                    if c_agent
                    else f"Swarm agent '{aid}' not found."
                )
    elif t_name in ("generate_image", "generate_video"):
        outcome.ok, outcome.output, outcome.media_url, outcome.media_kind = (
            await _execute_media_tool(
                t_name=t_name,
                parsed_args=parsed_args,
                media_service=media_service,
            )
        )
    elif t_name.startswith("mcp__"):
        parts = t_name.split("__", 2)
        srv_id = parts[1] if len(parts) == 3 else ""
        real_tool = parts[2] if len(parts) == 3 else t_name
        srv_cfg = mcp_map.get(srv_id)
        if not srv_cfg:
            outcome.output = f"MCP server '{srv_id}' not enabled for this chat."
            outcome.ok = False
        else:
            outcome.output = await _call_mcp_tool(
                srv_cfg,
                real_tool,
                parsed_args,
                active_conv.workspace_subpath,
                vault=cluster.vault,
                exec_node=exec_node,
                cluster=cluster,
            )
            outcome.ok = not outcome.output.startswith("MCP error:")
    else:
        (
            outcome.ok,
            outcome.output,
            outcome.diff,
            outcome.verification,
            outcome.sandbox,
        ) = await _execute_workspace_agent_tool(
            cluster=cluster,
            active_conv=active_conv,
            conv=conv,
            t_name=t_name,
            parsed_args=parsed_args,
        )
