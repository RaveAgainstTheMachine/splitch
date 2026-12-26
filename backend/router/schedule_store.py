"""SQLite WAL persistence for Splitch Scheduled, Timed & Repeating Tasks."""

from __future__ import annotations

import contextlib
import sqlite3
import sys
import time
import uuid
from pathlib import Path

from backend.shared.models import (
    ScheduledTaskCreate,
    ScheduledTaskRecord,
    ScheduledTaskRunRecord,
    ScheduledTaskUpdate,
    ScheduleRunStatus,
)


class ScheduleStore:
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
                CREATE TABLE IF NOT EXISTS scheduled_tasks (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    prompt TEXT NOT NULL,
                    model_or_alias TEXT NOT NULL DEFAULT 'auto',
                    trigger_kind TEXT NOT NULL,
                    trigger_spec TEXT NOT NULL,
                    timezone TEXT NOT NULL DEFAULT 'UTC',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    next_run_at REAL,
                    last_run_at REAL,
                    run_count INTEGER NOT NULL DEFAULT 0,
                    max_runs INTEGER,
                    timeout_s REAL NOT NULL DEFAULT 180.0,
                    misfire_policy TEXT NOT NULL DEFAULT 'skip',
                    defer_during_gaming INTEGER NOT NULL DEFAULT 1,
                    idle_gpu_only INTEGER NOT NULL DEFAULT 0,
                    exec_node TEXT NOT NULL DEFAULT '',
                    workspace_subpath TEXT NOT NULL DEFAULT '',
                    capability_scope TEXT NOT NULL DEFAULT 'read_only',
                    vault_enabled INTEGER NOT NULL DEFAULT 0,
                    notify_on_complete INTEGER NOT NULL DEFAULT 0,
                    notify_on_failure INTEGER NOT NULL DEFAULT 1,
                    owner TEXT NOT NULL DEFAULT 'local',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_scheduled_tasks_due
                    ON scheduled_tasks(enabled, next_run_at);
                CREATE TABLE IF NOT EXISTS scheduled_task_runs (
                    id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    conversation_id TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    started_at REAL NOT NULL,
                    finished_at REAL,
                    duration_ms REAL,
                    node_id TEXT NOT NULL DEFAULT '',
                    model TEXT NOT NULL DEFAULT '',
                    error TEXT,
                    summary TEXT NOT NULL DEFAULT '',
                    FOREIGN KEY (task_id) REFERENCES scheduled_tasks(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_scheduled_runs_task
                    ON scheduled_task_runs(task_id, started_at DESC);
                """
            )
        if sys.platform != "win32":
            with contextlib.suppress(OSError):
                self.db_path.chmod(0o600)

    @staticmethod
    def _row_to_task(row: sqlite3.Row) -> ScheduledTaskRecord:
        return ScheduledTaskRecord(
            id=row["id"],
            name=row["name"],
            prompt=row["prompt"],
            model_or_alias=row["model_or_alias"] or "auto",
            trigger_kind=row["trigger_kind"],
            trigger_spec=row["trigger_spec"],
            timezone=row["timezone"] or "UTC",
            enabled=bool(row["enabled"]),
            next_run_at=row["next_run_at"],
            last_run_at=row["last_run_at"],
            run_count=int(row["run_count"] or 0),
            max_runs=row["max_runs"],
            timeout_s=float(row["timeout_s"] or 180.0),
            misfire_policy=row["misfire_policy"] or "skip",
            defer_during_gaming=bool(row["defer_during_gaming"]),
            idle_gpu_only=bool(row["idle_gpu_only"]),
            exec_node=row["exec_node"] or "",
            workspace_subpath=row["workspace_subpath"] or "",
            capability_scope="read_only",
            vault_enabled=bool(row["vault_enabled"]),
            notify_on_complete=bool(row["notify_on_complete"]),
            notify_on_failure=bool(row["notify_on_failure"]),
            owner=row["owner"] or "local",
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
        )

    @staticmethod
    def _row_to_run(row: sqlite3.Row) -> ScheduledTaskRunRecord:
        return ScheduledTaskRunRecord(
            id=row["id"],
            task_id=row["task_id"],
            conversation_id=row["conversation_id"] or "",
            status=row["status"],
            started_at=float(row["started_at"]),
            finished_at=row["finished_at"],
            duration_ms=row["duration_ms"],
            node_id=row["node_id"] or "",
            model=row["model"] or "",
            error=row["error"],
            summary=row["summary"] or "",
        )

    def list_tasks(self) -> list[ScheduledTaskRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM scheduled_tasks ORDER BY created_at DESC"
            ).fetchall()
            return [self._row_to_task(r) for r in rows]

    def get_task(self, task_id: str) -> ScheduledTaskRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM scheduled_tasks WHERE id = ?", (task_id,)
            ).fetchone()
            return self._row_to_task(row) if row else None

    def create_task(
        self, req: ScheduledTaskCreate, *, next_run_at: float | None
    ) -> ScheduledTaskRecord:
        tid = f"sch_{uuid.uuid4().hex[:10]}"
        now = time.time()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO scheduled_tasks (
                    id, name, prompt, model_or_alias, trigger_kind, trigger_spec,
                    timezone, enabled, next_run_at, last_run_at, run_count, max_runs,
                    timeout_s, misfire_policy, defer_during_gaming, idle_gpu_only,
                    exec_node, workspace_subpath, capability_scope, vault_enabled,
                    notify_on_complete, notify_on_failure, owner, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 0, ?, ?, ?, ?, ?, ?, ?, 'read_only', ?, ?, ?, 'local', ?, ?)
                """,
                (
                    tid,
                    req.name.strip(),
                    req.prompt,
                    req.model_or_alias.strip() or "auto",
                    req.trigger_kind,
                    req.trigger_spec.strip(),
                    req.timezone.strip() or "UTC",
                    1 if req.enabled else 0,
                    next_run_at,
                    req.max_runs,
                    float(req.timeout_s),
                    req.misfire_policy,
                    1 if req.defer_during_gaming else 0,
                    1 if req.idle_gpu_only else 0,
                    req.exec_node.strip(),
                    req.workspace_subpath.strip(),
                    1 if req.vault_enabled else 0,
                    1 if req.notify_on_complete else 0,
                    1 if req.notify_on_failure else 0,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM scheduled_tasks WHERE id = ?", (tid,)
            ).fetchone()
            assert row is not None
            return self._row_to_task(row)

    def update_task(
        self,
        task_id: str,
        req: ScheduledTaskUpdate,
        *,
        next_run_at: float | None = None,
        update_next_run: bool = False,
    ) -> ScheduledTaskRecord | None:
        fields: list[str] = []
        params: list[object] = []
        mapping = {
            "name": req.name.strip() if req.name is not None else None,
            "prompt": req.prompt,
            "model_or_alias": req.model_or_alias.strip() if req.model_or_alias is not None else None,
            "trigger_kind": req.trigger_kind,
            "trigger_spec": req.trigger_spec.strip() if req.trigger_spec is not None else None,
            "timezone": req.timezone.strip() if req.timezone is not None else None,
            "enabled": (1 if req.enabled else 0) if req.enabled is not None else None,
            "max_runs": req.max_runs,
            "timeout_s": float(req.timeout_s) if req.timeout_s is not None else None,
            "misfire_policy": req.misfire_policy,
            "defer_during_gaming": (1 if req.defer_during_gaming else 0)
            if req.defer_during_gaming is not None
            else None,
            "idle_gpu_only": (1 if req.idle_gpu_only else 0)
            if req.idle_gpu_only is not None
            else None,
            "exec_node": req.exec_node.strip() if req.exec_node is not None else None,
            "workspace_subpath": req.workspace_subpath.strip()
            if req.workspace_subpath is not None
            else None,
            "vault_enabled": (1 if req.vault_enabled else 0)
            if req.vault_enabled is not None
            else None,
            "notify_on_complete": (1 if req.notify_on_complete else 0)
            if req.notify_on_complete is not None
            else None,
            "notify_on_failure": (1 if req.notify_on_failure else 0)
            if req.notify_on_failure is not None
            else None,
        }
        for col, val in mapping.items():
            if val is not None:
                fields.append(f"{col} = ?")
                params.append(val)
        if update_next_run:
            fields.append("next_run_at = ?")
            params.append(next_run_at)
        now = time.time()
        fields.append("updated_at = ?")
        params.append(now)
        params.append(task_id)
        with self._connect() as conn:
            cur = conn.execute(
                f"UPDATE scheduled_tasks SET {', '.join(fields)} WHERE id = ?",
                tuple(params),
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute(
                "SELECT * FROM scheduled_tasks WHERE id = ?", (task_id,)
            ).fetchone()
            return self._row_to_task(row) if row else None

    def delete_task(self, task_id: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM scheduled_tasks WHERE id = ?", (task_id,))
            return cur.rowcount > 0

    def list_due_tasks(self, now_ts: float) -> list[ScheduledTaskRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM scheduled_tasks
                WHERE enabled = 1 AND next_run_at IS NOT NULL AND next_run_at <= ?
                ORDER BY next_run_at ASC
                """,
                (float(now_ts),),
            ).fetchall()
            return [self._row_to_task(r) for r in rows]

    def has_active_run(self, task_id: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM scheduled_task_runs
                WHERE task_id = ? AND status IN ('queued', 'running')
                LIMIT 1
                """,
                (task_id,),
            ).fetchone()
            return row is not None

    def create_run(
        self,
        task_id: str,
        *,
        status: ScheduleRunStatus = "queued",
        conversation_id: str = "",
        started_at: float | None = None,
    ) -> ScheduledTaskRunRecord:
        rid = f"run_{uuid.uuid4().hex[:10]}"
        ts = float(time.time() if started_at is None else started_at)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO scheduled_task_runs (
                    id, task_id, conversation_id, status, started_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (rid, task_id, conversation_id, status, ts),
            )
            row = conn.execute(
                "SELECT * FROM scheduled_task_runs WHERE id = ?", (rid,)
            ).fetchone()
            assert row is not None
            return self._row_to_run(row)

    def finish_run(
        self,
        run_id: str,
        *,
        status: ScheduleRunStatus,
        conversation_id: str = "",
        node_id: str = "",
        model: str = "",
        error: str | None = None,
        summary: str = "",
        duration_ms: float | None = None,
    ) -> ScheduledTaskRunRecord | None:
        now = time.time()
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE scheduled_task_runs
                SET status = ?,
                    conversation_id = CASE WHEN ? != '' THEN ? ELSE conversation_id END,
                    finished_at = ?,
                    duration_ms = ?,
                    node_id = CASE WHEN ? != '' THEN ? ELSE node_id END,
                    model = CASE WHEN ? != '' THEN ? ELSE model END,
                    error = ?,
                    summary = ?
                WHERE id = ?
                """,
                (
                    status,
                    conversation_id,
                    conversation_id,
                    now,
                    duration_ms,
                    node_id,
                    node_id,
                    model,
                    model,
                    error,
                    summary[:2000],
                    run_id,
                ),
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute(
                "SELECT * FROM scheduled_task_runs WHERE id = ?", (run_id,)
            ).fetchone()
            return self._row_to_run(row) if row else None

    def list_runs(self, task_id: str, limit: int = 30) -> list[ScheduledTaskRunRecord]:
        safe_limit = max(1, min(200, int(limit)))
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM scheduled_task_runs
                WHERE task_id = ?
                ORDER BY started_at DESC
                LIMIT ?
                """,
                (task_id, safe_limit),
            ).fetchall()
            return [self._row_to_run(r) for r in rows]

    def mark_task_executed(
        self,
        task_id: str,
        *,
        ran_at: float,
        next_run_at: float | None,
        disable: bool = False,
    ) -> ScheduledTaskRecord | None:
        now = time.time()
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE scheduled_tasks
                SET last_run_at = ?,
                    run_count = run_count + 1,
                    next_run_at = ?,
                    enabled = CASE WHEN ? = 1 THEN 0 ELSE enabled END,
                    updated_at = ?
                WHERE id = ?
                """,
                (float(ran_at), next_run_at, 1 if disable else 0, now, task_id),
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute(
                "SELECT * FROM scheduled_tasks WHERE id = ?", (task_id,)
            ).fetchone()
            return self._row_to_task(row) if row else None

    def recover_interrupted_runs(self) -> int:
        now = time.time()
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE scheduled_task_runs
                SET status = 'failed',
                    finished_at = ?,
                    error = 'interrupted by router restart'
                WHERE status IN ('queued', 'running')
                """,
                (now,),
            )
            return cur.rowcount
