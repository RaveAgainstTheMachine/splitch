"""SQLite WAL + FTS5 persistence (`MemoryStore`) for Splitch long-term memory."""

from __future__ import annotations

import contextlib
import json
import math
import re
import sqlite3
import sys
import time
import uuid
from array import array
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from backend.router.policy import resolve_route
from backend.shared.models import (
    MemoryCreateRequest,
    MemoryKind,
    MemoryRecord,
    MemorySource,
    MemoryUpdateRequest,
)

if TYPE_CHECKING:
    from backend.router.telemetry import ClusterState

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"sk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9_]{16,}"),
    re.compile(r"hf_[A-Za-z0-9]{16,}"),
    re.compile(r"ed25519:[A-Za-z0-9_-]{24,}"),
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-]{16,}"),
    re.compile(r"-----BEGIN [A-Z0-9 ]+PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]+PRIVATE KEY-----"),
)

_VALID_KINDS: set[str] = {"core", "fact", "decision", "gotcha", "preference"}
_VALID_SOURCES: set[str] = {"user", "agent", "auto_distill"}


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


def pack_vector(vec: list[float]) -> bytes:
    """Pack a float vector into compact little-endian float32 bytes."""
    arr = array("f", (float(x) for x in vec))
    return arr.tobytes()


def unpack_vector(blob: bytes) -> list[float]:
    """Unpack little-endian float32 bytes back into a Python float list."""
    if not blob:
        return []
    arr = array("f")
    arr.frombytes(blob)
    return list(arr)


def cosine_similarity(a: list[float], b: list[float]) -> float:
    """Compute cosine similarity between two equal-length vectors."""
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = 0.0
    na = 0.0
    nb = 0.0
    for x, y in zip(a, b, strict=True):
        dot += x * y
        na += x * x
        nb += y * y
    denom = math.sqrt(na) * math.sqrt(nb)
    if denom <= 0.0:
        return 0.0
    return dot / denom


