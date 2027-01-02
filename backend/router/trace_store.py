"""Durable SQLite WAL store for request traces and cluster scheduling events."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

from backend.shared.models.telemetry import (
    ClusterEvent,
    KvBenchProfileSummary,
    KvBenchReport,
    TraceEntry,
    TraceSummary,
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS traces (
    id TEXT PRIMARY KEY,
    timestamp REAL NOT NULL,
    endpoint TEXT NOT NULL,
    requested_model TEXT NOT NULL,
    resolved_node TEXT NOT NULL,
    resolved_model TEXT NOT NULL,
    fallback_reason TEXT,
    status_code INTEGER NOT NULL,
    stream INTEGER NOT NULL DEFAULT 0,
    ttft_ms REAL,
    duration_ms REAL NOT NULL,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    tokens_per_sec REAL,
    attempts INTEGER NOT NULL DEFAULT 1,
    est_vram_mb REAL,
    route_latency_ms REAL,
    skip_reasons_json TEXT NOT NULL DEFAULT '{}',
    owner TEXT NOT NULL DEFAULT 'local',
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_traces_ts ON traces(timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_traces_node_model_ts ON traces(resolved_node, resolved_model, timestamp DESC);

CREATE TABLE IF NOT EXISTS cluster_events (
    id TEXT PRIMARY KEY,
    timestamp REAL NOT NULL,
    kind TEXT NOT NULL,
    node_id TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_cluster_events_ts ON cluster_events(timestamp DESC);

CREATE TABLE IF NOT EXISTS review_runs (
    id TEXT PRIMARY KEY,
    timestamp REAL NOT NULL,
    mode TEXT NOT NULL,
    overall_verdict TEXT NOT NULL,
    has_external INTEGER NOT NULL DEFAULT 0,
    owner TEXT NOT NULL DEFAULT 'local',
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_review_runs_ts ON review_runs(timestamp DESC);

CREATE TABLE IF NOT EXISTS bench_kv_runs (
    id TEXT PRIMARY KEY,
    timestamp REAL NOT NULL,
    node_id TEXT NOT NULL,
    preset TEXT NOT NULL DEFAULT 'ceiling',
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bench_kv_runs_ts ON bench_kv_runs(timestamp DESC);

CREATE TABLE IF NOT EXISTS bench_profiles (
    node_id TEXT NOT NULL,
    engine TEXT NOT NULL,
    model TEXT NOT NULL,
    recipe_label TEXT NOT NULL,
    max_fit_ctx INTEGER NOT NULL DEFAULT 0,
    spill_ctx INTEGER,
    oom_ctx INTEGER,
    kv_mb_per_1k_tokens REAL NOT NULL DEFAULT 0.0,
    break_even_ctx INTEGER,
    pp_tok_s REAL NOT NULL DEFAULT 0.0,
    tg_tok_s REAL NOT NULL DEFAULT 0.0,
    peak_vram_mb REAL NOT NULL DEFAULT 0.0,
    recall_pct REAL NOT NULL DEFAULT 0.0,
    updated_at REAL NOT NULL DEFAULT 0.0,
    PRIMARY KEY (node_id, engine, model, recipe_label)
);
"""


def _percentile(sorted_vals: list[float], pct: float) -> float | None:
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return round(sorted_vals[0], 1)
    idx = (len(sorted_vals) - 1) * pct
    lo = int(idx)
    hi = min(len(sorted_vals) - 1, lo + 1)
    frac = idx - lo
    return round(sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac, 1)


