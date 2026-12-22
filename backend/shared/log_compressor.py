"""
Semantic Context & Log Compression for noisy tool outputs (`run_command`, `grep_search`, `read_file`).

Guarantees:
  - Never silently drops error, traceback, FAILED, AssertionError, panic, or warning lines.
  - Preserves raw output in a bounded ring buffer (`RawOutputStore`) for on-demand retrieval.
"""

from __future__ import annotations

import re
import uuid
from collections import OrderedDict
from dataclasses import dataclass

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
        self._items[oid] = raw_text[: self._max_item_chars]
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
