"""
Agent-side per-workspace ACL enforcement (`deny` | `read-only` | `read-write` | `exec`).

Configuration source (first present wins):
  1. `SPLITCH_WORKSPACE_ACL` env var — either inline JSON dict or path to a JSON file
  2. `<default_data_root()>/workspace_acl.json`

Schema:
  {
    "default": "read-only",
    "rules": {
      "private-secrets": "deny",
      "docs": "read-only",
      "apps/demo": "read-write",
      "AntiGravity/ai_orchestrator": "exec"
    }
  }

If neither env var nor file exists, returns default `"exec"` so existing opt-in
`--enable-tools` installs continue operating unchanged until an ACL is configured.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Literal

from fastapi import HTTPException

from backend.router.config import default_data_root

AclLevel = Literal["deny", "read-only", "read-write", "exec"]

_LEVEL_RANK: dict[str, int] = {
    "deny": 0,
    "read-only": 1,
    "read-write": 2,
    "exec": 3,
}

_TOOL_REQUIRED_LEVEL: dict[str, AclLevel] = {
    "list_dir": "read-only",
    "read_file": "read-only",
    "grep_search": "read-only",
    "git_status": "read-only",
    "git_diff": "read-only",
    "git_log": "read-only",
    "write_file": "read-write",
    "edit_file": "read-write",
    "run_command": "exec",
    "mcp_execute": "exec",
}


def _norm_subpath(raw: str) -> str:
    cleaned = (raw or "").replace("\\", "/").strip().strip("/")
    parts = [p for p in cleaned.split("/") if p and p != "."]
    norm = "/".join(parts)
    if sys.platform == "win32":
        return norm.lower()
    return norm


def _norm_level(raw: object, fallback: AclLevel = "deny") -> AclLevel:
    s = str(raw or "").strip().lower()
    if s in _LEVEL_RANK:
        return s  # type: ignore[return-value]
    return fallback


def load_workspace_acl() -> tuple[AclLevel, dict[str, AclLevel], bool]:
    """Return `(default_level, normalized_rules, configured)`."""
    raw_env = os.getenv("SPLITCH_WORKSPACE_ACL", "").strip()
    data: dict | None = None
    if raw_env:
        if raw_env.startswith("{"):
            try:
                parsed = json.loads(raw_env)
                if isinstance(parsed, dict):
                    data = parsed
            except ValueError as exc:
                raise HTTPException(
                    status_code=500, detail=f"Invalid SPLITCH_WORKSPACE_ACL JSON: {exc}"
                ) from exc
        else:
            p = Path(raw_env).expanduser()
            if not p.is_file():
                # Fail closed when an explicit ACL file path is configured but missing
                return "deny", {}, True
            try:
                parsed = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    data = parsed
            except (OSError, ValueError):
                return "deny", {}, True
    else:
        acl_file = default_data_root() / "workspace_acl.json"
        if acl_file.is_file():
            try:
                parsed = json.loads(acl_file.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    data = parsed
            except (OSError, ValueError):
                return "deny", {}, True

    if data is None:
        return "exec", {}, False

    default_lvl = _norm_level(data.get("default"), fallback="deny")
    rules_raw = data.get("rules")
    rules: dict[str, AclLevel] = {}
    if isinstance(rules_raw, dict):
        for k, v in rules_raw.items():
            rules[_norm_subpath(str(k))] = _norm_level(v, fallback="deny")
    return default_lvl, rules, True


def effective_workspace_acl(subpath: str) -> tuple[AclLevel, bool]:
    """Resolve effective ACL level for `subpath` using longest prefix match."""
    default_lvl, rules, configured = load_workspace_acl()
    if not configured:
        return "exec", False
    norm = _norm_subpath(subpath)
    if norm in rules:
        return rules[norm], True
    best_len = -1
    best_lvl: AclLevel = default_lvl
    for prefix, lvl in rules.items():
        if not prefix:
            if best_len < 0:
                best_len = 0
                best_lvl = lvl
            continue
        if (norm == prefix or norm.startswith(f"{prefix}/")) and len(prefix) > best_len:
            best_len = len(prefix)
            best_lvl = lvl
    return best_lvl, True


def require_workspace_acl(subpath: str, required: AclLevel) -> None:
    """Raise HTTP 403 if the Agent's ACL for `subpath` does not satisfy `required`."""
    level, configured = effective_workspace_acl(subpath)
    if not configured:
        return
    if _LEVEL_RANK[level] < _LEVEL_RANK[required]:
        label = _norm_subpath(subpath) or "."
        raise HTTPException(
            status_code=403,
            detail=(
                f"Workspace ACL denied '{required}' access on '{label}' "
                f"(effective level: '{level}')."
            ),
        )


def required_level_for_tool(tool_name: str) -> AclLevel:
    return _TOOL_REQUIRED_LEVEL.get(tool_name, "exec")
