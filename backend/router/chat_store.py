"""SQLite WAL persistence (`ChatStore`) and native OpenAI tool schemas for Agent Chat."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from backend.router.chat_tool_schemas import (  # noqa: F401
    APPROVAL_REQUIRED_TOOLS,
    MCP_DISCOVERY_TOOLS_SCHEMA,
    MEDIA_TOOLS_SCHEMA,
    SKILL_DISCOVERY_TOOLS_SCHEMA,
    SWARM_TOOLS_SCHEMA,
    WORKSPACE_TOOLS_SCHEMA,
)
from backend.shared.models import (
    AgentMode,
    AgentStepItem,
    ArtifactKind,
    ArtifactRecord,
    ArtifactStatus,
    ArtifactUpdateRequest,
    ArtifactVersionRecord,
    ChatMessageRecord,
    ConversationCreate,
    ConversationSummary,
    ConversationUpdate,
    SwarmAgentRecord,
    SwarmBoardPost,
    SwarmBoardPostKind,
    SwarmRunRecord,
    SwarmWorkerMessage,
)


class ChatStore:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA temp_store=MEMORY;")
        conn.execute("PRAGMA cache_size=-16000;")
        return conn

    def _init_db(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS conversations (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    model TEXT NOT NULL DEFAULT 'auto',
                    exec_node TEXT NOT NULL DEFAULT '',
                    workspace_subpath TEXT NOT NULL DEFAULT '',
                    tools_enabled INTEGER NOT NULL DEFAULT 1,
                    web_search_enabled INTEGER NOT NULL DEFAULT 0,
                    swarm_enabled INTEGER NOT NULL DEFAULT 0,
                    vault_enabled INTEGER NOT NULL DEFAULT 0,
                    auto_approve INTEGER NOT NULL DEFAULT 0,
                    auto_compact INTEGER NOT NULL DEFAULT 1,
                    pinned INTEGER NOT NULL DEFAULT 0,
                    compacted_summary TEXT NOT NULL DEFAULT '',
                    compacted_through_ts REAL NOT NULL DEFAULT 0.0,
                    enabled_skills_json TEXT NOT NULL DEFAULT '[]',
                    enabled_mcps_json TEXT NOT NULL DEFAULT '[]',
                    system_prompt TEXT NOT NULL DEFAULT '',
                    owner TEXT NOT NULL DEFAULT 'local',
                    owner_id TEXT NOT NULL DEFAULT 'admin',
                    deleted_at REAL DEFAULT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS workspaces (
                    id TEXT PRIMARY KEY,
                    node_id TEXT NOT NULL DEFAULT '',
                    subpath TEXT NOT NULL,
                    label TEXT NOT NULL DEFAULT '',
                    owner TEXT NOT NULL DEFAULT 'local',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    UNIQUE(node_id, subpath)
                );
                CREATE TABLE IF NOT EXISTS messages (
                    id TEXT PRIMARY KEY,
                    conversation_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL DEFAULT '',
                    reasoning TEXT NOT NULL DEFAULT '',
                    images_json TEXT NOT NULL DEFAULT '[]',
                    tool_calls_json TEXT NOT NULL DEFAULT '[]',
                    tool_call_id TEXT,
                    tool_name TEXT,
                    meta_json TEXT NOT NULL DEFAULT '{}',
                    created_at REAL NOT NULL,
                    FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_messages_conv ON messages(conversation_id, created_at);
                CREATE TABLE IF NOT EXISTS swarm_runs (
                    id TEXT PRIMARY KEY,
                    conversation_id TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'running',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_swarm_runs_conv ON swarm_runs(conversation_id, created_at);
                CREATE TABLE IF NOT EXISTS swarm_agents (
                    id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    conversation_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    task TEXT NOT NULL,
                    model TEXT NOT NULL DEFAULT 'auto',
                    node_id TEXT NOT NULL DEFAULT '',
                    readonly INTEGER NOT NULL DEFAULT 1,
                    workspace_mode TEXT NOT NULL DEFAULT 'shared',
                    worktree_subpath TEXT NOT NULL DEFAULT '',
                    depends_on_json TEXT NOT NULL DEFAULT '[]',
                    held_locks_json TEXT NOT NULL DEFAULT '[]',
                    status TEXT NOT NULL DEFAULT 'queued',
                    round INTEGER NOT NULL DEFAULT 0,
                    max_rounds INTEGER NOT NULL DEFAULT 8,
                    phase TEXT NOT NULL DEFAULT 'queued',
                    active_tool TEXT,
                    result TEXT NOT NULL DEFAULT '',
                    error TEXT,
                    tokens_per_sec REAL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    FOREIGN KEY (run_id) REFERENCES swarm_runs(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_swarm_agents_run ON swarm_agents(run_id, created_at);
                CREATE TABLE IF NOT EXISTS swarm_posts (
                    id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    author_id TEXT NOT NULL,
                    author_role TEXT NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'update',
                    mentions_json TEXT NOT NULL DEFAULT '[]',
                    content TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    FOREIGN KEY (run_id) REFERENCES swarm_runs(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_swarm_posts_run ON swarm_posts(run_id, created_at);
                CREATE TABLE IF NOT EXISTS swarm_agent_messages (
                    id TEXT PRIMARY KEY,
                    agent_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL DEFAULT '',
                    reasoning TEXT NOT NULL DEFAULT '',
                    tool_calls_json TEXT NOT NULL DEFAULT '[]',
                    tool_call_id TEXT,
                    tool_name TEXT,
                    meta_json TEXT NOT NULL DEFAULT '{}',
                    created_at REAL NOT NULL,
                    FOREIGN KEY (agent_id) REFERENCES swarm_agents(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_swarm_msgs_agent ON swarm_agent_messages(agent_id, created_at);
                CREATE TABLE IF NOT EXISTS artifacts (
                    id TEXT PRIMARY KEY,
                    conversation_id TEXT NOT NULL,
                    slug TEXT NOT NULL,
                    title TEXT NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'report',
                    status TEXT NOT NULL DEFAULT 'draft',
                    current_version INTEGER NOT NULL DEFAULT 1,
                    content TEXT NOT NULL,
                    summary TEXT NOT NULL DEFAULT '',
                    owner TEXT NOT NULL DEFAULT 'local',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    UNIQUE(conversation_id, slug),
                    FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_artifacts_conv ON artifacts(conversation_id, updated_at DESC);
                CREATE TABLE IF NOT EXISTS artifact_versions (
                    id TEXT PRIMARY KEY,
                    artifact_id TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    content TEXT NOT NULL,
                    change_note TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    FOREIGN KEY (artifact_id) REFERENCES artifacts(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_artifact_versions_art ON artifact_versions(artifact_id, version ASC);
                """
            )
            cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(conversations)").fetchall()
            }
            if "deleted_at" not in cols:
                conn.execute("ALTER TABLE conversations ADD COLUMN deleted_at REAL DEFAULT NULL")
            if "web_search_enabled" not in cols:
                conn.execute(
                    "ALTER TABLE conversations ADD COLUMN web_search_enabled INTEGER NOT NULL DEFAULT 0"
                )
            if "vault_enabled" not in cols:
                conn.execute(
                    "ALTER TABLE conversations ADD COLUMN vault_enabled INTEGER NOT NULL DEFAULT 0"
                )
            if "owner_id" not in cols:
                conn.execute(
                    "ALTER TABLE conversations ADD COLUMN owner_id TEXT NOT NULL DEFAULT 'admin'"
                )
            sa_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(swarm_agents)").fetchall()
            }
            if "depends_on_json" not in sa_cols:
                conn.execute(
                    "ALTER TABLE swarm_agents ADD COLUMN depends_on_json TEXT NOT NULL DEFAULT '[]'"
                )
            if "held_locks_json" not in sa_cols:
                conn.execute(
                    "ALTER TABLE swarm_agents ADD COLUMN held_locks_json TEXT NOT NULL DEFAULT '[]'"
                )
            if "workspace_mode" not in sa_cols:
                conn.execute(
                    "ALTER TABLE swarm_agents ADD COLUMN workspace_mode TEXT NOT NULL DEFAULT 'shared'"
                )
            if "worktree_subpath" not in sa_cols:
                conn.execute(
                    "ALTER TABLE swarm_agents ADD COLUMN worktree_subpath TEXT NOT NULL DEFAULT ''"
                )
            if "swarm_enabled" not in cols:
                conn.execute(
                    "ALTER TABLE conversations ADD COLUMN swarm_enabled INTEGER NOT NULL DEFAULT 0"
                )
            if "auto_compact" not in cols:
                conn.execute(
                    "ALTER TABLE conversations ADD COLUMN auto_compact INTEGER NOT NULL DEFAULT 1"
                )
            if "compacted_summary" not in cols:
                conn.execute(
                    "ALTER TABLE conversations ADD COLUMN compacted_summary TEXT NOT NULL DEFAULT ''"
                )
            if "compacted_through_ts" not in cols:
                conn.execute(
                    "ALTER TABLE conversations ADD COLUMN compacted_through_ts REAL NOT NULL DEFAULT 0.0"
                )
            if "pinned" not in cols:
                conn.execute(
                    "ALTER TABLE conversations ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0"
                )
            if "memory_mode" not in cols:
                conn.execute(
                    "ALTER TABLE conversations ADD COLUMN memory_mode TEXT NOT NULL DEFAULT 'read_write'"
                )
            if "agent_mode" not in cols:
                conn.execute(
                    "ALTER TABLE conversations ADD COLUMN agent_mode TEXT NOT NULL DEFAULT 'build'"
                )
            if "steps_json" not in cols:
                conn.execute(
                    "ALTER TABLE conversations ADD COLUMN steps_json TEXT NOT NULL DEFAULT '[]'"
                )
            if "owner" not in cols:
                conn.execute(
                    "ALTER TABLE conversations ADD COLUMN owner TEXT NOT NULL DEFAULT 'local'"
                )
            if "parent_conversation_id" not in cols:
                conn.execute(
                    "ALTER TABLE conversations ADD COLUMN parent_conversation_id TEXT NOT NULL DEFAULT ''"
                )
            if "forked_from_message_id" not in cols:
                conn.execute(
                    "ALTER TABLE conversations ADD COLUMN forked_from_message_id TEXT NOT NULL DEFAULT ''"
                )
            art_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(artifacts)").fetchall()
            }
            if "owner" not in art_cols:
                conn.execute(
                    "ALTER TABLE artifacts ADD COLUMN owner TEXT NOT NULL DEFAULT 'local'"
                )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_conversations_list "
                "ON conversations(deleted_at, pinned DESC, updated_at DESC)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_conversations_owner ON conversations(owner, updated_at DESC)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_workspaces_owner ON workspaces(owner, updated_at DESC)"
            )
            # Idempotently backfill workspaces from existing conversations.
            ws_rows = conn.execute(
                """
                SELECT exec_node, workspace_subpath,
                       MIN(created_at) AS min_ts, MAX(updated_at) AS max_ts,
                       COALESCE(owner, 'local') AS owner
                FROM conversations
                WHERE TRIM(workspace_subpath) != ''
                GROUP BY exec_node, workspace_subpath
                """
            ).fetchall()
            for w in ws_rows:
                sub = str(w["workspace_subpath"]).strip()
                if not sub:
                    continue
                nid = str(w["exec_node"] or "").strip()
                lbl = Path(sub).name or sub
                conn.execute(
                    """
                    INSERT OR IGNORE INTO workspaces (id, node_id, subpath, label, owner, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        uuid.uuid4().hex[:12],
                        nid,
                        sub,
                        lbl,
                        str(w["owner"] or "local"),
                        float(w["min_ts"] or time.time()),
                        float(w["max_ts"] or time.time()),
                    ),
                )
        if sys.platform != "win32":
            with contextlib.suppress(OSError):
                self.db_path.chmod(0o600)

    @staticmethod
    def _row_to_conv(row: sqlite3.Row) -> ConversationSummary:
        rdict = dict(row)
        raw_mode = str(rdict.get("agent_mode") or "build")
        agent_mode: AgentMode = "plan" if raw_mode == "plan" else "build"
        raw_steps = json.loads(rdict.get("steps_json") or "[]")
        steps = [AgentStepItem.model_validate(s) for s in raw_steps if isinstance(s, dict)]
        return ConversationSummary(
            id=row["id"],
            title=row["title"],
            model=row["model"],
            exec_node=row["exec_node"],
            workspace_subpath=row["workspace_subpath"],
            tools_enabled=bool(row["tools_enabled"]),
            web_search_enabled=bool(row["web_search_enabled"]),
            swarm_enabled=bool(row["swarm_enabled"]),
            vault_enabled=bool(rdict.get("vault_enabled", 0)),
            auto_approve=bool(row["auto_approve"]),
            auto_compact=bool(row["auto_compact"]),
            memory_mode=(
                row["memory_mode"]
                if row["memory_mode"] in ("off", "read_only", "read_write")
                else "read_write"
            ),
            agent_mode=agent_mode,
            steps=steps,
            pinned=bool(row["pinned"]),
            compacted_summary=row["compacted_summary"] or "",
            compacted_through_ts=float(row["compacted_through_ts"] or 0.0),
            enabled_skills=json.loads(row["enabled_skills_json"] or "[]"),
            enabled_mcps=json.loads(row["enabled_mcps_json"] or "[]"),
            system_prompt=row["system_prompt"] or "",
            parent_conversation_id=str(rdict.get("parent_conversation_id") or ""),
            forked_from_message_id=str(rdict.get("forked_from_message_id") or ""),
            owner=str(rdict.get("owner") or "local"),
            owner_id=str(rdict.get("owner_id") or "admin"),
            deleted_at=row["deleted_at"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _row_to_msg(row: sqlite3.Row) -> ChatMessageRecord:
        return ChatMessageRecord(
            id=row["id"],
            conversation_id=row["conversation_id"],
            role=row["role"],
            content=row["content"] or "",
            reasoning=row["reasoning"] or "",
            images=json.loads(row["images_json"] or "[]"),
            tool_calls=json.loads(row["tool_calls_json"] or "[]"),
            tool_call_id=row["tool_call_id"],
            tool_name=row["tool_name"],
            meta=json.loads(row["meta_json"] or "{}"),
            created_at=row["created_at"],
        )

    def list_conversations(self) -> list[ConversationSummary]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM conversations WHERE deleted_at IS NULL "
                "ORDER BY pinned DESC, updated_at DESC LIMIT 100"
            ).fetchall()
            return [self._row_to_conv(r) for r in rows]

    def list_trash(self) -> list[ConversationSummary]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM conversations WHERE deleted_at IS NOT NULL ORDER BY deleted_at DESC LIMIT 100"
            ).fetchall()
            return [self._row_to_conv(r) for r in rows]

    def get_conversation(self, conv_id: str) -> ConversationSummary | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM conversations WHERE id = ?", (conv_id,)).fetchone()
            return self._row_to_conv(row) if row else None

    def create_conversation(self, req: ConversationCreate) -> ConversationSummary:
        now = time.time()
        conv_id = uuid.uuid4().hex[:12]
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO conversations
                (id, title, model, exec_node, workspace_subpath, tools_enabled, web_search_enabled,
                 swarm_enabled, vault_enabled, auto_approve, auto_compact, memory_mode, agent_mode, steps_json,
                 pinned, compacted_summary, compacted_through_ts,
                 enabled_skills_json, enabled_mcps_json, system_prompt, deleted_at,
                 created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '[]', ?, '', 0.0, ?, ?, ?, NULL, ?, ?)
                """,
                (
                    conv_id,
                    req.title,
                    req.model,
                    req.exec_node,
                    req.workspace_subpath,
                    int(req.tools_enabled),
                    int(req.web_search_enabled),
                    int(bool(req.swarm_enabled)),
                    int(bool(req.vault_enabled)),
                    int(req.auto_approve),
                    int(req.auto_compact),
                    req.memory_mode,
                    req.agent_mode,
                    int(req.pinned),
                    json.dumps(req.enabled_skills),
                    json.dumps(req.enabled_mcps),
                    req.system_prompt,
                    now,
                    now,
                ),
            )
            ws_sub = req.workspace_subpath.strip()
            if ws_sub:
                conn.execute(
                    """
                    INSERT INTO workspaces (id, node_id, subpath, label, owner, created_at, updated_at)
                    VALUES (?, ?, ?, ?, 'local', ?, ?)
                    ON CONFLICT(node_id, subpath) DO UPDATE SET updated_at = excluded.updated_at
                    """,
                    (
                        uuid.uuid4().hex[:12],
                        req.exec_node.strip(),
                        ws_sub,
                        Path(ws_sub).name or ws_sub,
                        now,
                        now,
                    ),
                )
            row = conn.execute("SELECT * FROM conversations WHERE id = ?", (conv_id,)).fetchone()
            return self._row_to_conv(row)

    def update_conversation(
        self, conv_id: str, patch: ConversationUpdate
    ) -> ConversationSummary | None:
        existing = self.get_conversation(conv_id)
        if not existing:
            return None
        patch_data = patch.model_dump(exclude_none=True)
        updated = existing.model_copy(update=patch_data)
        new_updated_at = (
            existing.updated_at if set(patch_data.keys()) == {"pinned"} else time.time()
        )
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE conversations SET
                  title = ?, model = ?, exec_node = ?, workspace_subpath = ?,
                  tools_enabled = ?, web_search_enabled = ?, swarm_enabled = ?,
                  vault_enabled = ?, auto_approve = ?, auto_compact = ?, memory_mode = ?,
                  agent_mode = ?, steps_json = ?,
                  pinned = ?, enabled_skills_json = ?, enabled_mcps_json = ?,
                  system_prompt = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    updated.title,
                    updated.model,
                    updated.exec_node,
                    updated.workspace_subpath,
                    int(updated.tools_enabled),
                    int(updated.web_search_enabled),
                    int(updated.swarm_enabled),
                    int(updated.vault_enabled),
                    int(updated.auto_approve),
                    int(updated.auto_compact),
                    updated.memory_mode,
                    updated.agent_mode,
                    json.dumps([s.model_dump() for s in updated.steps]),
                    int(updated.pinned),
                    json.dumps(updated.enabled_skills),
                    json.dumps(updated.enabled_mcps),
                    updated.system_prompt,
                    new_updated_at,
                    conv_id,
                ),
            )
            ws_sub = updated.workspace_subpath.strip()
            if ws_sub:
                conn.execute(
                    """
                    INSERT INTO workspaces (id, node_id, subpath, label, owner, created_at, updated_at)
                    VALUES (?, ?, ?, ?, 'local', ?, ?)
                    ON CONFLICT(node_id, subpath) DO UPDATE SET updated_at = excluded.updated_at
                    """,
                    (
                        uuid.uuid4().hex[:12],
                        updated.exec_node.strip(),
                        ws_sub,
                        Path(ws_sub).name or ws_sub,
                        new_updated_at,
                        new_updated_at,
                    ),
                )
        updated.updated_at = new_updated_at
        return updated

    def save_compaction(
        self, conv_id: str, summary: str, through_ts: float
    ) -> ConversationSummary | None:
        now = time.time()
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE conversations
                SET compacted_summary = ?, compacted_through_ts = ?, updated_at = ?
                WHERE id = ?
                """,
                (summary, through_ts, now, conv_id),
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute("SELECT * FROM conversations WHERE id = ?", (conv_id,)).fetchone()
            return self._row_to_conv(row) if row else None

    def clear_compaction(self, conv_id: str) -> ConversationSummary | None:
        return self.save_compaction(conv_id, "", 0.0)

    def soft_delete_conversation(self, conv_id: str) -> bool:
        now = time.time()
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE conversations SET deleted_at = ? WHERE id = ? AND deleted_at IS NULL",
                (now, conv_id),
            )
            return cur.rowcount > 0

    def restore_conversation(self, conv_id: str) -> ConversationSummary | None:
        now = time.time()
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE conversations SET deleted_at = NULL, updated_at = ? WHERE id = ? AND deleted_at IS NOT NULL",
                (now, conv_id),
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute("SELECT * FROM conversations WHERE id = ?", (conv_id,)).fetchone()
            return self._row_to_conv(row) if row else None

    def hard_delete_conversation(self, conv_id: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM conversations WHERE id = ?", (conv_id,))
            return cur.rowcount > 0

    def empty_trash(self) -> int:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM conversations WHERE deleted_at IS NOT NULL")
            return int(cur.rowcount)

    @staticmethod
    def _clean_ids(conv_ids: list[str]) -> list[str]:
        return list(dict.fromkeys(cid.strip() for cid in conv_ids if cid and cid.strip()))

    def soft_delete_conversations(self, conv_ids: list[str]) -> list[str]:
        ids = self._clean_ids(conv_ids)
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        now = time.time()
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT id FROM conversations WHERE id IN ({placeholders}) AND deleted_at IS NULL",
                ids,
            ).fetchall()
            affected = [str(r["id"]) for r in rows]
            if affected:
                aff_ph = ",".join("?" for _ in affected)
                conn.execute(
                    f"UPDATE conversations SET deleted_at = ? WHERE id IN ({aff_ph})",
                    [now, *affected],
                )
            return affected

    def restore_conversations(self, conv_ids: list[str]) -> list[str]:
        ids = self._clean_ids(conv_ids)
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        now = time.time()
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT id FROM conversations WHERE id IN ({placeholders}) AND deleted_at IS NOT NULL",
                ids,
            ).fetchall()
            affected = [str(r["id"]) for r in rows]
            if affected:
                aff_ph = ",".join("?" for _ in affected)
                conn.execute(
                    f"UPDATE conversations SET deleted_at = NULL, updated_at = ? WHERE id IN ({aff_ph})",
                    [now, *affected],
                )
            return affected

    def hard_delete_conversations(self, conv_ids: list[str]) -> list[str]:
        ids = self._clean_ids(conv_ids)
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT id FROM conversations WHERE id IN ({placeholders})",
                ids,
            ).fetchall()
            affected = [str(r["id"]) for r in rows]
            if affected:
                aff_ph = ",".join("?" for _ in affected)
                conn.execute(
                    f"DELETE FROM conversations WHERE id IN ({aff_ph})",
                    affected,
                )
            return affected

    def list_messages(self, conv_id: str) -> list[ChatMessageRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM messages WHERE conversation_id = ? ORDER BY created_at ASC",
                (conv_id,),
            ).fetchall()
            return [self._row_to_msg(r) for r in rows]

    def add_message(self, msg: ChatMessageRecord) -> ChatMessageRecord:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO messages
                (id, conversation_id, role, content, reasoning, images_json,
                 tool_calls_json, tool_call_id, tool_name, meta_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    msg.id,
                    msg.conversation_id,
                    msg.role,
                    msg.content,
                    msg.reasoning,
                    json.dumps(msg.images),
                    json.dumps(msg.tool_calls),
                    msg.tool_call_id,
                    msg.tool_name,
                    json.dumps(msg.meta),
                    msg.created_at,
                ),
            )
            conn.execute(
                "UPDATE conversations SET updated_at = ? WHERE id = ?",
                (msg.created_at, msg.conversation_id),
            )
        return msg

    def trim_from_message(self, message_id: str) -> str | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT conversation_id, created_at FROM messages WHERE id = ?", (message_id,)
            ).fetchone()
            if not row:
                return None
            conv_id = str(row["conversation_id"])
            cut_ts = float(row["created_at"])
            conn.execute(
                "DELETE FROM messages WHERE conversation_id = ? AND created_at >= ?",
                (conv_id, cut_ts),
            )
            conn.execute(
                """
                UPDATE conversations
                SET compacted_summary = '', compacted_through_ts = 0.0
                WHERE id = ? AND compacted_through_ts >= ?
                """,
                (conv_id, cut_ts),
            )
            return conv_id

    def count_messages(self, conv_id: str) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM messages WHERE conversation_id = ?",
                (conv_id,),
            ).fetchone()
            return int(row["cnt"]) if row else 0

    def fork_conversation(
        self,
        conv_id: str,
        from_message_id: str,
        title: str = "",
        *,
        exec_node: str | None = None,
        workspace_subpath: str | None = None,
    ) -> tuple[ConversationSummary, int] | None:
        """Create a non-destructive child conversation copying messages up through `from_message_id`."""
        with self._connect() as conn:
            src_conv = conn.execute(
                "SELECT * FROM conversations WHERE id = ? AND deleted_at IS NULL",
                (conv_id,),
            ).fetchone()
            if not src_conv:
                return None
            target_msg = conn.execute(
                "SELECT id, created_at FROM messages WHERE id = ? AND conversation_id = ?",
                (from_message_id, conv_id),
            ).fetchone()
            if not target_msg:
                return None

            cut_ts = float(target_msg["created_at"])
            msgs = conn.execute(
                """
                SELECT * FROM messages
                WHERE conversation_id = ? AND created_at <= ?
                ORDER BY created_at ASC
                """,
                (conv_id, cut_ts),
            ).fetchall()

            now = time.time()
            new_id = uuid.uuid4().hex[:12]
            src_dict = dict(src_conv)
            base_title = str(src_dict.get("title") or "New Chat").strip()
            fork_title = title.strip() or (
                base_title if base_title.endswith("(Fork)") else f"{base_title[:46]} (Fork)"
            )
            src_compacted_ts = float(src_dict.get("compacted_through_ts") or 0.0)
            keep_compaction = src_compacted_ts > 0.0 and src_compacted_ts <= cut_ts
            target_exec_node = (
                exec_node if exec_node is not None else str(src_dict.get("exec_node") or "")
            )
            target_subpath = (
                workspace_subpath
                if workspace_subpath is not None
                else str(src_dict.get("workspace_subpath") or "")
            )
            conn.execute(
                """
                INSERT INTO conversations (
                    id, title, model, exec_node, workspace_subpath,
                    tools_enabled, web_search_enabled, swarm_enabled, vault_enabled,
                    auto_approve, auto_compact, memory_mode, agent_mode, steps_json,
                    pinned, compacted_summary, compacted_through_ts,
                    enabled_skills_json, enabled_mcps_json, system_prompt,
                    parent_conversation_id, forked_from_message_id, owner, owner_id,
                    created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    new_id,
                    fork_title,
                    str(src_dict.get("model") or "auto"),
                    target_exec_node,
                    target_subpath,
                    int(bool(src_dict.get("tools_enabled", 1))),
                    int(bool(src_dict.get("web_search_enabled", 0))),
                    int(bool(src_dict.get("swarm_enabled", 0))),
                    int(bool(src_dict.get("vault_enabled", 0))),
                    int(bool(src_dict.get("auto_approve", 0))),
                    int(bool(src_dict.get("auto_compact", 1))),
                    str(src_dict.get("memory_mode") or "read_write"),
                    str(src_dict.get("agent_mode") or "build"),
                    str(src_dict.get("steps_json") or "[]"),
                    str(src_dict.get("compacted_summary") or "") if keep_compaction else "",
                    src_compacted_ts if keep_compaction else 0.0,
                    str(src_dict.get("enabled_skills_json") or "[]"),
                    str(src_dict.get("enabled_mcps_json") or "[]"),
                    str(src_dict.get("system_prompt") or ""),
                    conv_id,
                    from_message_id,
                    str(src_dict.get("owner") or "local"),
                    str(src_dict.get("owner_id") or "admin"),
                    now,
                    now,
                ),
            )
            for m in msgs:
                conn.execute(
                    """
                    INSERT INTO messages (
                        id, conversation_id, role, content, reasoning,
                        images_json, tool_calls_json, tool_call_id, tool_name,
                        meta_json, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        uuid.uuid4().hex[:12],
                        new_id,
                        m["role"],
                        m["content"],
                        m["reasoning"],
                        m["images_json"],
                        m["tool_calls_json"],
                        m["tool_call_id"],
                        m["tool_name"],
                        m["meta_json"],
                        m["created_at"],
                    ),
                )
            new_row = conn.execute(
                "SELECT * FROM conversations WHERE id = ?", (new_id,)
            ).fetchone()
            assert new_row is not None
            return self._row_to_conv(new_row), len(msgs)

    # ── Swarm Persistence ────────────────────────────────────────────────────

    @staticmethod
    def _row_to_swarm_agent(row: sqlite3.Row) -> SwarmAgentRecord:
        rdict = dict(row)
        return SwarmAgentRecord(
            id=row["id"],
            run_id=row["run_id"],
            conversation_id=row["conversation_id"],
            role=row["role"],
            task=row["task"],
            model=row["model"],
            node_id=row["node_id"],
            readonly=bool(row["readonly"]),
            workspace_mode=(
                "worktree"
                if rdict.get("workspace_mode") == "worktree"
                else "shared"
            ),
            worktree_subpath=str(rdict.get("worktree_subpath") or ""),
            depends_on=json.loads(rdict.get("depends_on_json") or "[]"),
            held_locks=json.loads(rdict.get("held_locks_json") or "[]"),
            status=row["status"],
            round=int(row["round"] or 0),
            max_rounds=int(row["max_rounds"] or 8),
            phase=row["phase"] or "queued",
            active_tool=row["active_tool"],
            result=row["result"] or "",
            error=row["error"],
            tokens_per_sec=row["tokens_per_sec"],
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
        )

    @staticmethod
    def _row_to_swarm_msg(row: sqlite3.Row) -> SwarmWorkerMessage:
        return SwarmWorkerMessage(
            id=row["id"],
            agent_id=row["agent_id"],
            role=row["role"],
            content=row["content"] or "",
            reasoning=row["reasoning"] or "",
            tool_calls=json.loads(row["tool_calls_json"] or "[]"),
            tool_call_id=row["tool_call_id"],
            tool_name=row["tool_name"],
            meta=json.loads(row["meta_json"] or "{}"),
            created_at=float(row["created_at"]),
        )

    def create_swarm_run(self, conversation_id: str) -> SwarmRunRecord:
        now = time.time()
        run_id = uuid.uuid4().hex[:12]
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO swarm_runs (id, conversation_id, status, created_at, updated_at) "
                "VALUES (?, ?, 'running', ?, ?)",
                (run_id, conversation_id, now, now),
            )
        return SwarmRunRecord(
            id=run_id, conversation_id=conversation_id, status="running", agents=[], created_at=now, updated_at=now
        )

    def update_swarm_run_status(self, run_id: str, status: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE swarm_runs SET status = ?, updated_at = ? WHERE id = ?",
                (status, time.time(), run_id),
            )

    def recover_interrupted_swarms(self) -> tuple[int, int]:
        """Mark swarm runs/agents left active across a router restart as interrupted and clear locks."""
        now = time.time()
        with self._connect() as conn:
            cur_agents = conn.execute(
                """
                UPDATE swarm_agents
                SET status = 'error',
                    phase = 'interrupted',
                    active_tool = NULL,
                    error = 'Router restarted while swarm was active',
                    held_locks_json = '[]',
                    updated_at = ?
                WHERE status IN ('queued', 'running', 'waiting', 'blocked', 'waiting_approval')
                """,
                (now,),
            )
            cur_runs = conn.execute(
                """
                UPDATE swarm_runs
                SET status = 'error',
                    updated_at = ?
                WHERE status = 'running'
                """,
                (now,),
            )
            return int(cur_runs.rowcount or 0), int(cur_agents.rowcount or 0)

    def list_swarm_runs(self, conversation_id: str) -> list[SwarmRunRecord]:
        with self._connect() as conn:
            runs = conn.execute(
                "SELECT * FROM swarm_runs WHERE conversation_id = ? ORDER BY created_at ASC",
                (conversation_id,),
            ).fetchall()
            out: list[SwarmRunRecord] = []
            for r in runs:
                agents = conn.execute(
                    "SELECT * FROM swarm_agents WHERE run_id = ? ORDER BY created_at ASC",
                    (r["id"],),
                ).fetchall()
                out.append(
                    SwarmRunRecord(
                        id=r["id"],
                        conversation_id=r["conversation_id"],
                        status=r["status"],
                        agents=[self._row_to_swarm_agent(a) for a in agents],
                        created_at=float(r["created_at"]),
                        updated_at=float(r["updated_at"]),
                    )
                )
            return out

    def create_swarm_agent(
        self,
        *,
        run_id: str,
        conversation_id: str,
        role: str,
        task: str,
        model: str = "auto",
        node_id: str = "",
        readonly: bool = True,
        workspace_mode: str = "shared",
        worktree_subpath: str = "",
        depends_on: list[str] | None = None,
        max_rounds: int = 8,
    ) -> SwarmAgentRecord:
        now = time.time()
        agent_id = uuid.uuid4().hex[:12]
        deps = [str(d).strip() for d in (depends_on or []) if str(d).strip()]
        ws_mode = "worktree" if workspace_mode == "worktree" else "shared"
        init_status = "blocked" if deps else "queued"
        init_phase = f"blocked by {', '.join(deps[:3])}" if deps else "queued"
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO swarm_agents
                (id, run_id, conversation_id, role, task, model, node_id, readonly,
                 workspace_mode, worktree_subpath, depends_on_json, held_locks_json, status,
                 round, max_rounds, phase, active_tool, result, error, tokens_per_sec,
                 created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '[]', ?, 0, ?, ?, NULL, '', NULL, NULL, ?, ?)
                """,
                (
                    agent_id,
                    run_id,
                    conversation_id,
                    role,
                    task,
                    model,
                    node_id,
                    int(readonly),
                    ws_mode,
                    worktree_subpath,
                    json.dumps(deps),
                    init_status,
                    max_rounds,
                    init_phase,
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM swarm_agents WHERE id = ?", (agent_id,)).fetchone()
            return self._row_to_swarm_agent(row)

    def update_swarm_agent(self, agent_id: str, **fields: Any) -> SwarmAgentRecord | None:
        if not fields:
            return self.get_swarm_agent(agent_id)
        allowed = {
            "model",
            "node_id",
            "workspace_mode",
            "worktree_subpath",
            "status",
            "round",
            "max_rounds",
            "phase",
            "active_tool",
            "result",
            "error",
            "tokens_per_sec",
        }
        updates: dict[str, Any] = {k: v for k, v in fields.items() if k in allowed}
        if "depends_on" in fields:
            updates["depends_on_json"] = json.dumps(list(fields["depends_on"] or []))
        if "held_locks" in fields:
            updates["held_locks_json"] = json.dumps(list(fields["held_locks"] or []))
        updates["updated_at"] = time.time()
        cols_sql = ", ".join(f"{k} = ?" for k in updates)
        vals = list(updates.values()) + [agent_id]
        with self._connect() as conn:
            conn.execute(f"UPDATE swarm_agents SET {cols_sql} WHERE id = ?", vals)
            row = conn.execute("SELECT * FROM swarm_agents WHERE id = ?", (agent_id,)).fetchone()
            return self._row_to_swarm_agent(row) if row else None

    def get_swarm_agent(self, agent_id: str) -> SwarmAgentRecord | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM swarm_agents WHERE id = ?", (agent_id,)).fetchone()
            return self._row_to_swarm_agent(row) if row else None

    def list_swarm_agents(self, run_id: str) -> list[SwarmAgentRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM swarm_agents WHERE run_id = ? ORDER BY created_at ASC",
                (run_id,),
            ).fetchall()
            return [self._row_to_swarm_agent(r) for r in rows]

    def add_swarm_agent_message(self, msg: SwarmWorkerMessage) -> SwarmWorkerMessage:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO swarm_agent_messages
                (id, agent_id, role, content, reasoning, tool_calls_json, tool_call_id, tool_name, meta_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    msg.id,
                    msg.agent_id,
                    msg.role,
                    msg.content,
                    msg.reasoning,
                    json.dumps(msg.tool_calls),
                    msg.tool_call_id,
                    msg.tool_name,
                    json.dumps(msg.meta),
                    msg.created_at,
                ),
            )
        return msg

    def list_swarm_agent_messages(self, agent_id: str) -> list[SwarmWorkerMessage]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM swarm_agent_messages WHERE agent_id = ? ORDER BY created_at ASC",
                (agent_id,),
            ).fetchall()
            return [self._row_to_swarm_msg(r) for r in rows]

    @staticmethod
    def _row_to_swarm_post(row: sqlite3.Row) -> SwarmBoardPost:
        raw_kind = str(row["kind"] or "update")
        valid_kinds = ("update", "artifact", "decision", "blocker", "handoff")
        kind: SwarmBoardPostKind = (
            raw_kind if raw_kind in valid_kinds else "update"
        )  # type: ignore[assignment]
        return SwarmBoardPost(
            id=row["id"],
            run_id=row["run_id"],
            author_id=row["author_id"],
            author_role=row["author_role"],
            kind=kind,
            mentions=json.loads(row["mentions_json"] or "[]"),
            content=row["content"],
            created_at=float(row["created_at"]),
        )

    def add_swarm_post(
        self,
        *,
        run_id: str,
        author_id: str,
        author_role: str,
        kind: str = "update",
        mentions: list[str] | None = None,
        content: str,
    ) -> SwarmBoardPost:
        now = time.time()
        post_id = uuid.uuid4().hex[:12]
        cleaned_mentions = [str(m).strip() for m in (mentions or []) if str(m).strip()][:16]
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO swarm_posts (id, run_id, author_id, author_role, kind, mentions_json, content, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    post_id,
                    run_id,
                    author_id,
                    author_role,
                    kind,
                    json.dumps(cleaned_mentions),
                    content,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM swarm_posts WHERE id = ?", (post_id,)).fetchone()
            assert row is not None
            return self._row_to_swarm_post(row)

    def list_swarm_posts(
        self,
        run_id: str,
        *,
        since_id: str | None = None,
        kind: str | None = None,
        limit: int = 100,
    ) -> list[SwarmBoardPost]:
        clauses = ["run_id = ?"]
        params: list[Any] = [run_id]
        if kind:
            clauses.append("kind = ?")
            params.append(kind)
        with self._connect() as conn:
            if since_id:
                ref = conn.execute(
                    "SELECT created_at FROM swarm_posts WHERE id = ? AND run_id = ?",
                    (since_id, run_id),
                ).fetchone()
                if ref is not None:
                    clauses.append("created_at > ?")
                    params.append(float(ref["created_at"]))
            rows = conn.execute(
                f"SELECT * FROM swarm_posts WHERE {' AND '.join(clauses)} ORDER BY created_at ASC LIMIT ?",
                (*params, max(1, min(500, int(limit)))),
            ).fetchall()
            return [self._row_to_swarm_post(r) for r in rows]

    @staticmethod
    def _row_to_artifact(row: sqlite3.Row) -> ArtifactRecord:
        raw_kind = str(row["kind"] or "report")
        valid_kinds = ("plan", "report", "diagram", "html", "code", "walkthrough")
        kind: ArtifactKind = raw_kind if raw_kind in valid_kinds else "report"  # type: ignore[assignment]
        raw_status = str(row["status"] or "draft")
        valid_statuses = ("draft", "awaiting_approval", "approved", "superseded")
        status: ArtifactStatus = raw_status if raw_status in valid_statuses else "draft"  # type: ignore[assignment]
        return ArtifactRecord(
            id=row["id"],
            conversation_id=row["conversation_id"],
            slug=row["slug"],
            title=row["title"],
            kind=kind,
            status=status,
            current_version=int(row["current_version"] or 1),
            content=row["content"],
            summary=row["summary"] or "",
            owner=str(dict(row).get("owner") or "local"),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
        )

    @staticmethod
    def _row_to_artifact_version(row: sqlite3.Row) -> ArtifactVersionRecord:
        return ArtifactVersionRecord(
            id=row["id"],
            artifact_id=row["artifact_id"],
            version=int(row["version"]),
            content=row["content"],
            change_note=row["change_note"] or "",
            created_at=float(row["created_at"]),
        )

    def upsert_artifact(
        self,
        *,
        conversation_id: str,
        slug: str,
        title: str,
        kind: str = "report",
        content: str,
        summary: str = "",
        status: str = "draft",
        change_note: str = "",
    ) -> ArtifactRecord:
        now = time.time()
        clean_slug = (slug or "artifact.md").strip()[:120] or "artifact.md"
        clean_title = (title or clean_slug).strip()[:160] or clean_slug
        valid_kind = (
            kind
            if kind in ("plan", "report", "diagram", "html", "code", "walkthrough")
            else "report"
        )
        valid_status = (
            status
            if status in ("draft", "awaiting_approval", "approved", "superseded")
            else "draft"
        )
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT * FROM artifacts WHERE conversation_id = ? AND slug = ?",
                (conversation_id, clean_slug),
            ).fetchone()
            if existing is None:
                art_id = uuid.uuid4().hex[:12]
                conn.execute(
                    """
                    INSERT INTO artifacts
                    (id, conversation_id, slug, title, kind, status, current_version, content, summary, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)
                    """,
                    (
                        art_id,
                        conversation_id,
                        clean_slug,
                        clean_title,
                        valid_kind,
                        valid_status,
                        content,
                        summary.strip(),
                        now,
                        now,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO artifact_versions (id, artifact_id, version, content, change_note, created_at)
                    VALUES (?, ?, 1, ?, ?, ?)
                    """,
                    (uuid.uuid4().hex[:12], art_id, content, change_note or "Initial version", now),
                )
            else:
                art_id = str(existing["id"])
                next_ver = int(existing["current_version"] or 1) + 1
                conn.execute(
                    """
                    UPDATE artifacts
                    SET title = ?, kind = ?, status = ?, current_version = ?, content = ?, summary = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        clean_title,
                        valid_kind,
                        valid_status,
                        next_ver,
                        content,
                        summary.strip(),
                        now,
                        art_id,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO artifact_versions (id, artifact_id, version, content, change_note, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (uuid.uuid4().hex[:12], art_id, next_ver, content, change_note or f"v{next_ver}", now),
                )
            row = conn.execute("SELECT * FROM artifacts WHERE id = ?", (art_id,)).fetchone()
            assert row is not None
            return self._row_to_artifact(row)

    def list_artifacts(self, conv_id: str) -> list[ArtifactRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM artifacts WHERE conversation_id = ? ORDER BY updated_at DESC",
                (conv_id,),
            ).fetchall()
            return [self._row_to_artifact(r) for r in rows]

    def get_artifact(self, conv_id: str, art_id: str) -> ArtifactRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM artifacts WHERE id = ? AND conversation_id = ?",
                (art_id, conv_id),
            ).fetchone()
            return self._row_to_artifact(row) if row else None

    def get_active_approved_plan(self, conv_id: str) -> ArtifactRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM artifacts WHERE conversation_id = ? AND kind = 'plan' AND status = 'approved' ORDER BY updated_at DESC LIMIT 1",
                (conv_id,),
            ).fetchone()
            return self._row_to_artifact(row) if row else None

    def list_artifact_versions(self, conv_id: str, art_id: str) -> list[ArtifactVersionRecord]:
        with self._connect() as conn:
            owner = conn.execute(
                "SELECT id FROM artifacts WHERE id = ? AND conversation_id = ?",
                (art_id, conv_id),
            ).fetchone()
            if owner is None:
                return []
            rows = conn.execute(
                "SELECT * FROM artifact_versions WHERE artifact_id = ? ORDER BY version ASC",
                (art_id,),
            ).fetchall()
            return [self._row_to_artifact_version(r) for r in rows]

    def update_artifact(
        self, conv_id: str, art_id: str, patch: ArtifactUpdateRequest
    ) -> ArtifactRecord | None:
        existing = self.get_artifact(conv_id, art_id)
        if existing is None:
            return None
        now = time.time()
        next_title = patch.title.strip() if patch.title is not None and patch.title.strip() else existing.title
        next_summary = patch.summary.strip() if patch.summary is not None else existing.summary
        next_content = patch.content if patch.content is not None else existing.content
        content_changed = patch.content is not None and patch.content != existing.content
        next_ver = existing.current_version + 1 if content_changed else existing.current_version
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE artifacts
                SET title = ?, summary = ?, content = ?, current_version = ?, updated_at = ?
                WHERE id = ? AND conversation_id = ?
                """,
                (next_title, next_summary, next_content, next_ver, now, art_id, conv_id),
            )
            if content_changed:
                conn.execute(
                    """
                    INSERT INTO artifact_versions (id, artifact_id, version, content, change_note, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (uuid.uuid4().hex[:12], art_id, next_ver, next_content, patch.change_note or "Manual edit", now),
                )
            row = conn.execute("SELECT * FROM artifacts WHERE id = ?", (art_id,)).fetchone()
            return self._row_to_artifact(row) if row else None

    def delete_artifact(self, conv_id: str, art_id: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM artifacts WHERE id = ? AND conversation_id = ?",
                (art_id, conv_id),
            )
            return cur.rowcount > 0

    def set_artifact_status(
        self, conv_id: str, art_id: str, status: ArtifactStatus
    ) -> ArtifactRecord | None:
        now = time.time()
        with self._connect() as conn:
            conn.execute(
                "UPDATE artifacts SET status = ?, updated_at = ? WHERE id = ? AND conversation_id = ?",
                (status, now, art_id, conv_id),
            )
            row = conn.execute(
                "SELECT * FROM artifacts WHERE id = ? AND conversation_id = ?",
                (art_id, conv_id),
            ).fetchone()
            return self._row_to_artifact(row) if row else None

    def update_conversation_steps(
        self, conv_id: str, steps: list[AgentStepItem]
    ) -> list[AgentStepItem]:
        now = time.time()
        with self._connect() as conn:
            conn.execute(
                "UPDATE conversations SET steps_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps([s.model_dump() for s in steps]), now, conv_id),
            )
        return steps

    def get_message(self, message_id: str) -> ChatMessageRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM messages WHERE id = ?", (message_id,)
            ).fetchone()
            return self._row_to_msg(row) if row else None

    def update_message_meta(
        self, message_id: str, meta: dict[str, Any]
    ) -> ChatMessageRecord | None:
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE messages SET meta_json = ? WHERE id = ?",
                (json.dumps(meta), message_id),
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute(
                "SELECT * FROM messages WHERE id = ?", (message_id,)
            ).fetchone()
            return self._row_to_msg(row) if row else None


