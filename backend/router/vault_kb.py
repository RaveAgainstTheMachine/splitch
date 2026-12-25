"""
Obsidian-Compatible Markdown Knowledge Vault (`vault_search`, `vault_read`, `vault_write`, `vault_add_todo`).

Security invariants:
  - Strictly opt-in via `SPLITCH_VAULT_PATH` (or explicit `vault_root` parameter).
  - Confined to `vault_root` via `Path.resolve().is_relative_to(...)` (blocks traversal & symlink escapes).
  - Secret-scrub guard refuses writing raw API keys, tokens, or private keys (`bw://` pointers only).
  - `vault_write` and `vault_add_todo` are in `APPROVAL_REQUIRED_TOOLS` (HITL approval gated).
  - `vault_search` and `vault_read` are tainted under `is_turn_tainted` (`vault_*` prefix).
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import secrets
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----(?:[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----)?")),
    ("openai_or_anthropic_key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("stripe_key", re.compile(r"\b(?:sk|rk|pk)_(?:live|test)_[A-Za-z0-9]{16,}\b")),
    ("splitch_api_key", re.compile(r"\bsp_[A-Za-z0-9_-]{20,}\b")),
    ("github_token", re.compile(r"\b(?:(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{22,})\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("gcp_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{12,}\b")),
    ("jwt_token", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")),
    ("wireguard_key", re.compile(r"(?i)\b(?:PrivateKey|PresharedKey)\s*=\s*[A-Za-z0-9+/]{40,}={0,2}")),
    ("auth_header", re.compile(r"(?i)\b(?:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{12,}")),
    ("url_credentials", re.compile(r"\b[a-z][a-z0-9+.-]*://[^/\s:@]+:[^/\s@]+@")),
    (
        "credential_assignment",
        re.compile(
            r"(?i)\b(?:password|passwd|secret|api[_-]?key|access[_-]?token|auth[_-]?token|"
            r"private[_-]?key|SPLITCH_API_KEY|SPLITCH_AGENT_TOKEN)\s*[:=]\s*['\"]?[^\s'\"`]{8,}"
        ),
    ),
)


def resolve_vault_root(override: Path | None = None) -> Path | None:
    if override is not None:
        return override.expanduser().resolve()
    raw = os.getenv("SPLITCH_VAULT_PATH", "").strip()
    if not raw:
        return None
    p = Path(raw).expanduser()
    return p.resolve() if p.exists() else p


def find_secret_violations(text: str) -> list[str]:
    """Detect raw secrets that must never be written into a Markdown knowledge vault."""
    hits: list[str] = []
    for label, pat in _SECRET_PATTERNS:
        if pat.search(text or ""):
            hits.append(label)
    return hits


def redact_secrets(text: str) -> str:
    """Replace any matched secret pattern with `[REDACTED:<label>]` before leaving the vault."""
    scrubbed = text or ""
    for label, pat in _SECRET_PATTERNS:
        scrubbed = pat.sub(f"[REDACTED:{label}]", scrubbed)
    return scrubbed


def _safe_note_path(vault_root: Path, rel_path: str) -> Path:
    cleaned = (rel_path or "").strip().lstrip("/\\")
    if not cleaned or "\x00" in cleaned:
        raise ValueError("Vault note path cannot be empty")
    if not cleaned.lower().endswith(".md"):
        cleaned = f"{cleaned}.md"
    raw_parts = Path(cleaned.replace("\\", "/")).parts
    for part in raw_parts:
        if part in (".", ".."):
            continue
        if part.startswith("."):
            raise ValueError(f"Hidden path access blocked in vault: '{rel_path}'")
    root_resolved = vault_root.resolve()
    # Reject symlinks anywhere along the path before resolving
    walk = root_resolved
    for part in raw_parts:
        if part in (".", ""):
            continue
        if part == "..":
            walk = walk.parent
            continue
        walk = walk / part
        if walk.is_symlink():
            raise ValueError(f"Symlink access blocked in vault: '{rel_path}'")
    candidate = (root_resolved / cleaned).resolve()
    if not candidate.is_relative_to(root_resolved):
        raise ValueError(f"Path traversal blocked: '{rel_path}' escapes vault root")
    return candidate


def _iter_vault_notes(root_resolved: Path) -> list[Path]:
    """Yield non-hidden Markdown notes strictly inside `root_resolved` (blocking symlinks)."""
    notes: list[Path] = []
    for md_file in sorted(root_resolved.rglob("*.md")):
        rel_parts = md_file.relative_to(root_resolved).parts
        if any(part.startswith(".") for part in rel_parts):
            continue
        # Reject symlinks anywhere along the relative path (internal or external)
        walk = root_resolved
        has_symlink = False
        for part in rel_parts:
            walk = walk / part
            if walk.is_symlink():
                has_symlink = True
                break
        if has_symlink:
            continue
        try:
            if not md_file.resolve().is_relative_to(root_resolved):
                continue
        except OSError:
            continue
        notes.append(md_file)
    return notes


def vault_search_sync(vault_root: Path, query: str, *, limit: int = 10) -> list[dict[str, Any]]:
    """Search Markdown notes in `vault_root` by case-insensitive keyword/token scoring."""
    if not vault_root.is_dir():
        return []
    terms = [t.lower() for t in re.findall(r"[a-zA-Z0-9_.-]+", query or "") if len(t) >= 2]
    if not terms:
        return []
    root_resolved = vault_root.resolve()
    scored: list[tuple[int, str, str]] = []
    for md_file in _iter_vault_notes(root_resolved):
        try:
            raw_text = md_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        # Redact full text BEFORE scoring/splitting so multi-line secrets (e.g. PEM bodies)
        # cannot leak in snippets or act as search oracles.
        text = redact_secrets(raw_text)
        low = text.lower()
        rel = md_file.relative_to(root_resolved).as_posix()
        rel_low = rel.lower()
        score = 0
        for term in terms:
            if term in rel_low:
                score += 5
            hits = low.count(term)
            if hits:
                score += min(hits, 10)
        if score <= 0:
            continue
        snippet = ""
        for line in text.splitlines():
            if any(t in line.lower() for t in terms):
                snippet = line.strip()[:220]
                break
        scored.append((score, rel, snippet))

    scored.sort(key=lambda item: (-item[0], item[1]))
    return [
        {"path": rel, "score": sc, "snippet": snip}
        for sc, rel, snip in scored[: max(1, min(limit, 50))]
    ]


def vault_read_sync(vault_root: Path, rel_path: str, *, max_chars: int = 24_000) -> str:
    note_path = _safe_note_path(vault_root, rel_path)
    if not note_path.is_file():
        raise FileNotFoundError(f"Vault note '{rel_path}' not found")
    text = redact_secrets(note_path.read_text(encoding="utf-8", errors="replace"))
    if len(text) > max_chars:
        return text[:max_chars] + f"\n... [truncated at {max_chars} chars]"
    return text


def _atomic_write_note_sync(vault_root: Path, note_path: Path, content: str) -> int:
    """Atomically write UTF-8 note text via a unique O_CREAT|O_EXCL temp file without following symlinks."""
    root_resolved = vault_root.resolve()
    rel_parts = note_path.relative_to(root_resolved).parts
    # Re-verify and create parent dirs without crossing symlinks
    cur = root_resolved
    for part in rel_parts[:-1]:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"Symlink access blocked in vault: '{note_path.relative_to(root_resolved)}'")
        cur.mkdir(exist_ok=True)
    if note_path.is_symlink():
        raise ValueError(f"Symlink access blocked in vault: '{note_path.relative_to(root_resolved)}'")

    data = content.encode("utf-8")
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0)
    )
    tmp = note_path.parent / f".{note_path.name}.{secrets.token_hex(8)}.tmp"
    fd = os.open(str(tmp), flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            with contextlib.suppress(OSError):
                os.fsync(fh.fileno())
        if note_path.is_symlink():
            raise ValueError(f"Symlink access blocked in vault: '{note_path.relative_to(root_resolved)}'")
        os.replace(tmp, note_path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
        raise
    return len(data)


def vault_write_sync(vault_root: Path, rel_path: str, content: str, *, overwrite: bool = True) -> dict[str, Any]:
    violations = find_secret_violations(content)
    if violations:
        raise ValueError(
            f"Secret-scrub guard blocked vault write ({', '.join(violations)} detected). "
            "Store secrets in Vaultwarden/SecretVault and reference them via `bw://` pointers."
        )
    note_path = _safe_note_path(vault_root, rel_path)
    if note_path.exists() and not overwrite:
        raise FileExistsError(f"Vault note '{rel_path}' already exists and overwrite=False")
    nbytes = _atomic_write_note_sync(vault_root, note_path, content)
    rel = note_path.relative_to(vault_root.resolve()).as_posix()
    return {"ok": True, "path": rel, "bytes": nbytes}


def vault_add_todo_sync(vault_root: Path, rel_path: str, item: str) -> dict[str, Any]:
    clean_item = (item or "").strip()
    if not clean_item:
        raise ValueError("Todo item cannot be empty")
    violations = find_secret_violations(clean_item)
    if violations:
        raise ValueError(
            f"Secret-scrub guard blocked vault todo ({', '.join(violations)} detected)."
        )
    note_path = _safe_note_path(vault_root, rel_path)
    existing = note_path.read_text(encoding="utf-8", errors="replace") if note_path.is_file() else ""
    prefix = "" if not existing or existing.endswith("\n") else "\n"
    line = f"- [ ] {clean_item}\n"
    updated = f"{existing}{prefix}{line}"
    _atomic_write_note_sync(vault_root, note_path, updated)
    rel = note_path.relative_to(vault_root.resolve()).as_posix()
    return {"ok": True, "path": rel, "added": clean_item}


async def execute_vault_tool(
    tool_name: str,
    args: dict[str, Any],
    *,
    vault_root: Path | None = None,
) -> tuple[bool, str]:
    """Execute `vault_search`, `vault_read`, `vault_write`, or `vault_add_todo`."""
    root = resolve_vault_root(vault_root)
    if root is None:
        return False, "Markdown Knowledge Vault is not configured (set SPLITCH_VAULT_PATH)."
    try:
        if tool_name == "vault_search":
            hits = await asyncio.to_thread(
                vault_search_sync,
                root,
                str(args.get("query") or ""),
                limit=int(args.get("limit") or 10),
            )
            if not hits:
                return True, "No matching vault notes found."
            lines = [f"- `{h['path']}` (score={h['score']}): {h['snippet']}" for h in hits]
            return True, "\n".join(lines)
        if tool_name == "vault_read":
            text = await asyncio.to_thread(vault_read_sync, root, str(args.get("path") or ""))
            return True, text
        if tool_name == "vault_write":
            res = await asyncio.to_thread(
                vault_write_sync,
                root,
                str(args.get("path") or ""),
                str(args.get("content") or ""),
                overwrite=bool(args.get("overwrite", True)),
            )
            return True, f"Wrote vault note `{res['path']}` ({res['bytes']} bytes)."
        if tool_name == "vault_add_todo":
            res = await asyncio.to_thread(
                vault_add_todo_sync,
                root,
                str(args.get("path") or ""),
                str(args.get("item") or ""),
            )
            return True, f"Added todo to `{res['path']}`: - [ ] {res['added']}"
        return False, f"Unknown vault tool: {tool_name}"
    except (ValueError, FileNotFoundError, FileExistsError, OSError) as exc:
        return False, str(exc)


def build_vault_kb_router(vault_root: Path | None = None) -> APIRouter:
    """Router control-plane endpoints for inspecting the optional Markdown Knowledge Vault."""
    router = APIRouter(prefix="/api/vault", tags=["vault"])

    @router.get("/status")
    async def vault_status() -> dict[str, Any]:
        root = resolve_vault_root(vault_root)
        if root is None or not root.is_dir():
            return {"enabled": False, "vault_name": "", "note_count": 0}

        def _count() -> int:
            return len(_iter_vault_notes(root.resolve()))

        count = await asyncio.to_thread(_count)
        return {"enabled": True, "vault_name": root.name or "vault", "note_count": count}

    @router.get("/search")
    async def vault_search_endpoint(
        q: str = Query(..., min_length=1, max_length=256),
        limit: int = Query(default=10, ge=1, le=50),
    ) -> list[dict[str, Any]]:
        root = resolve_vault_root(vault_root)
        if root is None or not root.is_dir():
            raise HTTPException(
                status_code=404,
                detail="Markdown Knowledge Vault is not configured (set SPLITCH_VAULT_PATH)",
            )
        return await asyncio.to_thread(vault_search_sync, root, q, limit=limit)

    return router
