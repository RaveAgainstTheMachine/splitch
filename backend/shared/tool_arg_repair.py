"""
Deterministic tool-argument JSON repair and lightweight schema coercion for local LLMs.

Prevents silent `{}` execution when models emit slightly malformed JSON (markdown fences,
trailing commas, raw control characters inside strings, truncated closing delimiters, or
single-quoted Python dict literals). Fails closed with schema guidance when unrepairable.
"""

from __future__ import annotations

import ast
import json
import re
from dataclasses import dataclass, field
from typing import Any

_FENCE_RE = re.compile(r"^\s*```(?:json|JSON)?\s*\n?(.*?)\n?\s*```\s*$", re.DOTALL)
_TRAILING_COMMA_RE = re.compile(r",\s*([}\]])")


@dataclass(frozen=True)
class ToolArgParseResult:
    ok: bool
    args: dict[str, Any] = field(default_factory=dict)
    repaired: bool = False
    error: str | None = None


def _expected_props_hint(tool_schema: dict[str, Any] | None) -> str:
    if not isinstance(tool_schema, dict):
        return ""
    fn = tool_schema.get("function") if isinstance(tool_schema.get("function"), dict) else tool_schema
    params = fn.get("parameters") if isinstance(fn.get("parameters"), dict) else {}
    props = params.get("properties") if isinstance(params.get("properties"), dict) else {}
    req = params.get("required") if isinstance(params.get("required"), list) else []
    if not props:
        return ""
    names = ", ".join(sorted(str(k) for k in props))
    if req:
        req_str = ", ".join(str(r) for r in req)
        return f" Expected object properties: {names} (required: {req_str})."
    return f" Expected object properties: {names}."


def _escape_control_chars_in_strings(text: str) -> str:
    out: list[str] = []
    in_str = False
    escaped = False
    for ch in text:
        if escaped:
            out.append(ch)
            escaped = False
            continue
        if in_str:
            if ch == "\\":
                out.append(ch)
                escaped = True
            elif ch == '"':
                out.append(ch)
                in_str = False
            elif ch == "\n":
                out.append("\\n")
            elif ch == "\r":
                out.append("\\r")
            elif ch == "\t":
                out.append("\\t")
            else:
                out.append(ch)
        else:
            if ch == '"':
                in_str = True
            out.append(ch)
    return "".join(out)


def _close_truncated_json(text: str, max_closers: int = 4) -> str:
    stack: list[str] = []
    in_str = False
    escaped = False
    for ch in text:
        if escaped:
            escaped = False
            continue
        if in_str:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            stack.append("}")
        elif ch == "[":
            stack.append("]")
        elif ch in ("}", "]") and stack and stack[-1] == ch:
            stack.pop()
    closers: list[str] = []
    if in_str:
        closers.append('"')
    closers.extend(reversed(stack))
    if not closers or len(closers) > max_closers:
        return text
    return text + "".join(closers)


def _coerce_args_to_schema(
    args: dict[str, Any], tool_schema: dict[str, Any] | None
) -> dict[str, Any]:
    if not isinstance(tool_schema, dict):
        return args
    fn = tool_schema.get("function") if isinstance(tool_schema.get("function"), dict) else tool_schema
    params = fn.get("parameters") if isinstance(fn.get("parameters"), dict) else {}
    props = params.get("properties") if isinstance(params.get("properties"), dict) else {}
    if not props:
        return args
    coerced = dict(args)
    for key, val in args.items():
        spec = props.get(key)
        if not isinstance(spec, dict) or val is None:
            continue
        expected_type = spec.get("type")
        if expected_type == "integer" and isinstance(val, str):
            raw_s = val.strip()
            if re.fullmatch(r"[+-]?\d+", raw_s):
                coerced[key] = int(raw_s)
        elif expected_type == "number" and isinstance(val, str):
            raw_s = val.strip()
            try:
                num = float(raw_s)
                coerced[key] = num
            except ValueError:
                pass
        elif expected_type == "boolean" and isinstance(val, str):
            low = val.strip().lower()
            if low == "true":
                coerced[key] = True
            elif low == "false":
                coerced[key] = False
    return coerced


