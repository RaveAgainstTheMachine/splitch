"""SQLite WAL + FTS5 persistence (`MemoryStore`) for Splitch long-term memory."""

from __future__ import annotations

import contextlib
import json
import re
import sqlite3
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from backend.shared.models import (
    MemoryCreateRequest,
    MemoryKind,
    MemoryRecord,
    MemoryUpdateRequest,
)

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"sk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9_]{16,}"),
    re.compile(r"hf_[A-Za-z0-9]{16,}"),
    re.compile(r"ed25519:[A-Za-z0-9_-]{24,}"),
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-]{16,}"),
    re.compile(r"-----BEGIN [A-Z0-9 ]+PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]+PRIVATE KEY-----"),
)

_VALID_KINDS: set[str] = {"core", "fact", "decision", "gotcha", "preference"}


def redact_secrets(text: str) -> str:
    """Strip common API keys, tokens, and private key blocks before persisting memory."""
    cleaned = text
    for pat in _SECRET_PATTERNS:
        cleaned = pat.sub("[REDACTED_SECRET]", cleaned)
    return cleaned


def sanitize_fts_query(raw: str) -> str:
    """Convert arbitrary user/LLM text into a safe FTS5 MATCH expression."""
    tokens = re.findall(r"[A-Za-z0-9_]+", raw or "")
    if not tokens:
        return ""
    seen: list[str] = []
    for tok in tokens[:16]:
        if tok not in seen:
            seen.append(tok)
    return " OR ".join(f'"{t}"' for t in seen)