async def compute_embedding(
    cluster: ClusterState | None, text: str
) -> tuple[str, list[float]] | None:
    """Compute an embedding via Splitch's `embed` alias; returns None if unavailable."""
    if cluster is None or not text.strip() or "embed" not in cluster.aliases:
        return None
    snippet = text.strip()[:4000]
    req_body: dict[str, Any] = {"model": "embed", "input": snippet}
    decision, _ = resolve_route(
        endpoint="/v1/embeddings",
        requested_model="embed",
        body=req_body,
        nodes=cluster.nodes,
        aliases=cluster.aliases,
        control=cluster.control,
        guards=cluster.config.guards,
        heavy_char_threshold=cluster.config.router.auto_heavy_char_threshold,
    )
    if decision is None:
        return None
    req_body["model"] = decision.target_model
    target_url, upstream_auth = cluster.resolve_upstream_target(decision, "/v1/embeddings")
    try:
        if getattr(cluster, "_proxy_client", None) is not None:
            resp = await cluster.proxy_client.post(
                target_url, json=req_body, auth=upstream_auth, timeout=2.5
            )
        else:
            async with httpx.AsyncClient(timeout=2.5) as client:
                resp = await client.post(target_url, json=req_body, auth=upstream_auth)
        if resp.status_code >= 400:
            return None
        body = resp.json()
        data = body.get("data") or []
        if data and isinstance(data[0], dict):
            raw_vec = data[0].get("embedding")
            if isinstance(raw_vec, list) and raw_vec:
                return decision.target_model, [float(v) for v in raw_vec]
    except (httpx.HTTPError, ValueError, TypeError):
        return None
    return None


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
                    source TEXT NOT NULL DEFAULT 'user',
                    content TEXT NOT NULL,
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    file_refs_json TEXT NOT NULL DEFAULT '[]',
                    source_conv_id TEXT NOT NULL DEFAULT '',
                    importance REAL NOT NULL DEFAULT 0.5,
                    confidence REAL NOT NULL DEFAULT 1.0,
                    hit_count INTEGER NOT NULL DEFAULT 0,
                    owner TEXT NOT NULL DEFAULT 'local',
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

                CREATE TABLE IF NOT EXISTS memory_embeddings (
                    memory_id TEXT PRIMARY KEY REFERENCES memories(id) ON DELETE CASCADE,
                    model TEXT NOT NULL,
                    dims INTEGER NOT NULL,
                    vector BLOB NOT NULL,
                    updated_at REAL NOT NULL
                );
                """
            )
            cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(memories)").fetchall()
            }
            if "source" not in cols:
                conn.execute(
                    "ALTER TABLE memories ADD COLUMN source TEXT NOT NULL DEFAULT 'user'"
                )
            if "owner" not in cols:
                conn.execute(
                    "ALTER TABLE memories ADD COLUMN owner TEXT NOT NULL DEFAULT 'local'"
                )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_owner ON memories(owner, updated_at DESC)"
            )
        if sys.platform != "win32":
            with contextlib.suppress(OSError):
                self.db_path.chmod(0o600)

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> MemoryRecord:
        raw_kind = str(row["kind"] or "fact")
        kind: MemoryKind = raw_kind if raw_kind in _VALID_KINDS else "fact"  # type: ignore[assignment]
        raw_source = str(dict(row).get("source") or "user")
        source: MemorySource = raw_source if raw_source in _VALID_SOURCES else "user"  # type: ignore[assignment]
        return MemoryRecord(
            id=row["id"],
            scope=row["scope"],
            kind=kind,
            source=source,
            content=row["content"],
            tags=json.loads(row["tags_json"] or "[]"),
            file_refs=json.loads(row["file_refs_json"] or "[]"),
            source_conv_id=row["source_conv_id"] or "",
            importance=float(row["importance"]),
            confidence=float(row["confidence"]),
            hit_count=int(row["hit_count"]),
            owner=str(dict(row).get("owner") or "local"),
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
        source = req.source if req.source in _VALID_SOURCES else "user"
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO memories
                (id, scope, kind, source, content, tags_json, file_refs_json, source_conv_id,
                 importance, confidence, hit_count, created_at, updated_at, last_accessed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
                """,
                (
                    mem_id,
                    scope,
                    req.kind,
                    source,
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
        stale_only: bool = False,
        stale_days: float = 60.0,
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
        if stale_only:
            cutoff = time.time() - max(0.0, float(stale_days)) * 86400.0
            clauses.append("source = 'auto_distill' AND hit_count = 0 AND last_accessed_at <= ?")
            params.append(cutoff)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        lim = max(1, min(500, int(limit)))
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM memories {where} ORDER BY importance DESC, updated_at DESC LIMIT ?",
                (*params, lim),
            ).fetchall()
            return [self._row_to_record(r) for r in rows]

    def delete_stale_memories(
        self,
        *,
        scope: str | None = None,
        stale_days: float = 60.0,
    ) -> int:
        cutoff = time.time() - max(0.0, float(stale_days)) * 86400.0
        clauses = ["source = 'auto_distill'", "hit_count = 0", "last_accessed_at <= ?"]
        params: list[Any] = [cutoff]
        if scope:
            clauses.append("scope = ?")
            params.append(scope)
        with self._connect() as conn:
            cur = conn.execute(f"DELETE FROM memories WHERE {' AND '.join(clauses)}", params)
            return int(cur.rowcount or 0)

    def search_by_file_ref(
        self,
        scopes: list[str],
        rel_path: str,
        *,
        limit: int = 3,
    ) -> list[MemoryRecord]:
        norm_target = rel_path.replace("\\", "/").strip().lstrip("./")
        if not norm_target or not scopes:
            return []
        target_name = Path(norm_target).name
        placeholders = ",".join("?" for _ in scopes)
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM memories
                WHERE scope IN ({placeholders})
                  AND kind IN ('gotcha', 'decision')
                  AND file_refs_json != '[]'
                ORDER BY importance DESC, updated_at DESC
                LIMIT 100
                """,
                scopes,
            ).fetchall()
        matched: list[MemoryRecord] = []
        for row in rows:
            rec = self._row_to_record(row)
            for ref in rec.file_refs:
                norm_ref = ref.replace("\\", "/").strip().lstrip("./")
                if not norm_ref:
                    continue
                if (
                    norm_ref == norm_target
                    or norm_target.endswith(f"/{norm_ref}")
                    or norm_ref.endswith(f"/{norm_target}")
                    or ("/" not in norm_ref and norm_ref == target_name)
                ):
                    matched.append(rec)
                    break
            if len(matched) >= max(1, min(10, int(limit))):
                break
        return matched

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

    def upsert_embedding(self, memory_id: str, model: str, vec: list[float]) -> None:
        if not vec:
            return
        blob = pack_vector(vec)
        now = time.time()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO memory_embeddings(memory_id, model, dims, vector, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(memory_id) DO UPDATE SET
                  model = excluded.model,
                  dims = excluded.dims,
                  vector = excluded.vector,
                  updated_at = excluded.updated_at
                """,
                (memory_id, model, len(vec), blob, now),
            )

    def find_near_duplicate(
        self,
        scope: str,
        kind: str,
        query_vec: list[float],
        *,
        threshold: float = 0.88,
    ) -> MemoryRecord | None:
        if not query_vec:
            return None
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT m.*, e.vector
                FROM memory_embeddings e
                JOIN memories m ON m.id = e.memory_id
                WHERE m.scope = ? AND m.kind = ? AND e.dims = ?
                """,
                (scope, kind, len(query_vec)),
            ).fetchall()
        best_rec: MemoryRecord | None = None
        best_sim = threshold
        for row in rows:
            sim = cosine_similarity(query_vec, unpack_vector(row["vector"]))
            if sim >= best_sim:
                best_sim = sim
                best_rec = self._row_to_record(row)
        return best_rec

    def add_or_merge_memory(
        self,
        req: MemoryCreateRequest,
        *,
        source_conv_id: str = "",
        embedding: tuple[str, list[float]] | None = None,
        dedupe_threshold: float = 0.88,
    ) -> tuple[MemoryRecord, bool]:
        """Insert a memory or merge into a near-duplicate (cosine >= 0.88 in same scope/kind)."""
        scope = req.scope.strip() or "global"
        if embedding is not None:
            model_name, vec = embedding
            dup = self.find_near_duplicate(
                scope, req.kind, vec, threshold=dedupe_threshold
            )
            if dup is not None:
                merged_tags = list(dict.fromkeys([*dup.tags, *req.tags]))[:16]
                merged_files = list(dict.fromkeys([*dup.file_refs, *req.file_refs]))[:16]
                updated = self.update_memory(
                    dup.id,
                    MemoryUpdateRequest(
                        content=req.content,
                        tags=merged_tags,
                        file_refs=merged_files,
                        importance=max(dup.importance, float(req.importance)),
                    ),
                )
                assert updated is not None
                self.upsert_embedding(updated.id, model_name, vec)
                return updated, True
        rec = self.add_memory(req, source_conv_id=source_conv_id)
        if embedding is not None:
            self.upsert_embedding(rec.id, embedding[0], embedding[1])
        return rec, False

    def hybrid_search(
        self,
        query: str,
        *,
        query_vec: list[float] | None = None,
        scopes: list[str] | None = None,
        limit: int = 8,
        exclude_core: bool = False,
    ) -> list[tuple[MemoryRecord, float]]:
        """Combine FTS5 BM25 + cosine similarity via Reciprocal Rank Fusion (RRF)."""
        lim = max(1, min(50, int(limit)))
        pool = max(20, lim * 4)

        fts_hits = self.search_fts(query, scopes=scopes, limit=pool)
        if exclude_core:
            fts_hits = [m for m in fts_hits if m.kind != "core"]
        fts_ranks: dict[str, int] = {m.id: idx + 1 for idx, m in enumerate(fts_hits)}
        records_by_id: dict[str, MemoryRecord] = {m.id: m for m in fts_hits}

        vec_ranks: dict[str, int] = {}
        if query_vec:
            clauses = ["e.dims = ?"]
            params: list[Any] = [len(query_vec)]
            if scopes:
                placeholders = ",".join("?" for _ in scopes)
                clauses.append(f"m.scope IN ({placeholders})")
                params.extend(scopes)
            if exclude_core:
                clauses.append("m.kind != 'core'")
            where = " AND ".join(clauses)
            with self._connect() as conn:
                rows = conn.execute(
                    f"""
                    SELECT m.*, e.vector
                    FROM memory_embeddings e
                    JOIN memories m ON m.id = e.memory_id
                    WHERE {where}
                    """,
                    params,
                ).fetchall()
            scored_vec: list[tuple[float, MemoryRecord]] = []
            for row in rows:
                sim = cosine_similarity(query_vec, unpack_vector(row["vector"]))
                if sim >= 0.15:
                    rec = self._row_to_record(row)
                    records_by_id.setdefault(rec.id, rec)
                    scored_vec.append((sim, rec))
            scored_vec.sort(key=lambda pair: pair[0], reverse=True)
            for idx, (_sim, rec) in enumerate(scored_vec[:pool]):
                vec_ranks[rec.id] = idx + 1

        now = time.time()
        k_rrf = 60.0
        max_rrf = 1.0 / (k_rrf + 1.0)
        scored: list[tuple[MemoryRecord, float]] = []
        for mid, rec in records_by_id.items():
            r_fts = (1.0 / (k_rrf + fts_ranks[mid])) / max_rrf if mid in fts_ranks else 0.0
            r_vec = (1.0 / (k_rrf + vec_ranks[mid])) / max_rrf if mid in vec_ranks else 0.0
            age_days = max(0.0, (now - rec.last_accessed_at) / 86400.0)
            decay = rec.importance * math.exp(-age_days / 30.0) * (1.0 + 0.1 * min(rec.hit_count, 10))
            if rec.source == "auto_distill" and rec.hit_count == 0 and age_days >= 60.0:
                decay *= 0.25
            score = 0.45 * r_fts + 0.45 * r_vec + 0.10 * min(1.5, decay)
            scored.append((rec, round(score, 4)))

        scored.sort(key=lambda pair: pair[1], reverse=True)
        return scored[:lim]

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
