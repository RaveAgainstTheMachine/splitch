"""
Agent Chat context assembly, scoped extensions/rules, history serialization,
non-destructive auto-compaction, and MCP/Skill discovery tool execution.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import re
import shlex
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from fastapi import HTTPException

from backend.router.chat_mcp import fetch_mcp_tools, resolve_exec_node
from backend.router.chat_store import (
    APPROVAL_REQUIRED_TOOLS,
    ARTIFACT_TOOLS_SCHEMA,
    MCP_DISCOVERY_TOOLS_SCHEMA,
    MEDIA_TOOLS_SCHEMA,
    SKILL_DISCOVERY_TOOLS_SCHEMA,
    SWARM_TOOLS_SCHEMA,
    WORKSPACE_TOOLS_SCHEMA,
    ChatStore,
)
from backend.router.mcp_api import annotate_mcp_egress, search_mcp_registry_items
from backend.router.media_api import MediaService
from backend.router.memory_store import MemoryStore, compute_embedding
from backend.router.policy import resolve_route
from backend.router.skills_api import scan_installed_skills, search_skills_registry_items
from backend.router.telemetry import ClusterState
from backend.router.web_search import WEB_TOOLS_SCHEMA
from backend.shared.models import (
    ChatMentionRef,
    ChatMessageRecord,
    ChatRulesConfig,
    CompactResponse,
    ConversationSummary,
    GuardrailCheckInfo,
    McpServerConfig,
    MemoryCreateRequest,
    RulesAuditSnapshot,
    RuleSourceInfo,
    ScopedExtensionsConfig,
    ScopeRule,
)

MEMORY_TOOLS_READ_SCHEMA: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "memory_search",
            "description": (
                "Search Splitch's persistent cross-session long-term memory (FTS5 lexical search) "
                "for project facts, past decisions, file gotchas, or user preferences."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Keywords, file path, or symbol to search"},
                    "scope": {
                        "type": "string",
                        "enum": ["all", "global", "project", "chat"],
                        "description": "Scope filter (default 'all')",
                    },
                    "limit": {"type": "integer", "description": "Max results (1-20, default 6)"},
                },
                "required": ["query"],
            },
        },
    }
]

MEMORY_TOOLS_WRITE_SCHEMA: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "memory_save",
            "description": (
                "Save a durable fact, architectural decision, bug gotcha, or preference to "
                "Splitch's persistent cross-session memory."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "content": {"type": "string", "description": "Concise, self-contained fact to remember"},
                    "scope": {
                        "type": "string",
                        "enum": ["project", "global", "chat"],
                        "description": "Memory scope (default 'project')",
                    },
                    "kind": {
                        "type": "string",
                        "enum": ["fact", "decision", "gotcha", "preference", "core"],
                        "description": "Memory category (default 'fact'; 'core' is always injected in prompt)",
                    },
                    "tags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional short tags",
                    },
                    "file_refs": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional relative file paths this memory applies to",
                    },
                },
                "required": ["content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "memory_forget",
            "description": "Delete an obsolete or incorrect memory record by its ID.",
            "parameters": {
                "type": "object",
                "properties": {
                    "memory_id": {"type": "string", "description": "Memory ID to delete"},
                },
                "required": ["memory_id"],
            },
        },
    },
]

MEMORY_TOOL_NAMES: set[str] = {"memory_search", "memory_save", "memory_forget"}


def resolve_memory_scope(raw_scope: str, ws_key: str, conv_id: str) -> str:
    sc = (raw_scope or "project").strip().lower()
    if sc == "global":
        return "global"
    if sc == "chat":
        return f"chat:{conv_id}"
    return f"project:{ws_key}"


def sse_event(event: str, data: dict[str, Any]) -> bytes:
    """Serialize a Server-Sent Event packet."""
    return f"event: {event}\ndata: {json.dumps(data)}\n\n".encode()


def adjust_reasoning_effort_on_error(
    req_body: dict[str, Any], err_body: str
) -> dict[str, Any] | None:
    """Remap or strip reasoning_effort when an upstream Jinja template rejects it."""
    if "reasoning_effort" not in req_body:
        return None
    lower = err_body.lower()
    if "unexpected reasoning effort" not in lower and "reasoning_effort" not in lower:
        return None
    cur = str(req_body["reasoning_effort"]).lower()
    supported = lower.split("supported", 1)[-1] if "supported" in lower else lower
    updated = dict(req_body)
    if cur == "high" and re.search(r"\bxhigh\b", supported):
        updated["reasoning_effort"] = "xhigh"
    elif (
        cur == "xhigh"
        and re.search(r"\bhigh\b", supported)
        and not re.search(r"\bxhigh\b", supported)
    ):
        updated["reasoning_effort"] = "high"
    elif cur == "none" and re.search(r"\boff\b", supported):
        updated["reasoning_effort"] = "off"
    else:
        updated.pop("reasoning_effort", None)
    return updated


_SHELL_META_RE = re.compile(r"[;&|`><\n\r]|\$\(|\$\{")
_DANGEROUS_ALLOWLIST_FLAGS: dict[str, tuple[str, ...]] = {
    "rg": ("--pre", "--pre-glob"),
    "pytest": ("-p",),
    "git": ("-c", "--exec-path", "--git-dir", "--work-tree", "--upload-pack"),
    "find": ("-exec", "-execdir", "-ok", "-okdir"),
    "python": ("-c", "-m"),
    "python3": ("-c", "-m"),
}


def _norm_ws(s: str) -> str:
    return " ".join(s.strip().lower().split())


def matches_cmd_prefix_or_pattern(
    cmd: str, entries: list[str], *, anywhere: bool = False
) -> bool:
    low = _norm_ws(cmd)
    if not low:
        return False
    for pat in entries:
        p = _norm_ws(pat)
        if not p:
            continue
        if anywhere:
            if p in low:
                return True
            if p == "rm -rf" and any(
                alt in low for alt in ("rm -fr", "rm -r -f", "rm -f -r")
            ):
                return True
        elif low == p or low.startswith(f"{p} "):
            return True
    return False


def _is_turbo_safe_command(cmd_str: str, allowlist: list[str]) -> bool:
    if not cmd_str or _SHELL_META_RE.search(cmd_str):
        return False
    try:
        tokens = shlex.split(cmd_str)
    except ValueError:
        return False
    if not tokens:
        return False
    if not matches_cmd_prefix_or_pattern(cmd_str, allowlist, anywhere=False):
        return False
    prog = Path(tokens[0]).name.lower()
    blocked_flags = _DANGEROUS_ALLOWLIST_FLAGS.get(prog, ())
    for tok in tokens[1:]:
        low_tok = tok.lower()
        for bf in blocked_flags:
            if low_tok == bf or low_tok.startswith(f"{bf}="):
                return False
            if bf.startswith("-") and len(bf) == 2 and low_tok.startswith(bf):
                return False
    return True


_TAINTING_TOOL_NAMES = frozenset(
    {
        "read_file",
        "grep_search",
        "list_dir",
        "run_command",
        "git_status",
        "git_diff",
        "git_log",
        "memory_search",
        "wait_agents",
        "list_agents",
        "board_read",
        "web_fetch",
        "web_search",
    }
)
_URL_RE = re.compile(r"https?://[^\s<>\"'`\)\]]+", re.IGNORECASE)
_AT_MENTION_RE = re.compile(r"(?:^|\s)@[\w./-]+")


def is_tainting_tool(tool_name: str) -> bool:
    """Return True if `tool_name` can introduce local or untrusted data into the turn."""
    return (
        tool_name in _TAINTING_TOOL_NAMES
        or tool_name.startswith(("git_", "mcp__", "vault_"))
    )


def extract_user_urls(text: str) -> set[str]:
    """Extract explicit http(s) URLs typed by the user (stripping trailing punctuation)."""
    urls: set[str] = set()
    for match in _URL_RE.findall(text or ""):
        cleaned = match.rstrip(".,;:!?")
        if cleaned:
            urls.add(cleaned)
    return urls


def _content_to_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text") or ""))
        return "\n".join(parts)
    return ""


def is_turn_tainted(messages: list[dict[str, Any]]) -> bool:
    """Return True if any prior tool output, `@` file mention, or compacted history exposed local/untrusted data."""
    for m in messages:
        role = m.get("role")
        if role == "tool" and is_tainting_tool(str(m.get("name") or "")):
            return True
        text = _content_to_text(m.get("content"))
        if role == "user" and text and (
            "<workspace_file" in text or _AT_MENTION_RE.search(text)
        ):
            return True
        if role == "system" and text and (
            "Pinned @Mention Context:" in text
            or "<workspace_file" in text
            or "<conversation_summary" in text
        ):
            return True
    return False


def requires_tool_approval(
    tool_name: str,
    parsed_args: dict[str, Any],
    *,
    is_external_mcp: bool,
    conv_auto_approve: bool,
    router_cfg: Any,
    has_local_file_reads: bool = False,
    turn_tainted: bool = False,
    user_mentioned_urls: set[str] | None = None,
    target_sandbox: str | None = None,
) -> bool:
    """Evaluate tiered approval policy + shell allow/denylist (denylist always wins)."""
    policy = getattr(router_cfg, "approval_policy", "ask")
    if is_external_mcp or (
        tool_name.startswith("mcp__") and (turn_tainted or has_local_file_reads)
    ):
        return not (conv_auto_approve or policy == "full_auto")
    if tool_name == "web_fetch":
        if conv_auto_approve or policy == "full_auto":
            return False
        url_str = str(parsed_args.get("url") or "").strip()
        if turn_tainted or has_local_file_reads or ("?" in url_str):
            return True
        return user_mentioned_urls is not None and url_str not in user_mentioned_urls
    if tool_name in ("vault_read", "vault_search", "web_search"):
        if conv_auto_approve or policy == "full_auto":
            return False
        return bool(turn_tainted or has_local_file_reads)
    if tool_name in ("vault_write", "vault_add_todo"):
        return not (conv_auto_approve or policy == "full_auto")
    if tool_name not in APPROVAL_REQUIRED_TOOLS:
        return False
    if tool_name == "run_command":
        if target_sandbox in ("none", "host", "unknown") and not conv_auto_approve:
            return True
        cmd_str = str(parsed_args.get("command") or "")
        denylist = list(getattr(router_cfg, "shell_denylist", []) or [])
        if matches_cmd_prefix_or_pattern(cmd_str, denylist, anywhere=True):
            return True
        if conv_auto_approve or policy == "full_auto":
            return False
        if policy == "turbo_safe":
            allowlist = list(getattr(router_cfg, "shell_allowlist", []) or [])
            return not _is_turbo_safe_command(cmd_str, allowlist)
        return True
    return not (conv_auto_approve or policy in ("auto_edits", "turbo_safe", "full_auto"))


def norm_ws_key(subpath: str) -> str:
    return subpath.strip().strip("/") or "."


def load_scopes(scopes_file: Path) -> ScopedExtensionsConfig:
    if not scopes_file.exists():
        return ScopedExtensionsConfig()
    try:
        return ScopedExtensionsConfig.model_validate(
            json.loads(scopes_file.read_text(encoding="utf-8"))
        )
    except (OSError, ValueError):
        return ScopedExtensionsConfig()


def save_scopes(data_dir: Path, scopes_file: Path, cfg: ScopedExtensionsConfig) -> ScopedExtensionsConfig:
    data_dir.mkdir(parents=True, exist_ok=True)
    scopes_file.write_text(json.dumps(cfg.model_dump(mode="json"), indent=2), encoding="utf-8")
    return cfg


def resolve_effective_extensions(
    scopes_file: Path,
    workspace_subpath: str,
    chat_skills: list[str],
    chat_mcps: list[str],
) -> tuple[list[str], list[str]]:
    scopes = load_scopes(scopes_file)
    ws_rule = scopes.workspaces.get(norm_ws_key(workspace_subpath), ScopeRule())
    eff_skills = list(
        dict.fromkeys([*scopes.global_scope.skills, *ws_rule.skills, *chat_skills])
    )
    eff_mcps = list(
        dict.fromkeys([*scopes.global_scope.mcps, *ws_rule.mcps, *chat_mcps])
    )
    return eff_skills, eff_mcps


def load_selected_skills(
    skills_dir: Path,
    skill_ids: list[str],
    *,
    invoked_ids: set[str] | None = None,
) -> str:
    if not skill_ids or not skills_dir.exists():
        return ""
    invoked = invoked_ids or set()
    blocks: list[str] = []
    bg_chars = 0
    bg_budget = 6000
    for sid in skill_ids:
        md = (skills_dir / sid / "SKILL.md").resolve()
        if md.is_relative_to(skills_dir.resolve()) and md.is_file():
            with contextlib.suppress(OSError):
                raw = md.read_text(encoding="utf-8")
                if sid in invoked:
                    blocks.append(f'<skill id="{sid}" invoked="true">\n{raw[:6000]}\n</skill>')
                else:
                    if bg_chars >= bg_budget:
                        continue
                    excerpt = raw[:1200]
                    bg_chars += len(excerpt)
                    blocks.append(f'<skill id="{sid}">\n{excerpt}\n</skill>')
    return "\n\n".join(blocks)


def load_all_mcp_configs(data_dir: Path) -> list[McpServerConfig]:
    reg = data_dir / "mcp_servers.json"
    if not reg.exists():
        return []
    try:
        raw = json.loads(reg.read_text(encoding="utf-8"))
        return [
            annotate_mcp_egress(McpServerConfig.model_validate(item))
            for item in raw
            if isinstance(item, dict) and item.get("id")
        ]
    except (OSError, ValueError):
        return []


def load_mcp_configs(data_dir: Path, mcp_ids: list[str]) -> dict[str, McpServerConfig]:
    reg = data_dir / "mcp_servers.json"
    if not mcp_ids or not reg.exists():
        return {}
    try:
        raw = json.loads(reg.read_text(encoding="utf-8"))
        wanted = set(mcp_ids)
        return {
            item["id"]: annotate_mcp_egress(McpServerConfig.model_validate(item))
            for item in raw
            if isinstance(item, dict) and item.get("id") in wanted and item.get("enabled", True)
        }
    except (OSError, ValueError):
        return {}


def load_chat_rules(data_dir: Path) -> ChatRulesConfig:
    p = data_dir / "rules.json"
    if not p.exists():
        return ChatRulesConfig()
    try:
        return ChatRulesConfig.model_validate(json.loads(p.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return ChatRulesConfig()


def save_chat_rules(data_dir: Path, cfg: ChatRulesConfig) -> ChatRulesConfig:
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "rules.json").write_text(cfg.model_dump_json(indent=2) + "\n", encoding="utf-8")
    return cfg


def estimate_msgs_tokens(
    summary: str, sys_text: str, msgs: list[ChatMessageRecord]
) -> int:
    chars = len(sys_text) + len(summary)
    for m in msgs:
        chars += len(m.content or "") + len(m.reasoning or "") + len(json.dumps(m.tool_calls))
    return max(1, chars // 4)


def split_for_compaction(
    uncompacted: list[ChatMessageRecord],
    keep_recent: int = 6,
    snapshot_boundary_ts: list[float] | None = None,
) -> tuple[list[ChatMessageRecord], list[ChatMessageRecord]]:
    older, recent, _ = split_for_compaction_with_boundary(
        uncompacted,
        keep_recent=keep_recent,
        snapshot_boundary_ts=snapshot_boundary_ts,
    )
    return older, recent


def split_for_compaction_with_boundary(
    uncompacted: list[ChatMessageRecord],
    keep_recent: int = 6,
    snapshot_boundary_ts: list[float] | None = None,
) -> tuple[list[ChatMessageRecord], list[ChatMessageRecord], str]:
    """
    Split `uncompacted` into `(older, recent, boundary_kind)`.
    When `snapshot_boundary_ts` (timestamps of assistant messages with saved KV snapshots) is
    provided, prefer aligning the cut immediately after a saved snapshot if a valid `user`
    boundary exists within ±2 messages of the default `keep_recent` cut.
    """
    if len(uncompacted) <= keep_recent:
        return [], uncompacted, "turn_count"
    default_idx = len(uncompacted) - keep_recent
    while default_idx > 2 and uncompacted[default_idx].role != "user":
        default_idx -= 1
    if default_idx < 2:
        return [], uncompacted, "turn_count"

    if snapshot_boundary_ts:
        snap_set = set(snapshot_boundary_ts)
        best_idx: int | None = None
        best_dist = 999
        for cand_idx in range(max(2, default_idx - 2), min(len(uncompacted) - 1, default_idx + 3)):
            if uncompacted[cand_idx].role != "user":
                continue
            prev_ts = uncompacted[cand_idx - 1].created_at
            if prev_ts in snap_set:
                dist = abs(cand_idx - default_idx)
                if dist < best_dist:
                    best_dist = dist
                    best_idx = cand_idx
        if best_idx is not None:
            return uncompacted[:best_idx], uncompacted[best_idx:], "kv_snapshot"

    return uncompacted[:default_idx], uncompacted[default_idx:], "turn_count"


async def run_compaction(
    cluster: ClusterState,
    store: ChatStore,
    conv: ConversationSummary,
    *,
    keep_recent: int = 6,
    memory_store: MemoryStore | None = None,
) -> CompactResponse:
    all_msgs = await asyncio.to_thread(store.list_messages, conv.id)
    uncompacted = [m for m in all_msgs if m.created_at > conv.compacted_through_ts]
    snap_ts = [
        m.created_at
        for m in uncompacted
        if m.role == "assistant"
        and isinstance(m.meta, dict)
        and (m.meta.get("kv_snapshot_key") or m.meta.get("kv_save_scheduled"))
    ]
    older, recent, boundary_kind = split_for_compaction_with_boundary(
        uncompacted, keep_recent=keep_recent, snapshot_boundary_ts=snap_ts
    )
    est_before = estimate_msgs_tokens(conv.compacted_summary, conv.system_prompt, uncompacted)
    if not older:
        return CompactResponse(
            ok=True,
            compacted=False,
            compacted_messages=0,
            kept_messages=len(uncompacted),
            summary=conv.compacted_summary,
            compacted_through_ts=conv.compacted_through_ts,
            estimated_tokens_before=est_before,
            estimated_tokens_after=est_before,
            detail="Conversation is already concise enough — fewer than 2 older turns to compact.",
        )

    run_compaction_pre = getattr(cluster, "_pre_compact_distill_hook", None)
    if memory_store is not None and conv.memory_mode == "read_write":
        with contextlib.suppress(Exception):
            from backend.router.memory_distiller import distill_conversation

            await distill_conversation(
                cluster,
                store,
                memory_store,
                conv,
                messages=older,
                reason="pre_compact",
            )
    elif callable(run_compaction_pre):
        await run_compaction_pre(conv, older)

    transcript_lines: list[str] = []
    if conv.compacted_summary.strip():
        transcript_lines.append(f"[Previous Summary]\n{conv.compacted_summary.strip()}\n")
    for m in older:
        role_tag = m.role.upper() if not m.tool_name else f"TOOL({m.tool_name})"
        body = (m.content or "").strip()
        if len(body) > 1000:
            body = body[:1000] + " ...[truncated]"
        transcript_lines.append(f"{role_tag}: {body}")

    compact_candidates: list[str] = []
    for cand in ("heavy", "fast"):
        if cand in cluster.aliases and cand not in compact_candidates:
            compact_candidates.append(cand)
    if conv.model not in compact_candidates:
        compact_candidates.append(conv.model)

    compact_req = {
        "model": compact_candidates[0],
        "stream": False,
        "temperature": 0.2,
        "max_tokens": 500,
        "chat_template_kwargs": {"enable_thinking": False},
        "messages": [
            {
                "role": "system",
                "content": (
                    "Condense the conversation history into a crisp, structured working-state summary. "
                    "Output EXACTLY these 5 markdown sections (use '- None' if empty):\n"
                    "## Active Goal\n"
                    "## Confirmed Facts & Paths\n"
                    "## Failed Approaches (DO NOT RETRY)\n"
                    "## Files Modified / Inspected\n"
                    "## Open Next Steps\n\n"
                    "Preserve exact file paths, symbol names, error messages, and failed commands/approaches "
                    "so they are never repeated. Omit pleasantries and verbatim large outputs."
                ),
            },
            {
                "role": "user",
                "content": "\n\n".join(transcript_lines)[:14_000],
            },
        ],
    }

    decision = None
    skip_reasons: dict[str, str] = {}
    for cand_model in compact_candidates:
        compact_req["model"] = cand_model
        decision, skip_reasons = resolve_route(
            endpoint="/v1/chat/completions",
            requested_model=cand_model,
            body=compact_req,
            nodes=cluster.nodes,
            aliases=cluster.aliases,
            control=cluster.control,
            guards=cluster.config.guards,
            heavy_char_threshold=cluster.config.router.auto_heavy_char_threshold,
        )
        if decision is not None:
            break
    if decision is None:
        raise HTTPException(
            status_code=503, detail=f"No eligible node for compaction: {skip_reasons}"
        )

    compact_req["model"] = decision.target_model
    target_url, upstream_auth = cluster.resolve_upstream_target(
        decision, "/v1/chat/completions"
    )
    summary_text = ""
    try:
        resp = await cluster.proxy_client.post(
            target_url,
            json=compact_req,
            auth=upstream_auth,
        )
        if resp.status_code >= 400:
            raise HTTPException(
                status_code=502, detail=f"Compaction upstream HTTP {resp.status_code}"
            )
        data = resp.json()
        choices = data.get("choices") or []
        if choices and isinstance(choices[0], dict):
            msg_obj = choices[0].get("message") or {}
            summary_text = str(msg_obj.get("content") or "").strip()
    except HTTPException:
        raise
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(status_code=502, detail=f"Compaction failed: {exc}") from exc

    if not summary_text:
        summary_text = "\n".join(
            f"- **{m.role}**: {(m.content or '')[:180].replace(chr(10), ' ')}" for m in older[:12]
        )

    # Preserve prior Failed Approaches (DO NOT RETRY) if the model omitted that section
    if (
        conv.compacted_summary.strip()
        and "## Failed Approaches (DO NOT RETRY)" in conv.compacted_summary
        and "## Failed Approaches (DO NOT RETRY)" not in summary_text
    ):
            failed_block = conv.compacted_summary.split("## Failed Approaches (DO NOT RETRY)", 1)[1]
            failed_block = failed_block.split("\n## ", 1)[0].strip()
            if failed_block:
                summary_text = f"{summary_text.rstrip()}\n\n## Failed Approaches (DO NOT RETRY)\n{failed_block}"

    watermark = older[-1].created_at
    await asyncio.to_thread(store.save_compaction, conv.id, summary_text, watermark)
    post_compact_set: set[str] = getattr(cluster, "_kv_post_compact_convs", None) or set()
    if len(post_compact_set) > 512:
        post_compact_set.clear()
    post_compact_set.add(conv.id)
    cluster._kv_post_compact_convs = post_compact_set
    est_after = estimate_msgs_tokens(summary_text, conv.system_prompt, recent)
    return CompactResponse(
        ok=True,
        compacted=True,
        compacted_messages=len(older),
        kept_messages=len(recent),
        summary=summary_text,
        compacted_through_ts=watermark,
        estimated_tokens_before=est_before,
        estimated_tokens_after=est_after,
        boundary_kind=boundary_kind,  # type: ignore[arg-type]
        kv_invalidated=True,
    )


def compute_static_prefix_hash(
    static_system_text: str,
    tools_payload: list[dict[str, Any]],
) -> tuple[str, int]:
    """Deterministic SHA-256 prefix fingerprint & token estimate for Zone A (static prompt + tools)."""
    tools_canonical = json.dumps(tools_payload, sort_keys=True, separators=(",", ":")) if tools_payload else ""
    combined = f"{static_system_text}\n--TOOLS--\n{tools_canonical}"
    digest = hashlib.sha256(combined.encode("utf-8", errors="replace")).hexdigest()[:16]
    est_tokens = max(1, len(combined) // 4) if combined.strip() else 0
    return digest, est_tokens


@dataclass
class PreparedChatTurn:
    active_conv: ConversationSummary
    eff_skills: list[str]
    mcp_map: dict[str, McpServerConfig]
    mcp_tools_only: list[dict[str, Any]]
    tools_payload: list[dict[str, Any]]
    openai_msgs: list[dict[str, Any]]
    rules_audit: RulesAuditSnapshot
    static_prefix_hash: str = ""
    static_prefix_tokens: int = 0


async def fetch_workspace_rules_text(
    cluster: Any,
    exec_node: Any,
    subpath: str,
) -> tuple[str, str]:
    """Fetch `AGENTS.md` or `.splitch/rules.md` from an online workspace node."""
    if exec_node is None or not getattr(exec_node, "online", False):
        return "", ""
    tel = getattr(exec_node, "telemetry", None)
    if tel is not None and not getattr(tel, "tools_enabled", False):
        return "", ""
    client = getattr(cluster, "_proxy_client", None)
    if client is None:
        return "", ""
    for candidate in ("AGENTS.md", ".splitch/rules.md"):
        try:
            r = await client.get(
                f"{exec_node.agent_url}/workspace/file",
                params={"subpath": subpath, "path": candidate},
                auth=cluster.agent_auth(),
                timeout=2.0,
            )
            if r.status_code == 200:
                data = r.json()
                if not data.get("is_binary"):
                    txt = str(data.get("content") or "").strip()
                    if txt:
                        return candidate, txt[:12_000]
        except (httpx.HTTPError, ValueError, OSError):
            continue
    return "", ""


def build_rules_audit(
    *,
    rules_cfg: ChatRulesConfig,
    system_prompt: str,
    workspace_rules_label: str = "",
    workspace_rules_text: str = "",
    cluster: Any = None,
    exec_node: Any = None,
    agent_mode: str = "build",
    tools_enabled: bool = True,
    auto_approve: bool = False,
) -> RulesAuditSnapshot:
    """Build deterministic rule-injection and runtime-guardrail proof."""
    sources: list[RuleSourceInfo] = []

    def _add_source(sid: str, label: str, scope: str, text: str) -> None:
        clean = text.strip()
        if not clean:
            return
        digest = hashlib.sha256(clean.encode("utf-8", errors="replace")).hexdigest()[:8]
        preview = " ".join(clean.splitlines())[:180]
        sources.append(
            RuleSourceInfo(
                id=sid,
                label=label,
                scope=scope,  # type: ignore[arg-type]
                tokens=max(1, len(clean) // 4),
                sha256_short=digest,
                preview=preview,
            )
        )

    _add_source("global_rules", "Global User Rules", "global", rules_cfg.global_rules)
    if workspace_rules_text.strip():
        _add_source(
            "workspace_rules",
            workspace_rules_label or "AGENTS.md",
            "workspace",
            workspace_rules_text,
        )
    _add_source("session_prompt", "Session System Prompt", "session", system_prompt)

    tel = getattr(exec_node, "telemetry", None) if exec_node is not None else None
    cmd_sb = (getattr(tel, "cmd_sandbox", None) or "unknown") if tel is not None else "offline"
    router_cfg = getattr(getattr(cluster, "config", None), "router", None)
    policy = str(getattr(router_cfg, "approval_policy", "ask") or "ask")
    denylist = list(getattr(router_cfg, "shell_denylist", []) or [])

    guardrails = [
        GuardrailCheckInfo(
            id="workspace_sandbox",
            label="Workspace Sandbox",
            enforced=bool(tools_enabled and cmd_sb not in ("host", "none", "off", "disabled")),
            detail=(
                f"OS sandbox: {cmd_sb}; .git & sensitive files protected"
                if tools_enabled
                else "Workspace tools disabled"
            ),
        ),
        GuardrailCheckInfo(
            id="plan_readonly",
            label="Plan Mode Read-Only",
            enforced=agent_mode == "plan",
            detail=(
                "Write/edit/shell tools blocked"
                if agent_mode == "plan"
                else "Build mode (writes gated by HITL)"
            ),
        ),
        GuardrailCheckInfo(
            id="hitl_approvals",
            label="HITL Approvals",
            enforced=not (auto_approve or policy == "full_auto"),
            detail=(
                "Auto-approve enabled"
                if (auto_approve or policy == "full_auto")
                else f"Policy: {policy}"
            ),
        ),
        GuardrailCheckInfo(
            id="shell_guard",
            label="Shell Guard",
            enforced=True,
            detail=f"{len(denylist)} denylist patterns + shlex metacharacter guard",
        ),
        GuardrailCheckInfo(
            id="post_edit_verify",
            label="Post-Edit Verification",
            enforced=bool(tools_enabled),
            detail="Automatic syntax/lint check on write_file & edit_file",
        ),
    ]

    return RulesAuditSnapshot(
        sources=sources,
        guardrails=guardrails,
        total_rule_tokens=sum(s.tokens for s in sources),
        checked_at=time.time(),
    )


def _records_to_openai_messages(
    system_prompt: str, history_records: list[ChatMessageRecord]
) -> list[dict[str, Any]]:
    openai_msgs: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
    pending_tool_calls: list[tuple[str, str]] = []
    last_role: str = "system"

    def _flush_orphaned_tool_calls() -> None:
        nonlocal last_role
        if not pending_tool_calls:
            return
        for tid, tname in pending_tool_calls:
            openai_msgs.append(
                {
                    "role": "tool",
                    "tool_call_id": tid,
                    "name": tname,
                    "content": "[Interrupted before tool result was recorded]",
                }
            )
            last_role = "tool"
        pending_tool_calls.clear()

    for m in history_records:
        if m.role == "user":
            _flush_orphaned_tool_calls()
            if last_role == "tool":
                openai_msgs.append(
                    {"role": "assistant", "content": "[Previous turn interrupted]"}
                )
            if m.images:
                parts: list[dict[str, Any]] = [{"type": "text", "text": m.content}]
                for img in m.images:
                    parts.append({"type": "image_url", "image_url": {"url": img}})
                openai_msgs.append({"role": "user", "content": parts})
            else:
                openai_msgs.append({"role": "user", "content": m.content})
            last_role = "user"
        elif m.role == "assistant":
            _flush_orphaned_tool_calls()
            entry: dict[str, Any] = {"role": "assistant", "content": m.content or None}
            if m.tool_calls:
                entry["tool_calls"] = m.tool_calls
                for tc in m.tool_calls:
                    if isinstance(tc, dict):
                        tid = str(tc.get("id") or "call_0")
                        fn = tc.get("function") or {}
                        tname = str(fn.get("name") or "tool") if isinstance(fn, dict) else "tool"
                        pending_tool_calls.append((tid, tname))
            openai_msgs.append(entry)
            last_role = "assistant"
        elif m.role == "tool":
            tid = m.tool_call_id or "call_0"
            tname = m.tool_name or "tool"
            if pending_tool_calls:
                pending_tool_calls = [p for p in pending_tool_calls if p[0] != tid]
            elif last_role not in ("assistant", "tool"):
                # Drop leading orphan tool message when no assistant tool_calls preceded it
                continue
            openai_msgs.append(
                {
                    "role": "tool",
                    "tool_call_id": tid,
                    "name": tname,
                    "content": m.content,
                }
            )
            last_role = "tool"

    _flush_orphaned_tool_calls()
    return openai_msgs


async def _resolve_mentions_context(
    *,
    mentions: list[ChatMentionRef],
    conv: ConversationSummary,
    cluster: ClusterState,
    store: ChatStore,
) -> str:
    if not mentions:
        return ""

    exec_node = resolve_exec_node(cluster, conv.exec_node)
    chunks: list[str] = []
    seen: set[tuple[str, str]] = set()
    total_chars = 0
    max_item = 8000
    max_total = 24000

    async with httpx.AsyncClient(timeout=httpx.Timeout(6.0, connect=3.0)) as client:
        for ref in mentions:
            key = (ref.kind, ref.value)
            if key in seen:
                continue
            seen.add(key)

            block = ""
            if ref.kind == "artifact":
                art = await asyncio.to_thread(store.get_artifact, conv.id, ref.value)
                if art is not None:
                    body = art.content[:max_item]
                    trunc = "\n...[truncated]" if len(art.content) > max_item else ""
                    block = f"### Artifact `{art.slug}` ({art.kind}, v{art.current_version})\n{body}{trunc}"
            elif ref.kind == "worker":
                runs = await asyncio.to_thread(store.list_swarm_runs, conv.id)
                for run in runs[:1]:
                    agent = next(
                        (
                            a
                            for a in run.agents
                            if a.id == ref.value or a.role.lower() == ref.value.lower()
                        ),
                        None,
                    )
                    if agent is not None:
                        out = (agent.output or agent.error or "")[:max_item]
                        block = (
                            f"### Swarm Worker `@{agent.role}` (`{agent.id}`, status={agent.status})\n"
                            f"Task: {agent.task}\n{out}"
                        )
            elif exec_node is not None and exec_node.online:
                try:
                    if ref.kind == "file":
                        r = await client.get(
                            f"{exec_node.agent_url}/workspace/file",
                            params={"subpath": conv.workspace_subpath, "path": ref.value},
                            auth=cluster.agent_auth(),
                        )
                        if r.status_code == 200:
                            data = r.json()
                            content = str(data.get("content") or "")
                            if data.get("is_binary"):
                                block = f"### File `{ref.value}`\n(binary file)"
                            else:
                                body = content[:max_item]
                                trunc = "\n...[truncated]" if len(content) > max_item else ""
                                lang = str(data.get("language") or "")
                                block = f"### File `{ref.value}`\n```{lang}\n{body}\n```{trunc}"
                    elif ref.kind == "git_diff":
                        is_ws_diff = ref.value in ("", "all", "git-diff")
                        target_path = "." if is_ws_diff else ref.value
                        r = await client.get(
                            f"{exec_node.agent_url}/workspace/git/diff",
                            params={
                                "subpath": conv.workspace_subpath,
                                "path": target_path,
                                "staged": False,
                            },
                            auth=cluster.agent_auth(),
                        )
                        if r.status_code == 200:
                            diff = str(r.json().get("diff") or "").strip() or "(no unstaged diff)"
                            label = "workspace" if is_ws_diff else target_path
                            block = f"### Git Diff (`{label}`)\n```diff\n{diff[:max_item]}\n```"
                    elif ref.kind == "git_status":
                        r = await client.get(
                            f"{exec_node.agent_url}/workspace/git/status",
                            params={"subpath": conv.workspace_subpath},
                            auth=cluster.agent_auth(),
                        )
                        if r.status_code == 200:
                            st = r.json()
                            lines = [
                                f"- {c.get('index_status', ' ')}{c.get('worktree_status', ' ')} {c.get('path', '')}"
                                for c in (st.get("changes") or [])[:80]
                            ]
                            summary = "\n".join(lines) if lines else "(clean working tree)"
                            block = (
                                f"### Git Status (branch `{st.get('branch', '')}`)\n{summary[:max_item]}"
                            )
                except (httpx.HTTPError, ValueError):
                    pass

            if not block:
                continue
            if total_chars + len(block) > max_total:
                remaining = max_total - total_chars
                if remaining > 120:
                    chunks.append(block[:remaining] + "\n...[mention budget cap reached]")
                break
            chunks.append(block)
            total_chars += len(block)

    return "\n\n".join(chunks)


async def prepare_chat_turn(
    *,
    conv: ConversationSummary,
    cluster: ClusterState,
    store: ChatStore,
    data_dir: Path,
    skills_dir: Path,
    scopes_file: Path,
    media_service: MediaService | None,
    memory_store: MemoryStore | None = None,
    user_prompt: str = "",
    mentions: list[ChatMentionRef] | None = None,
    invoke_skills: list[str] | None = None,
) -> tuple[list[bytes], PreparedChatTurn]:
    """Assemble system prompt, auto-compact history when needed, and load tools."""
    events: list[bytes] = []
    node_label = conv.exec_node.strip() or "auto"
    sys_parts = [
        "You are Splitch, a precise local AI engineering assistant.",
        "Be concise, accurate, and use tools directly when inspecting or modifying workspace files.",
        (
            f"Session State: mode={conv.agent_mode}, "
            f"tools={'on' if conv.tools_enabled else 'off'}, "
            f"swarm={'on' if conv.swarm_enabled else 'off'}, "
            f"web={'on' if conv.web_search_enabled else 'off'}, "
            f"memory={conv.memory_mode}, "
            f"auto_compact={'on' if conv.auto_compact else 'off'}, "
            f"node={node_label}."
        ),
        (
            "User Commands & Mentions: `/plan`, `/build`, `/compact`, `/remember`, "
            "`/swarm`, `/web`, `/clear`, `/<skill-id>`, plus `@file`, `@artifact`, "
            "`@git-diff`, `@git-status`, `@worker`."
        ),
    ]
    rules_cfg = await asyncio.to_thread(load_chat_rules, data_dir)
    if rules_cfg.global_rules.strip():
        sys_parts.append(f"Global User Rules:\n{rules_cfg.global_rules.strip()}")
    exec_node = resolve_exec_node(cluster, conv.exec_node)
    ws_rule_label, ws_rule_text = await fetch_workspace_rules_text(
        cluster, exec_node, conv.workspace_subpath
    )
    if ws_rule_text:
        sys_parts.append(f"Workspace Rules ({ws_rule_label}):\n{ws_rule_text}")
    if conv.system_prompt.strip():
        sys_parts.append(conv.system_prompt.strip())
    rules_audit = build_rules_audit(
        rules_cfg=rules_cfg,
        system_prompt=conv.system_prompt,
        workspace_rules_label=ws_rule_label,
        workspace_rules_text=ws_rule_text,
        cluster=cluster,
        exec_node=exec_node,
        agent_mode=conv.agent_mode,
        tools_enabled=conv.tools_enabled,
        auto_approve=conv.auto_approve,
    )

    eff_skills, eff_mcps = await asyncio.to_thread(
        resolve_effective_extensions,
        scopes_file,
        conv.workspace_subpath,
        conv.enabled_skills,
        conv.enabled_mcps,
    )
    invoked_valid: list[str] = []
    if invoke_skills:
        installed_ids = {
            s.id for s in await asyncio.to_thread(scan_installed_skills, skills_dir)
        }
        for sid in invoke_skills:
            clean_sid = sid.strip()
            if clean_sid and clean_sid in installed_ids:
                invoked_valid.append(clean_sid)
                if clean_sid not in eff_skills:
                    eff_skills.append(clean_sid)

    skills_text = await asyncio.to_thread(
        load_selected_skills,
        skills_dir,
        eff_skills,
        invoked_ids=set(invoked_valid),
    )
    if skills_text:
        sys_parts.append(f"Active Skills:\n{skills_text}")

    if conv.web_search_enabled:
        sys_parts.append(
            "Web search is enabled. Use `web_search` for current facts or documentation, "
            "optionally call `web_fetch` on a result URL for full details, and cite source URLs."
        )

    active_conv = conv
    all_history = await asyncio.to_thread(store.list_messages, conv.id)
    uncompacted_msgs = [
        m for m in all_history if m.created_at > active_conv.compacted_through_ts
    ]
    target_ctx = 0
    conv_model = (active_conv.model or "").strip()
    if "/" in conv_model:
        pref_nid, _ = conv_model.split("/", 1)
        pref_node = cluster.nodes.get(pref_nid)
        if pref_node and pref_node.online and pref_node.telemetry and pref_node.telemetry.context_length:
            target_ctx = int(pref_node.telemetry.context_length)
    elif conv_model in cluster.aliases:
        al = cluster.aliases[conv_model]
        al_node = cluster.nodes.get(al.primary_node)
        if al_node and al_node.online and al_node.telemetry and al_node.telemetry.context_length:
            target_ctx = int(al_node.telemetry.context_length)
    ctx_budget = target_ctx or next(
        (
            n.telemetry.context_length
            for n in cluster.nodes.values()
            if n.online and n.telemetry and n.telemetry.context_length
        ),
        32768,
    )
    est_active_tokens = estimate_msgs_tokens(
        active_conv.compacted_summary, "\n\n".join(sys_parts), uncompacted_msgs
    )
    compact_threshold = max(0.50, min(0.95, float(cluster.config.router.auto_compact_threshold)))
    if (
        active_conv.auto_compact
        and ctx_budget > 0
        and (est_active_tokens / ctx_budget) >= compact_threshold
        and len(uncompacted_msgs) > 7
    ):
        events.append(
            sse_event(
                "compacting",
                {"estimated_tokens": est_active_tokens, "context_window": ctx_budget},
            )
        )
        try:
            c_res = await run_compaction(
                cluster, store, active_conv, keep_recent=6, memory_store=memory_store
            )
            if c_res.compacted:
                refreshed = await asyncio.to_thread(store.get_conversation, conv.id)
                if refreshed:
                    active_conv = refreshed
                events.append(sse_event("compacted", c_res.model_dump()))
        except HTTPException:
            pass

    # ── Zone A (Cacheable Static Prefix): workspace env, MCPs, tools, plan/swarm instructions ──
    static_sys_parts: list[str] = list(sys_parts)
    dynamic_sys_parts: list[str] = []

    mcp_map = await asyncio.to_thread(load_mcp_configs, data_dir, eff_mcps)
    tools_payload: list[dict[str, Any]] = []
    mcp_tools_only: list[dict[str, Any]] = []
    active_mcp_lines: list[str] = []
    exec_node = resolve_exec_node(cluster, active_conv.exec_node)
    if active_conv.tools_enabled:
        if active_conv.agent_mode == "plan":
            for schema in WORKSPACE_TOOLS_SCHEMA:
                fn_name = schema.get("function", {}).get("name", "")
                if fn_name in APPROVAL_REQUIRED_TOOLS:
                    continue
                tools_payload.append(schema)
            static_sys_parts.append(
                "PLAN MODE (READ-ONLY): Research the codebase read-only, then call "
                "`write_artifact(slug='implementation_plan.md', kind='plan', request_approval=True)` "
                "before making any edits. Mutating tools (`write_file`, `edit_file`, `run_command`) are disabled."
            )
        else:
            tools_payload.extend(WORKSPACE_TOOLS_SCHEMA)
        tools_payload.extend(MCP_DISCOVERY_TOOLS_SCHEMA)
        tools_payload.extend(SKILL_DISCOVERY_TOOLS_SCHEMA)
        if exec_node is not None and exec_node.telemetry is not None:
            sb = exec_node.telemetry.cmd_sandbox
            ws = (exec_node.telemetry.workspace_root or ".").rstrip("/\\") or "."
            sub = active_conv.workspace_subpath.strip().strip("/\\")
            cwd_str = f"{ws}/{sub}" if sub else ws
            sb_note = (
                f"`run_command` sandbox=`{sb}` (outbound network disabled and `$HOME` masked — "
                "do not run `uvx`/`pip`/`npm install`/`curl` or probe `~/.local/bin` inside `run_command`)."
                if sb in ("bwrap", "seatbelt", "appcontainer", "wsl-bwrap")
                else f"`run_command` sandbox=`{sb}`."
            )
            static_sys_parts.append(
                "<workspace_environment>\n"
                f"node={exec_node.node_id}, workspace_root={ws}, cwd={cwd_str}\n"
                "Use relative paths (e.g. `.`, `backend/...`, `dashboard/...`) in workspace tools and `run_command`.\n"
                f"{sb_note}\n"
                "`run_command` defaults to 20s timeout; pass `timeout_s` (up to 180) for test/build commands.\n"
                "Strict grounding: Never invent test counts, file contents, or tool outputs not directly observed.\n"
                "</workspace_environment>"
            )
        for srv in mcp_map.values():
            srv_tools = await fetch_mcp_tools(
                srv,
                active_conv.workspace_subpath,
                vault=cluster.vault,
                exec_node=exec_node,
                cluster=cluster,
            )
            mcp_tools_only.extend(srv_tools)
            tools_payload.extend(srv_tools)
            t_names = [
                str(t.get("function", {}).get("name") or "")
                for t in srv_tools
                if t.get("function", {}).get("name")
            ]
            active_mcp_lines.append(
                f"- `{srv.id}` ({srv.name}): {srv.description or 'MCP server'}"
                + (f" — tools: {', '.join(t_names[:8])}" if t_names else " — (0 tools discovered)")
            )
        mcp_ctx_lines: list[str] = []
        if active_mcp_lines:
            mcp_ctx_lines.append(
                "Enabled MCP Servers (call `mcp__<id>__<tool>` directly):\n" + "\n".join(active_mcp_lines)
            )
        mcp_ctx_lines.append(
            "Only call tools listed in your active tool schemas. If a task needs an unavailable MCP or skill, "
            "call `suggest_mcp(query, reason)` or `suggest_skill(query, reason)` instead of guessing tool names."
        )
        static_sys_parts.append("\n".join(mcp_ctx_lines))
    if active_conv.tools_enabled:
        tools_payload.extend(ARTIFACT_TOOLS_SCHEMA)
    if active_conv.web_search_enabled:
        tools_payload.extend(WEB_TOOLS_SCHEMA)
    if memory_store is not None and active_conv.memory_mode != "off":
        tools_payload.extend(MEMORY_TOOLS_READ_SCHEMA)
        if active_conv.memory_mode == "read_write":
            tools_payload.extend(MEMORY_TOOLS_WRITE_SCHEMA)
    if media_service is not None and media_service.has_healthy_backend():
        tools_payload.extend(MEDIA_TOOLS_SCHEMA)
    if active_conv.swarm_enabled:
        tools_payload.extend(SWARM_TOOLS_SCHEMA)
        static_sys_parts.append(
            "Swarm orchestration is enabled. For multi-part tasks that benefit from parallel "
            "research, review, or multi-node execution, call `spawn_agent` to launch focused "
            "workers (default `readonly=true`) and `wait_agents` to collect their results."
        )
    from backend.router.chat_tool_schemas import VAULT_TOOLS_SCHEMA
    from backend.router.vault_kb import resolve_vault_root

    if active_conv.vault_enabled and resolve_vault_root() is not None:
        tools_payload.extend(VAULT_TOOLS_SCHEMA)

    static_sys_text = "\n\n".join(static_sys_parts)
    static_prefix_hash, static_prefix_tokens = compute_static_prefix_hash(
        static_sys_text, tools_payload
    )

    # ── Zone B (Dynamic Per-Turn Suffix): memories, summary, active plan, steps, invoked skills, @mentions ──
    ws_key = norm_ws_key(active_conv.workspace_subpath)
    if memory_store is not None and active_conv.memory_mode != "off":
        active_scopes = ["global", f"project:{ws_key}", f"chat:{active_conv.id}"]
        core_mems = await asyncio.to_thread(memory_store.list_core_memories, active_scopes)
        if core_mems:
            core_lines = [
                f"- [{m.id}] ({m.scope}) {m.content}" for m in core_mems
            ]
            dynamic_sys_parts.append(
                "<core_memory>\n" + "\n".join(core_lines) + "\n</core_memory>"
            )

    if active_conv.compacted_summary.strip():
        dynamic_sys_parts.append(
            f"<conversation_summary>\n{active_conv.compacted_summary.strip()}\n</conversation_summary>"
        )

    active_plan = await asyncio.to_thread(store.get_active_approved_plan, active_conv.id)
    if active_plan is not None:
        plan_body = active_plan.content.strip()[:4000]
        dynamic_sys_parts.append(
            f'<active_plan slug="{active_plan.slug}" version="{active_plan.current_version}">\n'
            f"{plan_body}\n</active_plan>"
        )
    if active_conv.steps:
        step_lines = [f"- [{s.status}] {s.title}" for s in active_conv.steps]
        dynamic_sys_parts.append("<current_steps>\n" + "\n".join(step_lines) + "\n</current_steps>")

    if memory_store is not None and active_conv.memory_mode != "off":
        recall_query = user_prompt.strip()
        if not recall_query:
            last_user = next(
                (m.content for m in reversed(all_history) if m.role == "user" and m.content.strip()),
                "",
            )
            recall_query = last_user.strip()
        if recall_query:
            q_emb = await compute_embedding(cluster, recall_query)
            scored_hits = await asyncio.to_thread(
                memory_store.hybrid_search,
                recall_query,
                query_vec=(q_emb[1] if q_emb else None),
                scopes=["global", f"project:{ws_key}"],
                limit=5,
                exclude_core=True,
            )
            recalled_items: list[tuple[Any, float]] = []
            used_chars = 0
            recall_char_budget = max(
                800,
                min(16000, int(cluster.config.router.memory_max_recall_tokens) * 4),
            )
            for rec, sc in scored_hits:
                if sc < 0.12:
                    continue
                cost = len(rec.content) + 48
                if recalled_items and used_chars + cost > recall_char_budget:
                    break
                recalled_items.append((rec, sc))
                used_chars += cost
            if recalled_items:
                rec_lines = [
                    f"- [{rec.id}] ({rec.scope}, {rec.kind}) {rec.content}"
                    for rec, _sc in recalled_items
                ]
                dynamic_sys_parts.append(
                    "<recalled_memory>\n" + "\n".join(rec_lines) + "\n</recalled_memory>"
                )
                await asyncio.to_thread(
                    memory_store.touch_hits, [rec.id for rec, _sc in recalled_items]
                )
                events.append(
                    sse_event(
                        "memory_recalled",
                        {
                            "count": len(recalled_items),
                            "items": [
                                {
                                    "id": rec.id,
                                    "scope": rec.scope,
                                    "kind": rec.kind,
                                    "preview": rec.content[:140],
                                    "score": sc,
                                }
                                for rec, sc in recalled_items
                            ],
                        },
                    )
                )

    if invoked_valid:
        dynamic_sys_parts.append(
            "User explicitly invoked skill(s) for this turn: "
            + ", ".join(f"`/{s}`" for s in dict.fromkeys(invoked_valid))
            + ". Follow their instructions closely."
        )

    if mentions:
        mention_ctx = await _resolve_mentions_context(
            mentions=mentions,
            conv=active_conv,
            cluster=cluster,
            store=store,
        )
        if mention_ctx:
            dynamic_sys_parts.append(f"Pinned @Mention Context:\n{mention_ctx}")

    combined_sys_text = "\n\n".join([*static_sys_parts, *dynamic_sys_parts])
    history_records = [
        m for m in all_history if m.created_at > active_conv.compacted_through_ts
    ]
    openai_msgs = _records_to_openai_messages(combined_sys_text, history_records)
    return events, PreparedChatTurn(
        active_conv=active_conv,
        eff_skills=eff_skills,
        mcp_map=mcp_map,
        mcp_tools_only=mcp_tools_only,
        tools_payload=tools_payload,
        openai_msgs=openai_msgs,
        rules_audit=rules_audit,
        static_prefix_hash=static_prefix_hash,
        static_prefix_tokens=static_prefix_tokens,
    )


async def execute_discovery_tool(
    t_name: str,
    parsed_args: dict[str, Any],
    *,
    data_dir: Path,
    skills_dir: Path,
    mcp_map: dict[str, McpServerConfig],
    eff_skills: list[str],
) -> tuple[bool, str]:
    """Run `suggest_mcp` or `suggest_skill` against local installs and public registries."""
    q = str(parsed_args.get("query") or "").strip()
    reason = str(parsed_args.get("reason") or "").strip()
    if not q:
        return False, f"Missing 'query' argument for {t_name}."
    q_low = q.lower()

    if t_name == "suggest_mcp":
        installed_list = await asyncio.to_thread(load_all_mcp_configs, data_dir)
        local_matches = [
            {
                "id": s.id,
                "name": s.name,
                "description": s.description,
                "enabled_in_chat": s.id in mcp_map,
                "server_enabled": s.enabled,
            }
            for s in installed_list
            if q_low in s.id.lower()
            or q_low in s.name.lower()
            or q_low in (s.description or "").lower()
        ][:6]
        reg_matches: list[dict[str, Any]] = []
        try:
            found_reg = await search_mcp_registry_items(q, limit=6)
            reg_matches = [
                {
                    "id": r.id,
                    "name": r.registry_name,
                    "registry_name": r.registry_name,
                    "description": r.description,
                    "source": r.source,
                }
                for r in found_reg
            ]
        except (httpx.HTTPError, ValueError):
            reg_matches = []
        return True, json.dumps(
            {
                "query": q,
                "reason": reason,
                "local_matches": local_matches,
                "registry_matches": reg_matches,
            }
        )

    installed_skills = await asyncio.to_thread(scan_installed_skills, skills_dir)
    active_sk_set = set(eff_skills)
    local_matches = [
        {
            "id": s.id,
            "name": s.name,
            "description": s.description,
            "enabled_in_chat": s.id in active_sk_set,
            "server_enabled": s.enabled,
        }
        for s in installed_skills
        if q_low in s.id.lower()
        or q_low in s.name.lower()
        or q_low in (s.description or "").lower()
    ][:6]
    sk_reg_matches: list[dict[str, Any]] = []
    try:
        found_sk = await search_skills_registry_items(q, limit=6)
        sk_reg_matches = [
            {
                "id": r.id,
                "name": r.name,
                "source": r.source,
                "installs": r.installs,
            }
            for r in found_sk
        ]
    except (httpx.HTTPError, ValueError):
        sk_reg_matches = []
    return True, json.dumps(
        {
            "query": q,
            "reason": reason,
            "local_matches": local_matches,
            "registry_matches": sk_reg_matches,
        }
    )


async def execute_memory_tool(
    t_name: str,
    parsed_args: dict[str, Any],
    *,
    memory_store: MemoryStore | None,
    conv: ConversationSummary,
    ws_key: str,
    cluster: ClusterState | None = None,
) -> tuple[bool, str]:
    """Execute `memory_search`, `memory_save`, or `memory_forget` against MemoryStore."""
    if memory_store is None or conv.memory_mode == "off":
        return False, "Long-term memory is disabled for this conversation."

    if t_name == "memory_search":
        q = str(parsed_args.get("query") or "").strip()
        if not q:
            return False, "Missing 'query' argument for memory_search."
        raw_scope = str(parsed_args.get("scope") or "all").strip().lower()
        if raw_scope == "all":
            scopes = ["global", f"project:{ws_key}", f"chat:{conv.id}"]
        else:
            scopes = [resolve_memory_scope(raw_scope, ws_key, conv.id)]
        limit = max(1, min(20, int(parsed_args.get("limit") or 6)))
        q_emb = await compute_embedding(cluster, q)
        scored = await asyncio.to_thread(
            memory_store.hybrid_search,
            q,
            query_vec=(q_emb[1] if q_emb else None),
            scopes=scopes,
            limit=limit,
        )
        if not scored:
            return True, f"No memories matched '{q}'."
        await asyncio.to_thread(memory_store.touch_hits, [h.id for h, _sc in scored])
        lines = [
            f"- [{h.id}] ({h.scope}, {h.kind}, score={sc:.2f}) {h.content}"
            + (f" [files: {', '.join(h.file_refs)}]" if h.file_refs else "")
            for h, sc in scored
        ]
        return True, "\n".join(lines)

    if conv.memory_mode != "read_write":
        return False, f"Cannot execute {t_name}: conversation memory_mode is '{conv.memory_mode}'."

    if t_name == "memory_save":
        content = str(parsed_args.get("content") or "").strip()
        if not content:
            return False, "Missing 'content' argument for memory_save."
        scope = resolve_memory_scope(str(parsed_args.get("scope") or "project"), ws_key, conv.id)
        raw_kind = str(parsed_args.get("kind") or "fact").strip().lower()
        kind = raw_kind if raw_kind in ("core", "fact", "decision", "gotcha", "preference") else "fact"
        tags = [str(t) for t in (parsed_args.get("tags") or []) if str(t).strip()]
        file_refs = [str(f) for f in (parsed_args.get("file_refs") or []) if str(f).strip()]
        try:
            emb = await compute_embedding(cluster, content)
            rec, merged = await asyncio.to_thread(
                memory_store.add_or_merge_memory,
                MemoryCreateRequest(
                    scope=scope,
                    kind=kind,  # type: ignore[arg-type]
                    source="agent",
                    content=content,
                    tags=tags,
                    file_refs=file_refs,
                ),
                source_conv_id=conv.id,
                embedding=emb,
            )
            verb = "Merged into existing memory" if merged else "Saved memory"
            return True, f"{verb} [{rec.id}] in scope '{rec.scope}' ({rec.kind})."
        except ValueError as exc:
            return False, str(exc)

    if t_name == "memory_forget":
        mem_id = str(parsed_args.get("memory_id") or "").strip()
        if not mem_id:
            return False, "Missing 'memory_id' argument for memory_forget."
        deleted = await asyncio.to_thread(memory_store.delete_memory, mem_id)
        if not deleted:
            return False, f"Memory '{mem_id}' not found."
        return True, f"Deleted memory [{mem_id}]."

    return False, f"Unknown memory tool: {t_name}"