class MemoryStore:
    """SQLite WAL + FTS5 store for cross-session long-term memories."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS memories (
                    id TEXT PRIMARY KEY,
                    scope TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    content TEXT NOT NULL,
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    file_refs_json TEXT NOT NULL DEFAULT '[]',
                    source_conv_id TEXT NOT NULL DEFAULT '',
                    importance REAL NOT NULL DEFAULT 0.5,
                    confidence REAL NOT NULL DEFAULT 1.0,
                    hit_count INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    last_accessed_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_memories_scope_kind
                    ON memories(scope, kind, importance DESC, updated_at DESC);

                CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
                    id UNINDEXED,
                    scope UNINDEXED,
                    content,
                    tags,
                    file_refs,
                    tokenize = 'porter unicode61'
                );

                CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
                    INSERT INTO memories_fts(id, scope, content, tags, file_refs)
                    VALUES (new.id, new.scope, new.content, new.tags_json, new.file_refs_json);
                END;

                CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE OF scope, content, tags_json, file_refs_json ON memories BEGIN
                    DELETE FROM memories_fts WHERE id = old.id;
                    INSERT INTO memories_fts(id, scope, content, tags, file_refs)
                    VALUES (new.id, new.scope, new.content, new.tags_json, new.file_refs_json);
                END;

                CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
                    DELETE FROM memories_fts WHERE id = old.id;
                END;
                """
            )
        if sys.platform != "win32":
            with contextlib.suppress(OSError):
                self.db_path.chmod(0o600)

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> MemoryRecord:
        raw_kind = str(row["kind"] or "fact")
        kind: MemoryKind = raw_kind if raw_kind in _VALID_KINDS else "fact"  # type: ignore[assignment]
        return MemoryRecord(
            id=row["id"],
            scope=row["scope"],
            kind=kind,
            content=row["content"],
            tags=json.loads(row["tags_json"] or "[]"),
            file_refs=json.loads(row["file_refs_json"] or "[]"),
            source_conv_id=row["source_conv_id"] or "",
            importance=float(row["importance"]),
            confidence=float(row["confidence"]),
            hit_count=int(row["hit_count"]),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
            last_accessed_at=float(row["last_accessed_at"]),
        )

    def add_memory(
        self, req: MemoryCreateRequest, *, source_conv_id: str = ""
    ) -> MemoryRecord:
        now = time.time()
        mem_id = uuid.uuid4().hex[:12]
        content = redact_secrets(req.content.strip())
        if not content:
            raise ValueError("Memory content cannot be empty")
        scope = req.scope.strip() or "global"
        tags = [str(t).strip() for t in req.tags if str(t).strip()][:16]
        file_refs = [str(f).strip() for f in req.file_refs if str(f).strip()][:16]
        importance = max(0.0, min(1.0, float(req.importance)))
        confidence = max(0.0, min(1.0, float(req.confidence)))
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO memories
                (id, scope, kind, content, tags_json, file_refs_json, source_conv_id,
                 importance, confidence, hit_count, created_at, updated_at, last_accessed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
                """,
                (
                    mem_id,
                    scope,
                    req.kind,
                    content,
                    json.dumps(tags),
                    json.dumps(file_refs),
                    source_conv_id,
                    importance,
                    confidence,
                    now,
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM memories WHERE id = ?", (mem_id,)).fetchone()
            assert row is not None
            return self._row_to_record(row)

    def get_memory(self, memory_id: str) -> MemoryRecord | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM memories WHERE id = ?", (memory_id,)).fetchone()
            return self._row_to_record(row) if row else None

    def update_memory(
        self, memory_id: str, patch: MemoryUpdateRequest
    ) -> MemoryRecord | None:
        existing = self.get_memory(memory_id)
        if not existing:
            return None
        patch_data: dict[str, Any] = patch.model_dump(exclude_none=True)
        if "content" in patch_data:
            cleaned = redact_secrets(str(patch_data["content"]).strip())
            if not cleaned:
                raise ValueError("Memory content cannot be empty")
            patch_data["content"] = cleaned
        if "importance" in patch_data:
            patch_data["importance"] = max(0.0, min(1.0, float(patch_data["importance"])))
        updated = existing.model_copy(update={**patch_data, "updated_at": time.time()})
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE memories SET
                  scope = ?, kind = ?, content = ?, tags_json = ?, file_refs_json = ?,
                  importance = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    updated.scope,
                    updated.kind,
                    updated.content,
                    json.dumps(updated.tags),
                    json.dumps(updated.file_refs),
                    updated.importance,
                    updated.updated_at,
                    memory_id,
                ),
            )
            row = conn.execute("SELECT * FROM memories WHERE id = ?", (memory_id,)).fetchone()
            return self._row_to_record(row) if row else None

    def delete_memory(self, memory_id: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM memories WHERE id = ?", (memory_id,))
            return cur.rowcount > 0

    def list_memories(
        self,
        *,
        scope: str | None = None,
        scopes: list[str] | None = None,
        kind: str | None = None,
        limit: int = 100,
    ) -> list[MemoryRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if scope:
            clauses.append("scope = ?")
            params.append(scope)
        elif scopes:
            placeholders = ",".join("?" for _ in scopes)
            clauses.append(f"scope IN ({placeholders})")
            params.extend(scopes)
        if kind:
            clauses.append("kind = ?")
            params.append(kind)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        lim = max(1, min(500, int(limit)))
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM memories {where} ORDER BY importance DESC, updated_at DESC LIMIT ?",
                (*params, lim),
            ).fetchall()
            return [self._row_to_record(r) for r in rows]

    def list_core_memories(
        self, scopes: list[str], *, char_budget: int = 4000
    ) -> list[MemoryRecord]:
        if not scopes:
            return []
        rows = self.list_memories(scopes=scopes, kind="core", limit=64)
        selected: list[MemoryRecord] = []
        used = 0
        for rec in rows:
            cost = len(rec.content) + 40
            if selected and used + cost > char_budget:
                break
            selected.append(rec)
            used += cost
        return selected

    def search_fts(
        self,
        query: str,
        *,
        scopes: list[str] | None = None,
        limit: int = 8,
    ) -> list[MemoryRecord]:
        fts_expr = sanitize_fts_query(query)
        if not fts_expr:
            return []
        lim = max(1, min(50, int(limit)))
        params: list[Any] = [fts_expr]
        scope_sql = ""
        if scopes:
            placeholders = ",".join("?" for _ in scopes)
            scope_sql = f"AND m.scope IN ({placeholders})"
            params.extend(scopes)
        params.append(lim)
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT m.*
                FROM memories_fts f
                JOIN memories m ON m.id = f.id
                WHERE memories_fts MATCH ? {scope_sql}
                ORDER BY bm25(memories_fts) ASC, m.importance DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
            return [self._row_to_record(r) for r in rows]

    def touch_hits(self, memory_ids: list[str]) -> None:
        if not memory_ids:
            return
        now = time.time()
        placeholders = ",".join("?" for _ in memory_ids)
        with self._connect() as conn:
            conn.execute(
                f"UPDATE memories SET hit_count = hit_count + 1, last_accessed_at = ? WHERE id IN ({placeholders})",
                (now, *memory_ids),
            )

    def export_markdown(self, *, scope: str | None = None) -> str:
        items = self.list_memories(scope=scope, limit=500)
        if not items:
            return "# Splitch Memories\n\n_No memories recorded._\n"
        grouped: dict[str, list[MemoryRecord]] = {}
        for m in items:
            grouped.setdefault(m.scope, []).append(m)
        lines = ["# Splitch Long-Term Memories", ""]
        for sc, recs in sorted(grouped.items()):
            lines.append(f"## Scope: `{sc}`")
            lines.append("")
            for r in recs:
                meta_parts = [f"kind={r.kind}", f"id={r.id}"]
                if r.tags:
                    meta_parts.append(f"tags={','.join(r.tags)}")
                if r.file_refs:
                    meta_parts.append(f"files={','.join(r.file_refs)}")
                lines.append(f"- **[{r.kind}]** {r.content}  ")
                lines.append(f"  <sub>{' · '.join(meta_parts)}</sub>")
            lines.append("")
        return "\n".join(lines)