ARTIFACT_TOOLS_SCHEMA: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "write_artifact",
            "description": (
                "Create or update a persistent, versioned conversation Artifact (plan, report, Mermaid diagram, "
                "HTML/SVG preview, or code). Set request_approval=True on plans when pausing for user review."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "slug": {
                        "type": "string",
                        "description": "Stable filename-like identifier (e.g. 'implementation_plan.md', 'audit_report.md').",
                    },
                    "title": {"type": "string", "description": "Human-readable artifact title."},
                    "kind": {
                        "type": "string",
                        "enum": ["plan", "report", "diagram", "html", "code", "walkthrough"],
                        "default": "report",
                    },
                    "content": {"type": "string", "description": "Full artifact content (Markdown/Mermaid/HTML/code)."},
                    "summary": {"type": "string", "description": "Optional 1-line summary of the artifact."},
                    "request_approval": {
                        "type": "boolean",
                        "default": False,
                        "description": "If true, marks artifact awaiting_approval and pauses the turn for user review.",
                    },
                },
                "required": ["slug", "title", "kind", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "update_steps",
            "description": "Update the live step checklist pinned above the chat composer (survives compaction).",
            "parameters": {
                "type": "object",
                "properties": {
                    "steps": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "title": {"type": "string"},
                                "status": {
                                    "type": "string",
                                    "enum": ["pending", "in_progress", "done", "skipped", "failed"],
                                },
                            },
                            "required": ["title", "status"],
                        },
                    }
                },
                "required": ["steps"],
            },
        },
    },
]