class TraceStore:
    """Async-safe SQLite WAL persistence for request traces and cluster events."""

    def __init__(
        self,
        db_path: Path,
        *,
        max_rows: int = 10_000,
        max_age_s: float = 7.0 * 86400.0,
    ) -> None:
        self.db_path = db_path
        self.max_rows = max(100, max_rows)
        self.max_age_s = max(60.0, max_age_s)
        self._write_count = 0
        self._init_sync()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_sync(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(_SCHEMA)
            cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(traces)").fetchall()
            }
            if "owner" not in cols:
                conn.execute(
                    "ALTER TABLE traces ADD COLUMN owner TEXT NOT NULL DEFAULT 'local'"
                )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_traces_owner_ts ON traces(owner, timestamp DESC)"
            )
            conn.commit()
        finally:
            conn.close()
        if os.name != "nt" and self.db_path.exists():
            try:
                os.chmod(self.db_path, 0o600)
            except OSError:
                pass

    def _prune_locked(self, conn: sqlite3.Connection) -> None:
        cutoff = time.time() - self.max_age_s
        conn.execute("DELETE FROM traces WHERE timestamp < ?", (cutoff,))
        conn.execute(
            "DELETE FROM traces WHERE id NOT IN "
            "(SELECT id FROM traces ORDER BY timestamp DESC LIMIT ?)",
            (self.max_rows,),
        )
        conn.execute("DELETE FROM cluster_events WHERE timestamp < ?", (cutoff,))
        conn.execute(
            "DELETE FROM cluster_events WHERE id NOT IN "
            "(SELECT id FROM cluster_events ORDER BY timestamp DESC LIMIT ?)",
            (self.max_rows,),
        )

    def _append_trace_sync(self, entry: TraceEntry) -> None:
        conn = self._connect()
        try:
            conn.execute(
                """
                INSERT OR REPLACE INTO traces (
                    id, timestamp, endpoint, requested_model, resolved_node, resolved_model,
                    fallback_reason, status_code, stream, ttft_ms, duration_ms,
                    prompt_tokens, completion_tokens, tokens_per_sec, attempts,
                    est_vram_mb, route_latency_ms, skip_reasons_json, error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry.id,
                    entry.timestamp,
                    entry.endpoint,
                    entry.requested_model,
                    entry.resolved_node,
                    entry.resolved_model,
                    entry.fallback_reason,
                    entry.status_code,
                    1 if entry.stream else 0,
                    entry.ttft_ms,
                    entry.duration_ms,
                    entry.prompt_tokens,
                    entry.completion_tokens,
                    entry.tokens_per_sec,
                    entry.attempts,
                    entry.est_vram_mb,
                    entry.route_latency_ms,
                    json.dumps(entry.skip_reasons),
                    entry.error,
                ),
            )
            self._write_count += 1
            if self._write_count % 100 == 0:
                self._prune_locked(conn)
            conn.commit()
        finally:
            conn.close()

    def _append_event_sync(self, event: ClusterEvent) -> None:
        conn = self._connect()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO cluster_events (id, timestamp, kind, node_id, detail) "
                "VALUES (?, ?, ?, ?, ?)",
                (event.id, event.timestamp, event.kind, event.node_id, event.detail),
            )
            conn.commit()
        finally:
            conn.close()

    def _recent_traces_sync(self, limit: int) -> list[TraceEntry]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM traces ORDER BY timestamp DESC LIMIT ?", (limit,)
            ).fetchall()
        finally:
            conn.close()
        out: list[TraceEntry] = []
        for r in rows:
            try:
                skips = json.loads(r["skip_reasons_json"] or "{}")
                if not isinstance(skips, dict):
                    skips = {}
            except ValueError:
                skips = {}
            out.append(
                TraceEntry(
                    id=r["id"],
                    timestamp=r["timestamp"],
                    endpoint=r["endpoint"],
                    requested_model=r["requested_model"],
                    resolved_node=r["resolved_node"],
                    resolved_model=r["resolved_model"],
                    fallback_reason=r["fallback_reason"],
                    status_code=r["status_code"],
                    stream=bool(r["stream"]),
                    ttft_ms=r["ttft_ms"],
                    duration_ms=r["duration_ms"],
                    prompt_tokens=r["prompt_tokens"],
                    completion_tokens=r["completion_tokens"],
                    tokens_per_sec=r["tokens_per_sec"],
                    attempts=r["attempts"],
                    est_vram_mb=r["est_vram_mb"],
                    route_latency_ms=r["route_latency_ms"],
                    skip_reasons=skips,
                    owner=str(dict(r).get("owner") or "local"),
                    error=r["error"],
                )
            )
        return out

    def _recent_events_sync(self, limit: int) -> list[ClusterEvent]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM cluster_events ORDER BY timestamp DESC LIMIT ?", (limit,)
            ).fetchall()
        finally:
            conn.close()
        return [
            ClusterEvent(
                id=r["id"],
                timestamp=r["timestamp"],
                kind=r["kind"],
                node_id=r["node_id"],
                detail=r["detail"],
            )
            for r in rows
        ]

    def _summarize_sync(self, window_s: int) -> TraceSummary:
        cutoff = time.time() - max(1, window_s)
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM traces WHERE timestamp >= ? ORDER BY timestamp DESC",
                (cutoff,),
            ).fetchall()
            ev_rows = conn.execute(
                "SELECT * FROM cluster_events WHERE timestamp >= ? ORDER BY timestamp DESC LIMIT 50",
                (cutoff,),
            ).fetchall()
        finally:
            conn.close()

        total = len(rows)
        errors = 0
        failovers = 0
        ttfts: list[float] = []
        tps_vals: list[float] = []
        comp_total = 0
        prompt_total = 0
        by_node: dict[str, dict[str, Any]] = {}
        by_model: dict[str, dict[str, Any]] = {}

        for r in rows:
            is_err = r["status_code"] >= 400 or bool(r["error"])
            if is_err:
                errors += 1
            if r["fallback_reason"] or r["attempts"] > 1:
                failovers += 1
            if r["ttft_ms"] is not None:
                ttfts.append(float(r["ttft_ms"]))
            if r["tokens_per_sec"] is not None:
                tps_vals.append(float(r["tokens_per_sec"]))
            comp_total += int(r["completion_tokens"] or 0)
            prompt_total += int(r["prompt_tokens"] or 0)

            nid = r["resolved_node"]
            nb = by_node.setdefault(nid, {"requests": 0, "errors": 0, "tokens": 0, "_tps": []})
            nb["requests"] += 1
            if is_err:
                nb["errors"] += 1
            nb["tokens"] += int(r["completion_tokens"] or 0)
            if r["tokens_per_sec"] is not None:
                nb["_tps"].append(float(r["tokens_per_sec"]))

            mid = r["resolved_model"]
            mb = by_model.setdefault(mid, {"requests": 0, "errors": 0, "tokens": 0, "_tps": []})
            mb["requests"] += 1
            if is_err:
                mb["errors"] += 1
            mb["tokens"] += int(r["completion_tokens"] or 0)
            if r["tokens_per_sec"] is not None:
                mb["_tps"].append(float(r["tokens_per_sec"]))

        for bucket in (*by_node.values(), *by_model.values()):
            vals = bucket.pop("_tps")
            bucket["avg_tps"] = round(sum(vals) / len(vals), 1) if vals else None

        ttfts.sort()
        events = [
            ClusterEvent(
                id=e["id"],
                timestamp=e["timestamp"],
                kind=e["kind"],
                node_id=e["node_id"],
                detail=e["detail"],
            )
            for e in ev_rows
        ]
        return TraceSummary(
            window_s=window_s,
            total_requests=total,
            error_count=errors,
            error_rate=round(errors / total, 4) if total else 0.0,
            failover_count=failovers,
            failover_rate=round(failovers / total, 4) if total else 0.0,
            ttft_p50_ms=_percentile(ttfts, 0.50),
            ttft_p95_ms=_percentile(ttfts, 0.95),
            avg_tps=round(sum(tps_vals) / len(tps_vals), 1) if tps_vals else None,
            total_completion_tokens=comp_total,
            total_prompt_tokens=prompt_total,
            by_node=by_node,
            by_model=by_model,
            recent_events=events,
        )

    async def append_trace(self, entry: TraceEntry) -> None:
        await asyncio.to_thread(self._append_trace_sync, entry)

    async def append_event(self, event: ClusterEvent) -> None:
        await asyncio.to_thread(self._append_event_sync, event)

    async def recent_traces(self, limit: int = 200) -> list[TraceEntry]:
        return await asyncio.to_thread(self._recent_traces_sync, limit)

    async def recent_events(self, limit: int = 50) -> list[ClusterEvent]:
        return await asyncio.to_thread(self._recent_events_sync, limit)

    def _node_model_stats_sync(self, window_s: float = 86400.0) -> dict[tuple[str, str], dict[str, float]]:
        import re

        cutoff = time.time() - max(1.0, float(window_s))
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT resolved_node, resolved_model, status_code, ttft_ms, tokens_per_sec, est_vram_mb
                FROM traces
                WHERE timestamp >= ? AND resolved_node != '' AND resolved_model != ''
                """,
                (cutoff,),
            ).fetchall()
            load_rows = conn.execute(
                """
                SELECT node_id, detail
                FROM cluster_events
                WHERE timestamp >= ? AND kind = 'model_load' AND node_id != ''
                """,
                (cutoff,),
            ).fetchall()
        finally:
            conn.close()
        grouped: dict[tuple[str, str], list[tuple[int, float | None, float | None, float | None]]] = {}
        for nid, mid, sc, ttft, tps, vram in rows:
            grouped.setdefault((str(nid), str(mid)), []).append(
                (int(sc), ttft, tps, float(vram) if vram is not None else None)
            )
        load_ms_by_key: dict[tuple[str, str], list[float]] = {}
        load_re = re.compile(r"^(.+?)\s+\([^,]+,\s*(\d+(?:\.\d+)?)ms\)\s*$")
        for nid, detail in load_rows:
            m = load_re.match(str(detail or "").strip())
            if m:
                load_ms_by_key.setdefault((str(nid), m.group(1).strip()), []).append(
                    float(m.group(2))
                )
        out: dict[tuple[str, str], dict[str, float]] = {}
        all_keys = set(grouped) | set(load_ms_by_key)
        for key in all_keys:
            items = grouped.get(key, [])
            total = len(items)
            errors = sum(1 for sc, _, _, _ in items if sc >= 400)
            tps_vals = sorted(float(tps) for sc, _, tps, _ in items if sc < 400 and tps is not None and tps > 0)
            ttft_vals = sorted(float(ttft) for sc, ttft, _, _ in items if sc < 400 and ttft is not None and ttft >= 0)
            vram_vals = [v for _, _, _, v in items if v is not None and v > 0]
            load_vals = load_ms_by_key.get(key, [])
            median_tps = tps_vals[len(tps_vals) // 2] if tps_vals else 0.0
            ttft_p50 = ttft_vals[len(ttft_vals) // 2] if ttft_vals else 0.0
            ttft_p95 = _percentile(ttft_vals, 0.95) or 0.0
            peak_vram = max(vram_vals) if vram_vals else 0.0
            avg_load = (sum(load_vals) / len(load_vals)) if load_vals else 0.0
            out[key] = {
                "sample_count": float(total),
                "median_tps": round(median_tps, 2),
                "ttft_p50_ms": round(ttft_p50, 1),
                "ttft_p95_ms": round(ttft_p95, 1),
                "error_rate": round(errors / total, 4) if total else 0.0,
                "peak_vram_mb": round(peak_vram, 1),
                "avg_load_ms": round(avg_load, 1),
                "load_sample_count": float(len(load_vals)),
            }
        return out

    async def summarize(self, window_s: int = 86400) -> TraceSummary:
        return await asyncio.to_thread(self._summarize_sync, window_s)

    async def node_model_stats(self, window_s: float = 86400.0) -> dict[tuple[str, str], dict[str, float]]:
        return await asyncio.to_thread(self._node_model_stats_sync, window_s)

    def _append_review_run_sync(self, run_dict: dict[str, Any]) -> None:
        conn = self._connect()
        try:
            conn.execute(
                """
                INSERT OR REPLACE INTO review_runs
                (id, timestamp, mode, overall_verdict, has_external, owner, payload_json)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(run_dict.get("id") or ""),
                    float(run_dict.get("timestamp") or time.time()),
                    str(run_dict.get("mode") or "compare"),
                    str(run_dict.get("overall_verdict") or "unknown"),
                    int(bool(run_dict.get("has_external_reviewers", False))),
                    str(run_dict.get("owner") or "local"),
                    json.dumps(run_dict),
                ),
            )
            conn.execute(
                "DELETE FROM review_runs WHERE id NOT IN "
                "(SELECT id FROM review_runs ORDER BY timestamp DESC LIMIT 200)"
            )
            conn.commit()
        finally:
            conn.close()

    def _recent_review_runs_sync(self, limit: int = 20) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT payload_json FROM review_runs ORDER BY timestamp DESC LIMIT ?",
                (max(1, min(limit, 100)),),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                try:
                    parsed = json.loads(r["payload_json"])
                    if isinstance(parsed, dict):
                        out.append(parsed)
                except ValueError:
                    continue
            return out
        finally:
            conn.close()

    async def append_review_run(self, run_dict: dict[str, Any]) -> None:
        await asyncio.to_thread(self._append_review_run_sync, run_dict)

    async def recent_review_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self._recent_review_runs_sync, limit)

    def _save_kv_bench_run_sync(self, report: KvBenchReport) -> None:
        conn = self._connect()
        try:
            conn.execute(
                """
                INSERT OR REPLACE INTO bench_kv_runs (id, timestamp, node_id, preset, payload_json)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    report.id,
                    float(report.timestamp),
                    report.node_id,
                    report.preset,
                    json.dumps(report.model_dump(mode="json")),
                ),
            )
            conn.execute(
                "DELETE FROM bench_kv_runs WHERE id NOT IN "
                "(SELECT id FROM bench_kv_runs ORDER BY timestamp DESC LIMIT 50)"
            )
            conn.commit()
        finally:
            conn.close()

    def _list_kv_bench_runs_sync(self, limit: int = 25) -> list[KvBenchReport]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT payload_json FROM bench_kv_runs ORDER BY timestamp DESC LIMIT ?",
                (max(1, min(limit, 100)),),
            ).fetchall()
            out: list[KvBenchReport] = []
            for r in rows:
                try:
                    out.append(KvBenchReport.model_validate(json.loads(r["payload_json"])))
                except (ValueError, TypeError):
                    continue
            return out
        finally:
            conn.close()

    def _upsert_bench_profile_sync(self, profile: KvBenchProfileSummary) -> None:
        conn = self._connect()
        try:
            conn.execute(
                """
                INSERT OR REPLACE INTO bench_profiles (
                    node_id, engine, model, recipe_label, max_fit_ctx, spill_ctx, oom_ctx,
                    kv_mb_per_1k_tokens, break_even_ctx, pp_tok_s, tg_tok_s, peak_vram_mb,
                    recall_pct, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    profile.node_id,
                    profile.engine,
                    profile.model,
                    profile.recipe_label,
                    int(profile.max_fit_ctx),
                    profile.spill_ctx,
                    profile.oom_ctx,
                    float(profile.kv_mb_per_1k_tokens),
                    profile.break_even_ctx,
                    float(profile.pp_tok_s),
                    float(profile.tg_tok_s),
                    float(profile.peak_vram_mb),
                    float(profile.recall_pct),
                    float(profile.updated_at or time.time()),
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def _list_bench_profiles_sync(
        self, node_id: str | None = None
    ) -> list[KvBenchProfileSummary]:
        conn = self._connect()
        try:
            if node_id:
                rows = conn.execute(
                    "SELECT * FROM bench_profiles WHERE node_id = ? ORDER BY updated_at DESC",
                    (node_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM bench_profiles ORDER BY updated_at DESC"
                ).fetchall()
            return [
                KvBenchProfileSummary(
                    node_id=str(r["node_id"]),
                    engine=str(r["engine"]),
                    model=str(r["model"]),
                    recipe_label=str(r["recipe_label"]),
                    max_fit_ctx=int(r["max_fit_ctx"]),
                    spill_ctx=int(r["spill_ctx"]) if r["spill_ctx"] is not None else None,
                    oom_ctx=int(r["oom_ctx"]) if r["oom_ctx"] is not None else None,
                    kv_mb_per_1k_tokens=float(r["kv_mb_per_1k_tokens"]),
                    break_even_ctx=(
                        int(r["break_even_ctx"]) if r["break_even_ctx"] is not None else None
                    ),
                    pp_tok_s=float(r["pp_tok_s"]),
                    tg_tok_s=float(r["tg_tok_s"]),
                    peak_vram_mb=float(r["peak_vram_mb"]),
                    recall_pct=float(r["recall_pct"]),
                    updated_at=float(r["updated_at"]),
                )
                for r in rows
            ]
        finally:
            conn.close()

    async def save_kv_bench_run(self, report: KvBenchReport) -> None:
        await asyncio.to_thread(self._save_kv_bench_run_sync, report)

    async def list_kv_bench_runs(self, limit: int = 25) -> list[KvBenchReport]:
        return await asyncio.to_thread(self._list_kv_bench_runs_sync, limit)

    async def upsert_bench_profile(self, profile: KvBenchProfileSummary) -> None:
        await asyncio.to_thread(self._upsert_bench_profile_sync, profile)

    async def list_bench_profiles(
        self, node_id: str | None = None
    ) -> list[KvBenchProfileSummary]:
        return await asyncio.to_thread(self._list_bench_profiles_sync, node_id)
