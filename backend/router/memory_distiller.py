"""Background `fast`-node memory distillation worker for Splitch."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
from typing import TYPE_CHECKING, Any

import httpx

from backend.router.chat_context import norm_ws_key, resolve_memory_scope
from backend.router.memory_store import (
    MemoryStore,
    compute_embedding,
    redact_secrets,
)
from backend.router.policy import resolve_route
from backend.shared.models import (
    ChatMessageRecord,
    ConversationSummary,
    MemoryCreateRequest,
    MemoryKind,
    MemoryRecord,
)

if TYPE_CHECKING:
    from backend.router.chat_store import ChatStore
    from backend.router.telemetry import ClusterState

logger = logging.getLogger("splitch.memory_distiller")

_DISTILL_SYSTEM_PROMPT = (
    "You extract durable, reusable engineering memories from a conversation transcript. "
    "Return ONLY a JSON array of at most 3 atomic memory objects (or [] if nothing worth saving). "
    "Each object MUST have:\n"
    '- "content": concise standalone fact/decision/gotcha/preference (no secrets or transient chatter)\n'
    '- "kind": one of "fact", "decision", "gotcha", "preference"\n'
    '- "scope": "project" | "global" | "chat"\n'
    '- "tags": array of short keyword strings\n'
    '- "file_refs": array of workspace-relative file paths mentioned (e.g. ["backend/router/app.py"])\n'
    '- "confidence": float 0.0..1.0 (omit anything below 0.70)\n'
    '- "supersedes_id": optional existing memory ID string if this directly contradicts/replaces it\n'
    "Output raw JSON array only, no markdown commentary."
)

_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)
_VALID_DISTILL_KINDS: set[str] = {"fact", "decision", "gotcha", "preference", "core"}


def parse_distill_payload(raw_text: str) -> list[dict[str, Any]]:
    """Extract a JSON list of memory candidates from an LLM completion."""
    text = (raw_text or "").strip()
    if not text:
        return []
    m = _JSON_FENCE_RE.search(text)
    if m:
        text = m.group(1).strip()
    else:
        start = text.find("[")
        end = text.rfind("]")
        if start != -1 and end > start:
            text = text[start : end + 1]
    try:
        parsed = json.loads(text)
    except ValueError:
        return []
    if not isinstance(parsed, list):
        return []
    return [item for item in parsed if isinstance(item, dict)][:3]


async def distill_conversation(
    cluster: ClusterState,
    chat_store: ChatStore,
    memory_store: MemoryStore,
    conv: ConversationSummary,
    *,
    messages: list[ChatMessageRecord] | None = None,
    reason: str = "idle",
) -> list[MemoryRecord]:
    """Extract up to 3 high-confidence memories using the configured `fast` model alias."""
    if not cluster.config.router.memory_auto_extract:
        return []
    if conv.memory_mode != "read_write":
        return []

    extract_model = (cluster.config.router.memory_extract_model or "fast").strip()
    if not extract_model or extract_model not in cluster.aliases:
        return []

    msgs = messages if messages is not None else await asyncio.to_thread(chat_store.list_messages, conv.id)
    tail = [m for m in msgs[-16:] if (m.content or "").strip()]
    if not tail:
        return []

    ws_key = norm_ws_key(conv.workspace_subpath)
    active_scopes = ["global", f"project:{ws_key}", f"chat:{conv.id}"]
    existing = await asyncio.to_thread(
        memory_store.list_memories, scopes=active_scopes, limit=20
    )

    lines: list[str] = []
    if existing:
        lines.append("[Existing Memories (use id in supersedes_id ONLY if contradicted)]")
        for rec in existing[:20]:
            lines.append(f"- [{rec.id}] ({rec.scope}, {rec.kind}) {rec.content[:180]}")
        lines.append("")

    lines.append(f"[Conversation Transcript ({reason})]")
    for m in tail:
        role_tag = m.role.upper() if not m.tool_name else f"TOOL({m.tool_name})"
        body = (m.content or "").strip()
        if len(body) > 700:
            body = body[:700] + " ...[truncated]"
        lines.append(f"{role_tag}: {body}")

    user_payload = "\n".join(lines)[:10_000]
    req_body: dict[str, Any] = {
        "model": extract_model,
        "stream": False,
        "temperature": 0.1,
        "max_tokens": 600,
        "chat_template_kwargs": {"enable_thinking": False},
        "messages": [
            {"role": "system", "content": _DISTILL_SYSTEM_PROMPT},
            {"role": "user", "content": user_payload},
        ],
    }
    decision, _ = resolve_route(
        endpoint="/v1/chat/completions",
        requested_model=extract_model,
        body=req_body,
        nodes=cluster.nodes,
        aliases=cluster.aliases,
        control=cluster.control,
        guards=cluster.config.guards,
        heavy_char_threshold=cluster.config.router.auto_heavy_char_threshold,
    )
    if decision is None:
        return []

    req_body["model"] = decision.target_model
    target_url, upstream_auth = cluster.resolve_upstream_target(
        decision, "/v1/chat/completions"
    )

    raw_reply = ""
    try:
        if getattr(cluster, "_proxy_client", None) is not None:
            resp = await cluster.proxy_client.post(
                target_url, json=req_body, auth=upstream_auth, timeout=15.0
            )
        else:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.post(target_url, json=req_body, auth=upstream_auth)
        if resp.status_code != 200:
            return []
        data = resp.json()
        raw_reply = str(
            ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        )
    except (httpx.HTTPError, ValueError, TypeError) as exc:
        logger.debug("Memory distillation skipped (%s): %s", reason, exc)
        return []

    candidates = parse_distill_payload(raw_reply)
    if not candidates:
        return []

    existing_ids = {rec.id for rec in existing}
    saved: list[MemoryRecord] = []
    for item in candidates:
        try:
            conf = float(item.get("confidence", 0.0))
        except (TypeError, ValueError):
            continue
        if conf < 0.70:
            continue

        raw_content = str(item.get("content") or "").strip()
        cleaned_content = redact_secrets(raw_content).strip()
        if not cleaned_content or len(cleaned_content) < 8:
            continue

        raw_kind = str(item.get("kind") or "fact").strip().lower()
        kind: MemoryKind = (
            raw_kind if raw_kind in _VALID_DISTILL_KINDS else "fact"
        )  # type: ignore[assignment]
        scope = resolve_memory_scope(str(item.get("scope") or "project"), ws_key, conv.id)
        tags = [str(t).strip() for t in (item.get("tags") or []) if str(t).strip()][:8]
        file_refs = [
            str(f).strip() for f in (item.get("file_refs") or []) if str(f).strip()
        ][:8]

        emb = await compute_embedding(cluster, cleaned_content)
        try:
            rec, _merged = await asyncio.to_thread(
                memory_store.add_or_merge_memory,
                MemoryCreateRequest(
                    scope=scope,
                    kind=kind,
                    source="auto_distill",
                    content=cleaned_content,
                    tags=tags,
                    file_refs=file_refs,
                    importance=min(0.9, max(0.4, conf)),
                    confidence=min(1.0, conf),
                ),
                source_conv_id=conv.id,
                embedding=emb,
            )
            saved.append(rec)
        except ValueError:
            continue

        supersedes_id = str(item.get("supersedes_id") or "").strip()
        if supersedes_id and supersedes_id != rec.id and supersedes_id in existing_ids:
            await asyncio.to_thread(memory_store.delete_memory, supersedes_id)
            existing_ids.discard(supersedes_id)

    return saved


class MemoryDistillScheduler:
    """Debounced per-conversation idle distiller (`>= 4` new messages, `>= 45s` idle)."""

    def __init__(self) -> None:
        self._last_count: dict[str, int] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}

    def mark_distilled(self, conv_id: str, msg_count: int) -> None:
        self._last_count[conv_id] = max(0, int(msg_count))

    def schedule_idle(
        self,
        *,
        cluster: ClusterState,
        chat_store: ChatStore,
        memory_store: MemoryStore,
        conv_id: str,
        current_msg_count: int,
        delay_s: float = 45.0,
    ) -> bool:
        prev_task = self._tasks.pop(conv_id, None)
        if prev_task is not None and not prev_task.done():
            prev_task.cancel()

        last_n = self._last_count.get(conv_id, 0)
        if (current_msg_count - last_n) < 4:
            return False

        async def _runner() -> None:
            try:
                await asyncio.sleep(max(0.0, float(delay_s)))
                conv = await asyncio.to_thread(chat_store.get_conversation, conv_id)
                if conv is None or conv.memory_mode != "read_write":
                    return
                msgs = await asyncio.to_thread(chat_store.list_messages, conv_id)
                if (len(msgs) - self._last_count.get(conv_id, 0)) < 4:
                    return
                await distill_conversation(
                    cluster,
                    chat_store,
                    memory_store,
                    conv,
                    messages=msgs,
                    reason="idle",
                )
                self._last_count[conv_id] = len(msgs)
            except asyncio.CancelledError:
                return
            except Exception as exc:  # noqa: BLE001
                logger.debug("Idle distillation error for %s: %s", conv_id, exc)
            finally:
                cur = self._tasks.get(conv_id)
                if cur is asyncio.current_task():
                    self._tasks.pop(conv_id, None)

        self._tasks[conv_id] = asyncio.create_task(_runner())
        return True

    async def shutdown(self) -> None:
        tasks = list(self._tasks.values())
        self._tasks.clear()
        for t in tasks:
            if not t.done():
                t.cancel()
        for t in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await t