def _try_parse_dict(candidate: str) -> tuple[bool, dict[str, Any] | None, bool]:
    """Return `(parsed_ok, dict_or_none, is_non_dict)`."""
    try:
        obj = json.loads(candidate)
    except (ValueError, TypeError):
        return False, None, False
    if isinstance(obj, dict):
        return True, obj, False
    return False, None, True


def parse_and_repair_tool_args(
    raw_args: str | dict[str, Any] | None,
    tool_schema: dict[str, Any] | None = None,
) -> ToolArgParseResult:
    """Parse tool arguments strictly, apply deterministic repairs, or fail closed."""
    if raw_args is None:
        return ToolArgParseResult(ok=True, args={}, repaired=False)
    if isinstance(raw_args, dict):
        return ToolArgParseResult(
            ok=True,
            args=_coerce_args_to_schema(raw_args, tool_schema),
            repaired=False,
        )
    if not isinstance(raw_args, str):
        hint = _expected_props_hint(tool_schema)
        return ToolArgParseResult(
            ok=False,
            error=f"Tool arguments must be a JSON object string, got {type(raw_args).__name__}.{hint}",
        )

    stripped = raw_args.strip()
    if not stripped:
        return ToolArgParseResult(ok=True, args={}, repaired=False)

    ok_strict, strict_dict, is_non_dict = _try_parse_dict(stripped)
    if ok_strict and strict_dict is not None:
        return ToolArgParseResult(
            ok=True,
            args=_coerce_args_to_schema(strict_dict, tool_schema),
            repaired=False,
        )
    if is_non_dict:
        hint = _expected_props_hint(tool_schema)
        return ToolArgParseResult(
            ok=False,
            error=f"Tool arguments must be a JSON object, not a JSON scalar/array.{hint}",
        )

    # Deterministic repair pipeline
    candidate = stripped
    fence_match = _FENCE_RE.match(candidate)
    if fence_match:
        candidate = fence_match.group(1).strip()

    first_brace = candidate.find("{")
    if first_brace > 0:
        last_brace = candidate.rfind("}")
        if last_brace > first_brace:
            candidate = candidate[first_brace : last_brace + 1]
        else:
            candidate = candidate[first_brace:]

    # Apply progressive repairs (each stage accumulates cleanly)
    variants: list[str] = [candidate]
    no_trailing = _TRAILING_COMMA_RE.sub(r"\1", candidate)
    if no_trailing != candidate:
        variants.append(no_trailing)
    escaped_ctrl = _escape_control_chars_in_strings(no_trailing)
    if escaped_ctrl not in variants:
        variants.append(escaped_ctrl)
    closed = _close_truncated_json(escaped_ctrl)
    if closed not in variants:
        variants.append(closed)
    closed_no_trail = _TRAILING_COMMA_RE.sub(r"\1", closed)
    if closed_no_trail not in variants:
        variants.append(closed_no_trail)

    saw_non_dict = False
    for var in variants:
        parsed_ok, parsed_dict, non_dict = _try_parse_dict(var)
        if parsed_ok and parsed_dict is not None:
            return ToolArgParseResult(
                ok=True,
                args=_coerce_args_to_schema(parsed_dict, tool_schema),
                repaired=True,
            )
        if non_dict:
            saw_non_dict = True

    # Fallback: single-quoted Python dict literal (e.g., {'path': 'a.py', 'flag': True})
    for var in (candidate, no_trailing, closed_no_trail):
        try:
            lit = ast.literal_eval(var)
        except (ValueError, SyntaxError, TypeError, MemoryError):
            continue
        if isinstance(lit, dict) and all(isinstance(k, str) for k in lit):
            return ToolArgParseResult(
                ok=True,
                args=_coerce_args_to_schema(lit, tool_schema),
                repaired=True,
            )
        if not isinstance(lit, dict):
            saw_non_dict = True

    hint = _expected_props_hint(tool_schema)
    if saw_non_dict:
        return ToolArgParseResult(
            ok=False,
            error=f"Tool arguments must be a JSON object, not a JSON scalar/array.{hint}",
        )
    snippet = stripped[:120].replace("\n", "\\n")
    return ToolArgParseResult(
        ok=False,
        error=f"Malformed tool argument JSON (could not repair): '{snippet}'.{hint}",
    )
