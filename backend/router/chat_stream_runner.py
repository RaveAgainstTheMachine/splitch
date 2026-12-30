"""SSE chat streaming, tool-round orchestration, and HITL approval runner."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import time
import uuid
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import httpx
from fastapi import HTTPException

from backend.router.chat_builtin_tools import (  # noqa: F401
    ToolExecOutcome,
    _execute_media_tool,
    _execute_workspace_agent_tool,
    _handle_remember_shortcut,
    execute_chat_tool_call,
)
from backend.router.chat_context import (
    adjust_reasoning_effort_on_error as _adjust_reasoning_effort_on_error,
)
from backend.router.chat_context import (
    extract_user_urls as _extract_user_urls,
)
from backend.router.chat_context import (
    is_tainting_tool as _is_tainting_tool,
)
from backend.router.chat_context import (
    is_turn_tainted as _is_turn_tainted,
)
from backend.router.chat_context import (
    norm_ws_key,
    prepare_chat_turn,
    run_compaction,
)
from backend.router.chat_context import (
    requires_tool_approval as _requires_tool_approval,
)
from backend.router.chat_context import (
    sse_event as _sse,
)
from backend.router.chat_mcp import resolve_exec_node
from backend.router.chat_store import APPROVAL_REQUIRED_TOOLS, ChatStore
from backend.router.kv_api import migrate_kv_snapshot
from backend.router.media_api import MediaService
from backend.router.memory_distiller import MemoryDistillScheduler
from backend.router.memory_store import MemoryStore
from backend.router.policy import (
    _request_has_images,
    estimate_node_model_vram_mb,
    resolve_route,
)
from backend.router.swarm import SwarmManager
from backend.router.telemetry import ClusterState
from backend.router.vision_relay import run_vision_relay
from backend.shared.log_compressor import (
    compress_tool_output,
    decay_stale_tool_outputs,
    truncate_structured_output,
)
from backend.shared.models import (
    ChatMessageRecord,
    ChatSendRequest,
    ConversationSummary,
    SwarmRunRecord,
    TraceEntry,
)
from backend.shared.tasks import spawn_bg
from backend.shared.tool_arg_repair import parse_and_repair_tool_args

PARALLEL_READONLY_TOOLS = frozenset(
    {
        "list_dir",
        "read_file",
        "grep_search",
        "memory_search",
        "vault_search",
        "vault_read",
        "web_search",
        "list_agents",
    }
)
_MUTATING_WORKSPACE_TOOL_NAMES = frozenset({"write_file", "edit_file", "run_command"})
_PARALLEL_TOOL_CONCURRENCY = 6


def _select_kv_slot(
    cluster: ClusterState,
    node: Any,
    conv_id: str,
    target_model: str,
) -> tuple[int, tuple[str, str] | None]:
    """
    Pick a KV slot `0..slots_total-1` on `node` for `(conv_id, target_model)`.
    Returns `(slot_id, evicted_prev_entry)` where `evicted_prev_entry` is `(prev_conv_id, prev_model)`
    when an existing slot must be paged out, or None when reusing the same conversation's slot or a free slot.
    """
    slots_total = max(1, int(getattr(getattr(node, "telemetry", None), "kv_slots_total", 1) or 1))
    slot_map: dict[str, dict[int, tuple[str, str, int]]] = (
        getattr(cluster, "_kv_slot_map", None) or {}
    )
    cluster._kv_slot_map = slot_map
    node_slots = slot_map.setdefault(node.node_id, {})

    def _next_seq() -> int:
        seq = int(getattr(cluster, "_kv_slot_seq", 0)) + 1
        cluster._kv_slot_seq = seq
        return seq

    kv_map: dict[str, tuple[str, str]] | None = getattr(cluster, "_last_kv_conv_by_node", None)
    if slots_total == 1 and kv_map and node.node_id in kv_map:
        legacy_cid, legacy_mid = kv_map[node.node_id]
        cur = node_slots.get(0)
        if cur is None or cur[0] != legacy_cid or cur[1] != legacy_mid:
            node_slots[0] = (legacy_cid, legacy_mid, _next_seq())

    # 1. Reuse existing warm slot if this conversation is already resident on this node
    for sid, (cid, mid, _seq) in list(node_slots.items()):
        if sid < slots_total and cid == conv_id and mid == target_model:
            node_slots[sid] = (conv_id, target_model, _next_seq())
            return sid, (cid, mid)

    # 2. Pick an unused slot if capacity remains
    for sid in range(slots_total):
        if sid not in node_slots:
            node_slots[sid] = (conv_id, target_model, _next_seq())
            return sid, None

    # 3. Evict LRU slot
    valid_sids = [sid for sid in node_slots if sid < slots_total]
    lru_sid = min(valid_sids, key=lambda sid: node_slots[sid][2]) if valid_sids else 0
    prev_cid, prev_mid, _ = node_slots[lru_sid]
    node_slots[lru_sid] = (conv_id, target_model, _next_seq())
    return lru_sid, (prev_cid, prev_mid)


async def stream_chat_events(
    *,
    conv_id: str,
    conv: ConversationSummary,
    req: ChatSendRequest,
    user_msg: ChatMessageRecord,
    cluster: ClusterState,
    store: ChatStore,
    mem_store: MemoryStore,
    swarm_mgr: SwarmManager,
    distill_scheduler: MemoryDistillScheduler,
    media_service: MediaService | None,
    data_dir: Path,
    skills_dir: Path,
    scopes_file: Path,
    pending_approvals: dict[str, asyncio.Future[bool]],
) -> AsyncGenerator[bytes, None]:
    yield _sse("user_saved", user_msg.model_dump())

    stripped_req = req.content.strip()
    if stripped_req == "/remember" or stripped_req.startswith("/remember "):
        for pkt in await _handle_remember_shortcut(
            conv_id=conv_id,
            conv=conv,
            stripped_req=stripped_req,
            store=store,
            mem_store=mem_store,
        ):
            yield pkt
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
    # follow-ups ("Continue", "enabled") once a session has escalated to `heavy`/`coder`,
    # unless the current turn includes images and a `vision` alias is available.
    effective_requested_model = conv.model
    has_turn_images = any(
        isinstance(m, dict)
        and isinstance(m.get("content"), list)
        and any(
            isinstance(p, dict) and p.get("type") in ("image_url", "image", "input_image")
            for p in m["content"]
        )
        for m in openai_msgs[-2:]
    )
    if has_turn_images and conv.model.strip() in ("auto", "splitch/auto", "") and "vision" in cluster.aliases:
        effective_requested_model = "vision"
    elif conv.model.strip() in ("auto", "splitch/auto", "") and "heavy" in cluster.aliases:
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
    total_loop_guard_rounds = 0
    disable_tools_next_round = False
    turn_read_local = _is_turn_tainted(openai_msgs)
    user_mentioned_urls: set[str] = set()
    for _m in openai_msgs:
        if _m.get("role") == "user" and isinstance(_m.get("content"), str):
            user_mentioned_urls.update(_extract_user_urls(_m["content"]))
    blocked_count = 0
    verified_edits = 0
    turn_checkpoint: dict[str, Any] | None = None
    turn_checkpoint_attempted = False
    turn_mutated_files: list[str] = []
    turn_verifications: list[dict[str, Any]] = []
    walkthrough_written = False
    tool_schema_by_name: dict[str, dict[str, Any]] = {
        str(s.get("function", {}).get("name") or ""): s
        for s in (tools_payload or [])
        if isinstance(s, dict) and isinstance(s.get("function"), dict)
    }

    async def _ensure_turn_checkpoint() -> None:
        nonlocal turn_checkpoint, turn_checkpoint_attempted
        if turn_checkpoint_attempted:
            return
        turn_checkpoint_attempted = True
        ckpt_node = resolve_exec_node(cluster, active_conv.exec_node)
        if ckpt_node is None or not ckpt_node.online:
            return
        with contextlib.suppress(httpx.HTTPError, OSError, ValueError):
            async with cluster.agent_http(timeout=5.0) as http:
                r = await http.post(
                    f"{ckpt_node.agent_url}/workspace/git/checkpoint/create",
                    json={"subpath": active_conv.workspace_subpath},
                    timeout=5.0,
                )
            if r.status_code == 200:
                body = r.json()
                if body.get("ok") and body.get("is_git_repo") and body.get("head_sha"):
                    turn_checkpoint = {
                        "node_id": ckpt_node.node_id,
                        "workspace_subpath": active_conv.workspace_subpath,
                        "head_sha": body["head_sha"],
                        "stash_sha": body.get("stash_sha") or "",
                        "existing_untracked": list(body.get("existing_untracked") or []),
                        "created_at": body.get("created_at") or time.time(),
                        "touched_files": [],
                        "undone": False,
                    }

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
            round_messages = openai_msgs
            if _round >= 1:
                round_messages, _decayed_n = decay_stale_tool_outputs(round_messages)
                req_body["messages"] = round_messages
            if tools_payload and not disable_tools_next_round:
                req_body["tools"] = tools_payload
            elif disable_tools_next_round:
                round_messages = [
                    *round_messages,
                    {
                        "role": "system",
                        "content": (
                            "Tool calling is disabled for this final response. Do NOT emit "
                            "<tool_call> tags or XML; provide a concise plain-text answer "
                            "based only on the tool results already observed."
                        ),
                    },
                ]
                req_body["messages"] = round_messages

            exclude_nodes: set[str] = set()
            max_failovers = max(2, len(cluster.nodes) + 1)
            upstream_ok = False
            compacted_on_overflow = False
            last_err_msg = ""

            prefix_hash = getattr(turn, "static_prefix_hash", "") or ""
            prefix_tokens = int(getattr(turn, "static_prefix_tokens", 0) or 0)
            hot_kv_map: dict[str, tuple[str, str]] | None = getattr(
                cluster, "_last_kv_conv_by_node", None
            )
            post_compact_convs: set[str] = getattr(
                cluster, "_kv_post_compact_convs", None
            ) or set()
            skip_stale_conv_kv = conv_id in post_compact_convs
            if skip_stale_conv_kv and _round == 0:
                post_compact_convs.discard(conv_id)

            for _failover_idx in range(max_failovers):
                kv_affinity_list: list[str] = []
                if not skip_stale_conv_kv:
                    kv_affinity_list.append(f"conv_{conv_id}")
                if prefix_hash:
                    for n in cluster.nodes.values():
                        if n.telemetry and n.telemetry.kv_cache_keys:
                            for k in n.telemetry.kv_cache_keys:
                                if (
                                    k.startswith("pfx_")
                                    and k.endswith(f"_{prefix_hash}")
                                    and k not in kv_affinity_list
                                ):
                                    kv_affinity_list.append(k)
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
                    kv_affinity_keys=tuple(kv_affinity_list),
                    hot_kv_by_node=None if skip_stale_conv_kv else hot_kv_map,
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

                vision_relay_info: dict[str, Any] | None = None
                if _round == 0 and _request_has_images(req_body):
                    t_snap = decision.node.telemetry
                    target_obj = (
                        next(
                            (
                                m
                                for m in (*t_snap.models, *t_snap.strata_models, *t_snap.mlx_models)
                                if m.id == decision.target_model
                            ),
                            None,
                        )
                        if t_snap
                        else None
                    )
                    if target_obj is not None and "vision" not in (target_obj.capabilities or []):
                        prior_vision_descs: dict[str, str] = {}
                        for hm in getattr(turn, "history_messages", ()) or ():
                            hm_meta = getattr(hm, "meta", None) or {}
                            vd = hm_meta.get("vision_descriptions")
                            if isinstance(vd, dict):
                                for k, v in vd.items():
                                    if isinstance(k, str) and isinstance(v, str) and v.strip():
                                        prior_vision_descs[k] = v.strip()
                        relay = await run_vision_relay(
                            cluster,
                            openai_msgs,
                            prior_descriptions=prior_vision_descs,
                        )
                        if relay is not None and relay.relayed:
                            openai_msgs[:] = relay.rewritten_messages
                            req_body["messages"] = openai_msgs
                            turn_read_local = True
                            vision_relay_info = {
                                "vision_node": relay.vision_node,
                                "vision_model": relay.vision_model,
                                "duration_ms": relay.duration_ms,
                                "preview": relay.description[:280],
                                "vision_descriptions": relay.descriptions_by_fingerprint,
                            }
                            yield _sse("vision_relay", vision_relay_info)
                        else:
                            yield _sse(
                                "error",
                                {
                                    "message": (
                                        f"No vision-capable model is available "
                                        f"('{decision.node.node_id}/{decision.target_model}' lacks "
                                        f"vision/mmproj support). Download the matching mmproj-*.gguf "
                                        f"into your models directory or select a multimodal model."
                                    )
                                },
                            )
                            return

                req_body["model"] = decision.target_model
                is_llama_primary = (
                    decision.node.telemetry is not None
                    and decision.node.telemetry.engine == "llama-server"
                    and not decision.use_strata_proxy
                )
                kv_restored_info: dict[str, Any] | None = None
                chosen_kv_slot_id = 0
                if is_llama_primary and _round == 0:
                    chosen_kv_slot_id, prev_entry = _select_kv_slot(
                        cluster, decision.node, conv_id, decision.target_model
                    )
                    req_body["cache_prompt"] = True
                    req_body["id_slot"] = chosen_kv_slot_id
                    kv_map: dict[str, tuple[str, str]] = getattr(
                        cluster, "_last_kv_conv_by_node", None
                    ) or {}
                    cluster._last_kv_conv_by_node = kv_map
                    if prev_entry is None and chosen_kv_slot_id == 0:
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
                                    "slot_id": chosen_kv_slot_id,
                                },
                                auth=cluster.agent_auth(),
                                timeout=8.0,
                            )
                    if prev_entry is None or prev_entry[0] != conv_id or skip_stale_conv_kv:
                        known_keys = set(decision.node.telemetry.kv_cache_keys or ())
                        conv_key = f"conv_{conv_id}"
                        migrated_from_node: str | None = None
                        if not skip_stale_conv_kv and conv_key not in known_keys:
                            for donor in cluster.nodes.values():
                                if (
                                    donor.node_id == decision.node.node_id
                                    or not donor.online
                                    or donor.telemetry is None
                                    or donor.telemetry.engine != "llama-server"
                                ):
                                    continue
                                if conv_key not in (donor.telemetry.kv_cache_keys or ()):
                                    continue
                                mig_res = await migrate_kv_snapshot(
                                    cluster,
                                    source_node_id=donor.node_id,
                                    target_node_id=decision.node.node_id,
                                    key=conv_key,
                                    model=decision.target_model,
                                    timeout_s=10.0,
                                )
                                if mig_res.ok:
                                    known_keys.add(conv_key)
                                    migrated_from_node = donor.node_id
                                    break
                        safe_slug = (
                            "".join(
                                c if c.isalnum() or c in "._-" else "_"
                                for c in decision.target_model
                            ).strip("._")[:64]
                            or "default"
                        )
                        pfx_key = f"pfx_{safe_slug}_{prefix_hash}" if prefix_hash else ""
                        cand_list: list[tuple[str, str]] = []
                        if not skip_stale_conv_kv:
                            cand_list.append((conv_key, "conv"))
                        if pfx_key:
                            cand_list.append((pfx_key, "prefix"))
                        cand_list.append((f"evict_{safe_slug}_slot0", "evict"))
                        for cand_key, cand_kind in cand_list:
                            if cand_key not in known_keys:
                                continue
                            with contextlib.suppress(httpx.HTTPError, OSError, ValueError):
                                r_kv = await cluster.proxy_client.post(
                                    f"{decision.node.agent_url}/kv/restore",
                                    json={
                                        "key": cand_key,
                                        "model": decision.target_model,
                                        "slot_id": chosen_kv_slot_id,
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
                                            "kind": cand_kind,
                                            "slot_id": chosen_kv_slot_id,
                                            "n_tokens": kv_body.get("n_tokens", 0),
                                            "elapsed_ms": kv_body.get("elapsed_ms", 0.0),
                                        }
                                        if migrated_from_node and cand_key == conv_key:
                                            kv_restored_info["migrated_from"] = migrated_from_node
                                        break
                    kv_map[decision.node.node_id] = (conv_id, decision.target_model)

                meta_payload: dict[str, Any] = {
                    "node": decision.node.node_id,
                    "model": decision.target_model,
                    "fallback_reason": decision.fallback_reason,
                    "round": _round + 1,
                    "max_rounds": max_rounds,
                }
                if decision.kv_affinity_hit:
                    meta_payload["kv_affinity_hit"] = decision.kv_affinity_hit
                if kv_restored_info:
                    meta_payload["kv_cache"] = kv_restored_info
                if vision_relay_info:
                    meta_payload["vision_relay"] = vision_relay_info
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
                                            turn = rebuilt_turn
                                            openai_msgs = rebuilt_turn.openai_msgs
                                            req_body["messages"] = openai_msgs
                                            skip_stale_conv_kv = True
                                            post_compact_convs.discard(conv_id)
                                            retry_next_node = True
                                            break
                                    except HTTPException:
                                        pass
                                last_err_msg = f"Upstream HTTP {status_code}: {err_body}"
                                if status_code in (502, 503, 504):
                                    exclude_nodes.add(decision.node.node_id)
                                    retry_next_node = True
                                    break
                                spawn_bg(
                                    cluster.record_trace(
                                        TraceEntry(
                                            id=uuid.uuid4().hex[:10],
                                            timestamp=time.time(),
                                            endpoint="/api/chat/send",
                                            requested_model=conv.model,
                                            resolved_node=decision.node.node_id,
                                            resolved_model=decision.target_model,
                                            fallback_reason=last_err_msg[:240],
                                            status_code=status_code,
                                            duration_ms=round(
                                                (time.perf_counter() - started) * 1000.0, 1
                                            ),
                                        )
                                    )
                                )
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
                err_msg = last_err_msg or "Upstream request failed"
                spawn_bg(
                    cluster.record_trace(
                        TraceEntry(
                            id=uuid.uuid4().hex[:10],
                            timestamp=time.time(),
                            endpoint="/api/chat/send",
                            requested_model=conv.model,
                            resolved_node=decision.node.node_id,
                            resolved_model=decision.target_model,
                            fallback_reason=err_msg[:240],
                            status_code=status_code if status_code >= 400 else 502,
                            duration_ms=round((time.perf_counter() - started) * 1000.0, 1),
                        )
                    )
                )
                yield _sse("error", {"message": err_msg})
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

            spawn_bg(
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
            if vision_relay_info:
                assistant_meta["vision_relay"] = vision_relay_info
            if decision.kv_affinity_hit:
                assistant_meta["kv_affinity_hit"] = decision.kv_affinity_hit
            assistant_meta["rules_audit"] = turn_rules_audit.model_copy(
                update={
                    "blocked_count": blocked_count,
                    "verified_edits": verified_edits,
                }
            ).model_dump()
            if not assembled_tools and turn_checkpoint is not None and turn_mutated_files:
                assistant_meta["turn_checkpoint"] = {
                    **turn_checkpoint,
                    "touched_files": list(turn_mutated_files),
                }
            raw_kv_min = os.environ.get("SPLITCH_KV_SAVE_MIN_TOKENS", "1024").strip()
            try:
                kv_save_min_tokens = max(128, int(raw_kv_min or "1024"))
            except ValueError:
                kv_save_min_tokens = 1024
            raw_pfx_min = os.environ.get("SPLITCH_KV_PREFIX_MIN_TOKENS", "512").strip()
            try:
                kv_pfx_min_tokens = max(128, int(raw_pfx_min or "512"))
            except ValueError:
                kv_pfx_min_tokens = 512

            if is_llama_primary and not assembled_tools:
                _kv_node_url = decision.node.agent_url
                _kv_model = decision.target_model
                _kv_conv_id = conv_id
                _safe_slug = (
                    "".join(
                        c if c.isalnum() or c in "._-" else "_"
                        for c in decision.target_model
                    ).strip("._")[:64]
                    or "default"
                )
                _pfx_key = f"pfx_{_safe_slug}_{prefix_hash}" if prefix_hash else ""
                _known_keys = set(
                    (decision.node.telemetry.kv_cache_keys or ())
                    if decision.node.telemetry
                    else ()
                )
                save_conv = final_prompt_tokens >= kv_save_min_tokens
                save_pfx = (
                    bool(_pfx_key)
                    and final_prompt_tokens >= kv_save_min_tokens
                    and prefix_tokens >= kv_pfx_min_tokens
                    and _pfx_key not in _known_keys
                )
                if save_conv:
                    assistant_meta["kv_save_scheduled"] = True
                    assistant_meta["kv_snapshot_key"] = f"conv_{conv_id}"
                if save_conv or save_pfx:
                    async def _bg_save_kv(
                        node_url: str = _kv_node_url,
                        model_id: str = _kv_model,
                        cid: str = _kv_conv_id,
                        do_conv: bool = save_conv,
                        do_pfx: bool = save_pfx,
                        pfx_k: str = _pfx_key,
                        pfx_h: str = prefix_hash,
                        slot_id: int = chosen_kv_slot_id,
                    ) -> None:
                        if do_conv:
                            with contextlib.suppress(httpx.HTTPError, OSError):
                                await cluster.proxy_client.post(
                                    f"{node_url}/kv/save",
                                    json={
                                        "key": f"conv_{cid}",
                                        "model": model_id,
                                        "slot_id": slot_id,
                                        "kind": "conv",
                                        "prefix_hash": pfx_h,
                                    },
                                    auth=cluster.agent_auth(),
                                    timeout=10.0,
                                )
                        if do_pfx and pfx_k:
                            with contextlib.suppress(httpx.HTTPError, OSError):
                                await cluster.proxy_client.post(
                                    f"{node_url}/kv/save",
                                    json={
                                        "key": pfx_k,
                                        "model": model_id,
                                        "slot_id": slot_id,
                                        "kind": "prefix",
                                        "prefix_hash": pfx_h,
                                    },
                                    auth=cluster.agent_auth(),
                                    timeout=10.0,
                                )

                    spawn_bg(_bg_save_kv(), name=f"kv_save_{conv_id}")
            if assembled_tools and _round == max_rounds - 1:
                assistant_meta["max_rounds_reached"] = True
                assistant_meta["steps_used"] = max_rounds
                assistant_meta["max_steps"] = max_rounds
            raw_content = "".join(content_buf)
            if disable_tools_next_round and "<tool_call>" in raw_content:
                raw_content = re.sub(
                    r"<tool_call>[\s\S]*?(?:</tool_call>|$)",
                    "",
                    raw_content,
                ).strip()
                if not raw_content:
                    raw_content = "Stopped repeating blocked tool calls. See observed tool results above."
            asst_msg = ChatMessageRecord(
                id=uuid.uuid4().hex[:12],
                conversation_id=conv_id,
                role="assistant",
                content=raw_content,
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

            async def _finalize_tool_result(
                *,
                t_id: str,
                t_name: str,
                parsed_args: dict[str, Any],
                tool_ok: bool,
                tool_output: str,
                tool_diff: str | None,
                tool_verification: dict[str, Any] | None,
                tool_sandbox: str | None,
                tool_media_url: str | None,
                tool_media_kind: str | None,
                extra_meta: dict[str, Any] | None = None,
                _active_conv: ConversationSummary = active_conv,
                _openai_msgs: list[dict[str, Any]] = openai_msgs,
            ) -> list[bytes]:
                nonlocal blocked_count, verified_edits
                emitted: list[bytes] = []
                if not tool_ok and any(
                    kw in tool_output.lower()
                    for kw in (
                        "denied by user",
                        "disabled in plan mode",
                        "refusing to",
                        "redirect blocked",
                    )
                ):
                    blocked_count += 1
                if (
                    isinstance(tool_verification, dict)
                    and tool_verification.get("checked")
                    and tool_verification.get("ok")
                ):
                    verified_edits += 1
                if tool_ok and t_name in ("write_file", "edit_file"):
                    rel_mut = str(parsed_args.get("path") or "").strip().replace("\\", "/")
                    if rel_mut and rel_mut not in turn_mutated_files:
                        turn_mutated_files.append(rel_mut)
                    if isinstance(tool_verification, dict) and tool_verification.get("checked"):
                        turn_verifications.append({"file": rel_mut, **tool_verification})

                if (
                    tool_ok
                    and t_name in ("read_file", "edit_file", "write_file")
                    and _active_conv.memory_mode != "off"
                ):
                    rel_path = str(parsed_args.get("path") or "").strip()
                    if rel_path:
                        ws_key = norm_ws_key(_active_conv.workspace_subpath)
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

                comp_meta: dict[str, Any] | None = None
                comp = None
                if t_name == "run_command" and len(tool_output) > 6000:
                    comp = compress_tool_output(tool_output, max_chars=6000, tool_name=t_name)
                elif t_name == "read_file" and len(tool_output) > 24_000:
                    comp = truncate_structured_output(
                        tool_output,
                        max_chars=24_000,
                        tool_name="read_file",
                        guidance=(
                            "Call read_file with a narrower start_line/end_line range "
                            "to inspect remaining lines."
                        ),
                    )
                elif t_name == "grep_search" and len(tool_output) > 12_000:
                    comp = truncate_structured_output(
                        tool_output,
                        max_chars=12_000,
                        tool_name="grep_search",
                        guidance=(
                            "Narrow your grep_search with a more specific query "
                            "or subdirectory path."
                        ),
                    )
                if comp is not None and comp.compressed:
                    tool_output = comp.text
                    comp_meta = {
                        "output_id": comp.output_id,
                        "raw_chars": comp.raw_chars,
                        "compressed_chars": comp.compressed_chars,
                        "dropped_lines": comp.dropped_lines,
                        "kept_error_lines": comp.kept_error_lines,
                    }

                meta_dict: dict[str, Any] = {
                    "ok": tool_ok,
                    **({"compression": comp_meta} if comp_meta else {}),
                    **(extra_meta or {}),
                    "diff": tool_diff,
                    "verification": tool_verification,
                    "sandbox": tool_sandbox,
                    "media_url": tool_media_url,
                    "media_kind": tool_media_kind,
                }
                tool_msg = ChatMessageRecord(
                    id=uuid.uuid4().hex[:12],
                    conversation_id=conv_id,
                    role="tool",
                    content=tool_output,
                    tool_call_id=t_id,
                    tool_name=t_name,
                    meta=meta_dict,
                    created_at=time.time(),
                )
                await asyncio.to_thread(store.add_message, tool_msg)
                _openai_msgs.append(
                    {
                        "role": "tool",
                        "tool_call_id": t_id,
                        "name": t_name,
                        "content": tool_output,
                    }
                )
                emitted.append(
                    _sse(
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
                )
                return emitted

            # Phase 1: HR-2 parse/repair + loop-guard + taint/approval classification
            prepared_calls: list[dict[str, Any]] = []
            for tc in assembled_tools:
                t_id = tc["id"]
                t_name = tc["function"]["name"]
                raw_args = tc["function"]["arguments"]
                parse_res = parse_and_repair_tool_args(
                    raw_args, tool_schema_by_name.get(t_name)
                )
                parsed_args = parse_res.args if parse_res.ok else {}
                yield _sse("tool_call", {"id": t_id, "name": t_name, "arguments": parsed_args})

                if not parse_res.ok:
                    prepared_calls.append(
                        {
                            "mode": "parse_error",
                            "t_id": t_id,
                            "t_name": t_name,
                            "parsed_args": {},
                            "error": parse_res.error or "Malformed tool arguments.",
                        }
                    )
                    continue

                sig_key = f"{t_name}:{json.dumps(parsed_args, sort_keys=True, ensure_ascii=False)}"
                call_count = seen_tool_calls.get(sig_key, 0) + 1
                seen_tool_calls[sig_key] = call_count
                if t_name in ("write_file", "edit_file"):
                    # Invalidate prior read_file loop-guard signatures for the mutated path
                    # so re-reading a file after editing it in the same turn is allowed.
                    mut_path = str(parsed_args.get("path") or "").strip().replace("\\", "/")
                    for k in [
                        sk
                        for sk in seen_tool_calls
                        if sk.startswith("read_file:")
                        and (not mut_path or json.dumps(mut_path) in sk)
                    ]:
                        seen_tool_calls.pop(k, None)
                if call_count >= 2:
                    round_hit_loop_guard = True
                    prepared_calls.append(
                        {
                            "mode": "loop_guard",
                            "t_id": t_id,
                            "t_name": t_name,
                            "parsed_args": parsed_args,
                        }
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

                target_sandbox: str | None = None
                target_node_label = conv.exec_node
                if not is_external_mcp:
                    preview_node = resolve_exec_node(cluster, active_conv.exec_node)
                    if preview_node is not None:
                        target_node_label = preview_node.node_id
                        if t_name == "run_command":
                            target_sandbox = (
                                (preview_node.telemetry.cmd_sandbox or "unknown")
                                if preview_node.telemetry
                                else "unknown"
                            )

                has_local_file_reads = turn_read_local or _is_turn_tainted(openai_msgs)
                if _is_tainting_tool(t_name):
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
                    turn_tainted=has_local_file_reads,
                    user_mentioned_urls=user_mentioned_urls,
                    target_sandbox=target_sandbox,
                )
                can_parallel = (
                    t_name in PARALLEL_READONLY_TOOLS
                    and not needs_approval
                    and not is_external_mcp
                )
                prepared_calls.append(
                    {
                        "mode": "parallel" if can_parallel else "seq",
                        "t_id": t_id,
                        "t_name": t_name,
                        "parsed_args": parsed_args,
                        "repaired": parse_res.repaired,
                        "needs_approval": needs_approval,
                        "is_external_mcp": is_external_mcp,
                        "external_mcp_target": external_mcp_target,
                        "target_node_label": target_node_label,
                        "target_sandbox": target_sandbox,
                    }
                )

            # Phase 2: HR-3 execute consecutive parallel read-only calls concurrently,
            # preserving sequential barriers and deterministic SSE/DB/message order.
            p_idx = 0
            while p_idx < len(prepared_calls):
                item = prepared_calls[p_idx]
                if item["mode"] == "parallel":
                    batch: list[dict[str, Any]] = []
                    while p_idx < len(prepared_calls) and prepared_calls[p_idx]["mode"] == "parallel":
                        batch.append(prepared_calls[p_idx])
                        p_idx += 1
                    sem = asyncio.Semaphore(_PARALLEL_TOOL_CONCURRENCY)

                    async def _run_parallel_one(
                        entry: dict[str, Any],
                        _sem: asyncio.Semaphore = sem,
                        _active_conv: ConversationSummary = active_conv,
                        _active_swarm_run: SwarmRunRecord | None = active_swarm_run,
                        _walkthrough_written: bool = walkthrough_written,
                        _exec_node: Any = exec_node,
                        _parent_tainted: bool = (turn_read_local or _is_turn_tainted(openai_msgs)),
                    ) -> tuple[ToolExecOutcome, list[bytes]]:
                        async with _sem:
                            out_obj = ToolExecOutcome(
                                active_swarm_run=_active_swarm_run,
                                turn_mutated_files=turn_mutated_files,
                                turn_verifications=turn_verifications,
                                walkthrough_written=_walkthrough_written,
                            )
                            pkts: list[bytes] = []
                            async for pkt in execute_chat_tool_call(
                                t_name=entry["t_name"],
                                parsed_args=entry["parsed_args"],
                                approved=True,
                                conv_id=conv_id,
                                conv=conv,
                                active_conv=_active_conv,
                                cluster=cluster,
                                store=store,
                                mem_store=mem_store,
                                swarm_mgr=swarm_mgr,
                                media_service=media_service,
                                data_dir=data_dir,
                                skills_dir=skills_dir,
                                eff_skills=eff_skills,
                                mcp_map=mcp_map,
                                mcp_tools_only=mcp_tools_only,
                                exec_node=_exec_node,
                                drain_swarm=_drain_swarm,
                                outcome=out_obj,
                                parent_tainted=_parent_tainted,
                            ):
                                pkts.append(pkt)
                            return out_obj, pkts

                    results = await asyncio.gather(*(_run_parallel_one(e) for e in batch))
                    for entry, (out_obj, pkts) in zip(batch, results, strict=True):
                        for pkt in pkts:
                            yield pkt
                        for pkt in await _finalize_tool_result(
                            t_id=entry["t_id"],
                            t_name=entry["t_name"],
                            parsed_args=entry["parsed_args"],
                            tool_ok=out_obj.ok,
                            tool_output=out_obj.output,
                            tool_diff=out_obj.diff,
                            tool_verification=out_obj.verification,
                            tool_sandbox=out_obj.sandbox,
                            tool_media_url=out_obj.media_url,
                            tool_media_kind=out_obj.media_kind,
                            extra_meta={"args_repaired": True} if entry.get("repaired") else None,
                        ):
                            yield pkt
                    continue

                p_idx += 1
                t_id = item["t_id"]
                t_name = item["t_name"]
                parsed_args = item["parsed_args"]

                if item["mode"] == "parse_error":
                    for pkt in await _finalize_tool_result(
                        t_id=t_id,
                        t_name=t_name,
                        parsed_args={},
                        tool_ok=False,
                        tool_output=item["error"],
                        tool_diff=None,
                        tool_verification=None,
                        tool_sandbox=None,
                        tool_media_url=None,
                        tool_media_kind=None,
                        extra_meta={"arg_parse_error": True},
                    ):
                        yield pkt
                    continue

                if item["mode"] == "loop_guard":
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

                approved = True
                if item["needs_approval"]:
                    approval_id = uuid.uuid4().hex[:10]
                    fut: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
                    pending_approvals[approval_id] = fut
                    yield _sse(
                        "approval_required",
                        {
                            "approval_id": approval_id,
                            "tool_call_id": t_id,
                            "name": t_name,
                            "arguments": parsed_args,
                            "exec_node": (
                                f"EXTERNAL MCP ({item['external_mcp_target']})"
                                if item["is_external_mcp"]
                                else item["target_node_label"]
                            ),
                            "sandbox": item["target_sandbox"],
                        },
                    )
                    try:
                        approved = await asyncio.wait_for(fut, timeout=300.0)
                    except TimeoutError:
                        approved = False
                    finally:
                        pending_approvals.pop(approval_id, None)

                if approved and t_name in _MUTATING_WORKSPACE_TOOL_NAMES:
                    await _ensure_turn_checkpoint()

                outcome = ToolExecOutcome(
                    active_swarm_run=active_swarm_run,
                    turn_mutated_files=turn_mutated_files,
                    turn_verifications=turn_verifications,
                    walkthrough_written=walkthrough_written,
                )
                async for pkt in execute_chat_tool_call(
                    t_name=t_name,
                    parsed_args=parsed_args,
                    approved=approved,
                    conv_id=conv_id,
                    conv=conv,
                    active_conv=active_conv,
                    cluster=cluster,
                    store=store,
                    mem_store=mem_store,
                    swarm_mgr=swarm_mgr,
                    media_service=media_service,
                    data_dir=data_dir,
                    skills_dir=skills_dir,
                    eff_skills=eff_skills,
                    mcp_map=mcp_map,
                    mcp_tools_only=mcp_tools_only,
                    exec_node=exec_node,
                    drain_swarm=_drain_swarm,
                    outcome=outcome,
                    parent_tainted=(turn_read_local or _is_turn_tainted(openai_msgs)),
                ):
                    yield pkt
                active_swarm_run = outcome.active_swarm_run
                if outcome.walkthrough_written:
                    walkthrough_written = True
                if outcome.pause_after_round:
                    pause_after_round = True
                for pkt in await _finalize_tool_result(
                    t_id=t_id,
                    t_name=t_name,
                    parsed_args=parsed_args,
                    tool_ok=outcome.ok,
                    tool_output=outcome.output,
                    tool_diff=outcome.diff,
                    tool_verification=outcome.verification,
                    tool_sandbox=outcome.sandbox,
                    tool_media_url=outcome.media_url,
                    tool_media_kind=outcome.media_kind,
                    extra_meta={"args_repaired": True} if item.get("repaired") else None,
                ):
                    yield pkt

            if round_hit_loop_guard:
                consecutive_loop_guards += 1
                total_loop_guard_rounds += 1
                if consecutive_loop_guards >= 2 or total_loop_guard_rounds >= 2:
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

