"""
Semantic Context & Log Compression for noisy `run_command` outputs, plus contiguous
line-boundary truncation for structured outputs (`read_file`, `grep_search`).

Guarantees:
  - Never silently drops error, traceback, FAILED, AssertionError, panic, or warning lines.
  - Never deletes middle lines from `read_file` or `grep_search` outputs.
  - Preserves raw output in a bounded ring buffer (`RawOutputStore`) for on-demand retrieval.
"""

from __future__ import annotations

import re
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

_PROTECTED_LINE_RE = re.compile(
    r"(?:"
    r"\b(?:error|err|exception|traceback|failed|failure|fatal|panic|assert(?:ionerror)?|"
    r"syntaxerror|typeerror|nameerror|valueerror|keyerror|importerror|attributeerror|"
    r"permissionerror|filenotfounderror|exit(?:ed)?\s+(?:with\s+)?code|warning|warn|"
    r"critical|denied|refused|timeout|timed out)\b"
    r"|^E\s{2,}|^FAILED\s|^ERROR\s|^Traceback\s|^@@\s|^\+\+\+\s|^---\s"
    r")",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class CompressedOutput:
    text: str
    compressed: bool
    output_id: str
    raw_chars: int
    compressed_chars: int
    dropped_lines: int
    kept_error_lines: int


class RawOutputStore:
    """Bounded in-memory ring buffer keeping full raw tool outputs retrievable by ID."""

    def __init__(self, max_items: int = 64, max_item_chars: int = 200_000) -> None:
        self._items: OrderedDict[str, str] = OrderedDict()
        self._max_items = max(8, max_items)
        self._max_item_chars = max(4096, max_item_chars)

    def put(self, raw_text: str) -> str:
        oid = uuid.uuid4().hex[:10]
        if len(raw_text) <= self._max_item_chars:
            self._items[oid] = raw_text
        else:
            marker = (
                f"\n... [raw output truncated at {self._max_item_chars} chars; "
                f"original length {len(raw_text)} chars]"
            )
            keep = max(0, self._max_item_chars - len(marker))
            self._items[oid] = raw_text[:keep] + marker
        while len(self._items) > self._max_items:
            self._items.popitem(last=False)
        return oid

    def get(self, output_id: str) -> str | None:
        return self._items.get(output_id)


default_raw_output_store = RawOutputStore()


def compress_tool_output(
    raw_text: str,
    *,
    max_chars: int = 6000,
    tool_name: str = "",
    store: RawOutputStore | None = default_raw_output_store,
) -> CompressedOutput:
    """
    Prune repetitive/boilerplate lines from oversized tool output while preserving 100%
    of error/traceback/assertion lines and head/tail context.
    """
    raw_len = len(raw_text)
    if raw_len <= max_chars:
        return CompressedOutput(
            text=raw_text,
            compressed=False,
            output_id="",
            raw_chars=raw_len,
            compressed_chars=raw_len,
            dropped_lines=0,
            kept_error_lines=0,
        )

    output_id = store.put(raw_text) if store is not None else ""
    lines = raw_text.splitlines()
    n = len(lines)
    if n <= 30:
        # Single huge lines (e.g. minified JSON) — keep head + tail safely
        half = max(256, (max_chars - 120) // 2)
        trimmed = (
            f"{raw_text[:half]}\n"
            f"... [compressed {raw_len - max_chars} chars; raw_id={output_id}] ...\n"
            f"{raw_text[-half:]}"
        )
        return CompressedOutput(
            text=trimmed,
            compressed=True,
            output_id=output_id,
            raw_chars=raw_len,
            compressed_chars=len(trimmed),
            dropped_lines=0,
            kept_error_lines=0,
        )

    keep_mask = [False] * n
    head_keep = min(12, n)
    tail_keep = min(20, n)
    for i in range(head_keep):
        keep_mask[i] = True
    for i in range(max(0, n - tail_keep), n):
        keep_mask[i] = True

    kept_error_lines = 0
    for i, line in enumerate(lines):
        if _PROTECTED_LINE_RE.search(line):
            kept_error_lines += 1
            # Keep the error line plus 1 line of surrounding context
            for j in range(max(0, i - 1), min(n, i + 2)):
                keep_mask[j] = True

    out_lines: list[str] = []
    dropped = 0
    run_dropped = 0
    for i, line in enumerate(lines):
        if keep_mask[i]:
            if run_dropped > 0:
                out_lines.append(
                    f"... [pruned {run_dropped} boilerplate lines; raw_id={output_id}] ..."
                )
                run_dropped = 0
            out_lines.append(line)
        else:
            dropped += 1
            run_dropped += 1
    if run_dropped > 0:
        out_lines.append(f"... [pruned {run_dropped} boilerplate lines; raw_id={output_id}] ...")

    result_text = "\n".join(out_lines)
    if len(result_text) > max_chars * 2 and kept_error_lines == 0:
        half = max(512, (max_chars - 120) // 2)
        result_text = (
            f"{result_text[:half]}\n"
            f"... [compressed {tool_name or 'tool'} output ({raw_len} -> {max_chars} chars); raw_id={output_id}] ...\n"
            f"{result_text[-half:]}"
        )

    return CompressedOutput(
        text=result_text,
        compressed=True,
        output_id=output_id,
        raw_chars=raw_len,
        compressed_chars=len(result_text),
        dropped_lines=dropped,
        kept_error_lines=kept_error_lines,
    )


def truncate_structured_output(
    raw_text: str,
    *,
    max_chars: int,
    tool_name: str,
    guidance: str,
    store: RawOutputStore | None = default_raw_output_store,
) -> CompressedOutput:
    """
    Truncate oversized structured tool outputs (`read_file`, `grep_search`) strictly at the end
    on a line boundary so middle lines before the cut are never dropped.
    """
    raw_len = len(raw_text)
    if raw_len <= max_chars:
        return CompressedOutput(
            text=raw_text,
            compressed=False,
            output_id="",
            raw_chars=raw_len,
            compressed_chars=raw_len,
            dropped_lines=0,
            kept_error_lines=0,
        )

    output_id = store.put(raw_text) if store is not None else ""
    cut = raw_text.rfind("\n", 0, max_chars)
    if cut > max_chars // 2:
        prefix = raw_text[:cut]
    else:
        prefix = raw_text[:max_chars]

    total_lines = len(raw_text.splitlines())
    kept_lines = len(prefix.splitlines())
    dropped_lines = max(0, total_lines - kept_lines)
    shown_chars = len(prefix)
    footer = (
        f"\n... [truncated {tool_name or 'tool'} output: showing {shown_chars}/{raw_len} chars "
        f"({dropped_lines} lines omitted; raw_id={output_id}). {guidance}]"
    )
    truncated = f"{prefix}{footer}"
    return CompressedOutput(
        text=truncated,
        compressed=True,
        output_id=output_id,
        raw_chars=raw_len,
        compressed_chars=len(truncated),
        dropped_lines=dropped_lines,
        kept_error_lines=0,
    )


_EXISTING_RAW_ID_RE = re.compile(r"raw_id=([0-9a-fA-F]{6,16})")


def decay_stale_tool_outputs(
    messages: list[dict[str, Any]],
    *,
    keep_recent_rounds: int = 2,
    trigger_total_chars: int = 24_000,
    per_msg_threshold: int = 1_500,
    store: RawOutputStore | None = default_raw_output_store,
) -> tuple[list[dict[str, Any]], int]:
    """
    Compact verbose `role == "tool"` messages from rounds older than the last
    `keep_recent_rounds` tool-bearing assistant messages once total in-flight tool
    chars exceed `trigger_total_chars`. Never mutates `messages` in place.
    """
    tool_indices = [
        idx
        for idx, m in enumerate(messages)
        if m.get("role") == "tool" and isinstance(m.get("content"), str)
    ]
    total_tool_chars = sum(len(messages[idx]["content"]) for idx in tool_indices)
    if total_tool_chars <= trigger_total_chars:
        return messages, 0

    round_asst_indices = [
        idx
        for idx, m in enumerate(messages)
        if m.get("role") == "assistant" and bool(m.get("tool_calls"))
    ]
    if len(round_asst_indices) <= keep_recent_rounds:
        return messages, 0

    cutoff_idx = round_asst_indices[-keep_recent_rounds] if keep_recent_rounds > 0 else len(messages)
    out = list(messages)
    decayed_count = 0

    for idx in tool_indices:
        if idx >= cutoff_idx:
            continue
        msg = messages[idx]
        content: str = msg["content"]
        if len(content) <= per_msg_threshold:
            continue
        existing_match = _EXISTING_RAW_ID_RE.search(content)
        if existing_match:
            raw_id = existing_match.group(1)
        elif store is not None:
            raw_id = store.put(content)
        else:
            raw_id = ""
        non_empty = [ln for ln in content.splitlines() if ln.strip()]
        head = non_empty[:3]
        tail = non_empty[-2:] if len(non_empty) > 3 else []
        preview_parts = list(head)
        if tail:
            preview_parts.append("...")
            preview_parts.extend(tail)
        preview = "\n".join(preview_parts)
        omitted = max(0, len(content) - len(preview))
        raw_note = f"; raw_id={raw_id}" if raw_id else ""
        decayed_text = (
            f"{preview}\n"
            f"[decayed: {omitted} chars omitted from earlier round{raw_note}; "
            f"call read_file/grep_search again if exact lines needed]"
        )
        new_msg = dict(msg)
        new_msg["content"] = decayed_text
        out[idx] = new_msg
        decayed_count += 1

    return out, decayed_count
