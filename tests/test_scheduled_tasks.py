"""Spec-first independent verification tests for Splitch Scheduled Tasks (ST-1 to ST-4).

Zero internal fakes: runs against real SQLite WAL databases, real FastAPI TestClient,
real ClusterState, and a real loopback HTTP server for external OpenAI-compatible LLM calls.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.router.chat_context import adjust_reasoning_effort_on_error, requires_tool_approval
from backend.router.chat_mcp import call_mcp_tool
from backend.router.chat_store import ChatStore
from backend.router.config import SplitchConfig
from backend.router.media_api import MediaService
from backend.router.memory_distiller import MemoryDistillScheduler
from backend.router.memory_store import MemoryStore
from backend.router.schedule_api import build_schedule_router
from backend.router.schedule_runner import ScheduleRunner
from backend.router.schedule_store import ScheduleStore
from backend.router.swarm import SwarmManager
from backend.router.telemetry import ClusterState
from backend.shared.cron_eval import (
    compute_next_run_at,
    parse_cron_expression,
    validate_timezone,
)
from backend.shared.models import (
    LoadedModel,
    NodeStatus,
    NodeTelemetry,
    ScheduledTaskCreate,
    ScheduledTaskRecord,
    ScheduledTaskRunRecord,
    ScheduledTaskUpdate,
)


def _start_loopback_llm(
    outcomes: list[tuple[int, str]],
) -> tuple[ThreadingHTTPServer, str, list[dict[str, Any]]]:
    """Start a real loopback OpenAI-compatible SSE stub server."""
    recorded_bodies: list[dict[str, Any]] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            recorded_bodies.append(json.loads(raw.decode("utf-8")))
            status, body_text = outcomes.pop(0) if outcomes else (200, "Scheduled check OK.")
            if status >= 400:
                payload = body_text.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return

            sse_chunk = (
                f"data: {json.dumps({'choices': [{'delta': {'content': body_text}}]})}\n\n"
                "data: [DONE]\n\n"
            ).encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(sse_chunk)))
            self.end_headers()
            self.wfile.write(sse_chunk)

        def log_message(self, format: str, *args: object) -> None:
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    host, port = srv.server_address
    return srv, f"http://{host}:{port}", recorded_bodies


def _build_cluster(
    tmp_path: Path,
    engine_url: str,
    *,
    gaming_active: bool = False,
) -> ClusterState:
    cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
    cluster.nodes["gpu-1"] = NodeStatus(
        node_id="gpu-1",
        display_name="GPU 1",
        role="gpu",
        agent_url=engine_url,
        engine_url=engine_url,
        online=True,
        telemetry=NodeTelemetry(
            node_id="gpu-1",
            role="gpu",
            platform="linux",
            timestamp=1.0,
            online=True,
            engine="llama-server",
            engine_healthy=True,
            gaming_active=gaming_active,
            context_length=32768,
            models=[LoadedModel(id="qwen-32b", status="loaded")],
        ),
    )
    return cluster


def _build_runner(
    tmp_path: Path,
    cluster: ClusterState,
) -> tuple[ScheduleStore, ChatStore, ScheduleRunner]:
    db_path = tmp_path / "chats.db"
    chat_store = ChatStore(db_path)
    schedule_store = ScheduleStore(db_path)
    mem_store = MemoryStore(db_path)
    distill_scheduler = MemoryDistillScheduler()
    media_service = MediaService(cluster, tmp_path)
    pending_approvals: dict[str, asyncio.Future[bool]] = {}
    swarm_mgr = SwarmManager(
        cluster,
        chat_store,
        pending_approvals,
        requires_tool_approval,
        adjust_reasoning_effort_on_error,
        call_mcp_tool,
    )
    runner = ScheduleRunner(
        cluster=cluster,
        chat_store=chat_store,
        schedule_store=schedule_store,
        mem_store=mem_store,
        swarm_mgr=swarm_mgr,
        distill_scheduler=distill_scheduler,
        media_service=media_service,
        data_dir=tmp_path,
        skills_dir=tmp_path / "skills",
        scopes_file=tmp_path / "workspace_scopes.json",
        poll_interval_s=10.0,
    )
    return schedule_store, chat_store, runner


# =============================================================================
# ST-1: cron_eval.py
# =============================================================================


def test_validate_timezone_accepts_iana_and_rejects_invalid() -> None:
    assert isinstance(validate_timezone("UTC"), ZoneInfo)
    assert validate_timezone("America/New_York").key == "America/New_York"
    assert validate_timezone("Europe/London").key == "Europe/London"

    for bad_tz in ("", "Invalid/Zone", "Mars/Olympus", "Not_A_TZ"):
        with pytest.raises(ValueError):
            validate_timezone(bad_tz)


def test_parse_cron_expression_valid_syntax() -> None:
    parsed = parse_cron_expression("*/15 9-17 1,15 1-12/2 0,5-7")
    assert parsed is not None
    # Wildcards and single values
    assert parse_cron_expression("0 0 * * *") is not None
    assert parse_cron_expression("30 23 31 12 7") is not None


@pytest.mark.parametrize(
    "bad_expr",
    [
        "",
        "* * * *",
        "* * * * * *",
        "60 * * * *",
        "* 24 * * *",
        "* * 0 * *",
        "* * 32 * *",
        "* * * 0 *",
        "* * * 13 *",
        "* * * * 8",
        "*/0 * * * *",
        "*/-5 * * * *",
        "*/abc * * * *",
        "10-5 * * * *",
        "foo bar * * *",
    ],
)
def test_parse_cron_expression_rejects_invalid(bad_expr: str) -> None:
    with pytest.raises(ValueError):
        parse_cron_expression(bad_expr)


def test_compute_next_run_at_once() -> None:
    # Future ISO-8601 with explicit offset
    after = datetime(2026, 1, 10, 12, 0, tzinfo=UTC).timestamp()
    target_iso = "2026-01-10T14:30:00+00:00"
    nxt = compute_next_run_at("once", target_iso, timezone_name="UTC", after_ts=after)
    assert nxt == pytest.approx(datetime(2026, 1, 10, 14, 30, tzinfo=UTC).timestamp())

    # Naive ISO-8601 interpreted in given timezone (EST = UTC-5 in Jan)
    nxt_ny = compute_next_run_at(
        "once", "2026-01-10T10:00:00", timezone_name="America/New_York", after_ts=after
    )
    assert nxt_ny == pytest.approx(datetime(2026, 1, 10, 15, 0, tzinfo=UTC).timestamp())

    # Positive float epoch
    epoch_target = after + 600.0
    assert compute_next_run_at("once", str(epoch_target), after_ts=after) == pytest.approx(
        epoch_target
    )

    # Past or equal target returns None
    assert compute_next_run_at("once", "2026-01-10T12:00:00+00:00", after_ts=after) is None
    assert compute_next_run_at("once", "2026-01-10T11:00:00+00:00", after_ts=after) is None

    # Invalid specs raise ValueError
    for bad in ("not-a-date", "-100", "0", "nan", "inf"):
        with pytest.raises(ValueError):
            compute_next_run_at("once", bad, after_ts=after)


def test_compute_next_run_at_interval() -> None:
    after = 1_700_000_000.0
    assert compute_next_run_at("interval", "60", after_ts=after) == pytest.approx(after + 60)
    assert compute_next_run_at("interval", "3600", after_ts=after) == pytest.approx(after + 3600)
    assert compute_next_run_at("interval", "31536000", after_ts=after) == pytest.approx(
        after + 31_536_000
    )

    for bad in ("59", "0", "-60", "31536001", "60.5", "abc"):
        with pytest.raises(ValueError):
            compute_next_run_at("interval", bad, after_ts=after)


def test_compute_next_run_at_cron_sunday_and_dst() -> None:
    # 2026-01-10 is Saturday; 2026-01-11 is Sunday.
    sat = datetime(2026, 1, 10, 12, 0, tzinfo=UTC).timestamp()
    expected_sun = datetime(2026, 1, 11, 9, 30, tzinfo=UTC).timestamp()
    assert compute_next_run_at("cron", "30 9 * * 0", after_ts=sat) == pytest.approx(expected_sun)
    assert compute_next_run_at("cron", "30 9 * * 7", after_ts=sat) == pytest.approx(expected_sun)

    # Exact match at after_ts must advance to the next occurrence strictly > after_ts
    exact = datetime(2026, 1, 10, 9, 30, tzinfo=UTC).timestamp()
    next_day = datetime(2026, 1, 11, 9, 30, tzinfo=UTC).timestamp()
    assert compute_next_run_at("cron", "30 9 * * *", after_ts=exact) == pytest.approx(next_day)

    # DST spring-forward in America/New_York: 2026-03-08 jumps from 02:00 EST to 03:00 EDT.
    # A job scheduled for 02:30 local time must not match a nonexistent wall time.
    before_dst = datetime(2026, 3, 8, 6, 0, tzinfo=UTC).timestamp()  # 01:00 EST
    nxt_dst = compute_next_run_at(
        "cron", "30 2 * * *", timezone_name="America/New_York", after_ts=before_dst
    )
    assert nxt_dst is not None
    assert nxt_dst > before_dst
    local_dt = datetime.fromtimestamp(nxt_dst, tz=ZoneInfo("America/New_York"))
    assert (local_dt.hour, local_dt.minute) == (2, 30)
    assert local_dt.day == 9  # Skipped nonexistent 2026-03-08 02:30


# =============================================================================
# ST-2: ScheduleStore & Pydantic Models
# =============================================================================


def test_schedule_store_wal_crud_cascade_and_recovery(tmp_path: Path) -> None:
    db_path = tmp_path / "chats.db"
    store = ScheduleStore(db_path)

    # Verify SQLite WAL mode
    with sqlite3.connect(db_path) as conn:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert str(mode).lower() == "wal"

    # Create task and verify defaults
    req = ScheduledTaskCreate(
        name="Morning Digest",
        prompt="Summarize cluster status.",
        trigger_kind="interval",
        trigger_spec="300",
    )
    task = store.create_task(req, next_run_at=1000.0)
    assert isinstance(task, ScheduledTaskRecord)
    assert task.capability_scope == "read_only"
    assert task.enabled is True
    assert task.run_count == 0
    assert task.next_run_at == pytest.approx(1000.0)
    assert task.owner == "local"
    assert len(store.list_tasks()) == 1
    assert store.get_task(task.id) is not None

    # list_due_tasks respects timestamp and enabled flag
    assert store.list_due_tasks(999.0) == []
    assert [t.id for t in store.list_due_tasks(1000.0)] == [task.id]

    # update_task without vs with update_next_run
    updated = store.update_task(task.id, ScheduledTaskUpdate(name="Renamed", enabled=False))
    assert updated is not None
    assert updated.name == "Renamed"
    assert updated.enabled is False
    assert updated.next_run_at == pytest.approx(1000.0)
    assert store.list_due_tasks(2000.0) == []

    updated2 = store.update_task(
        task.id,
        ScheduledTaskUpdate(enabled=True, trigger_spec="600"),
        next_run_at=1500.0,
        update_next_run=True,
    )
    assert updated2 is not None
    assert updated2.next_run_at == pytest.approx(1500.0)

    # Runs lifecycle + has_active_run
    assert store.has_active_run(task.id) is False
    r1 = store.create_run(task.id, status="running", started_at=1500.0)
    assert isinstance(r1, ScheduledTaskRunRecord)
    assert store.has_active_run(task.id) is True

    # recover_interrupted_runs marks running rows failed with specific message
    recovered = store.recover_interrupted_runs()
    assert recovered == 1
    assert store.has_active_run(task.id) is False
    runs_after_recover = store.list_runs(task.id)
    assert runs_after_recover[0].status == "failed"
    assert "interrupted by router restart" in (runs_after_recover[0].error or "")

    # Subsequent finish_run + mark_task_executed
    r2 = store.create_run(task.id, status="queued", started_at=1600.0)
    assert store.has_active_run(task.id) is True
    finished = store.finish_run(
        r2.id,
        status="succeeded",
        conversation_id="conv-1",
        node_id="gpu-1",
        model="qwen-32b",
        summary="All good",
        duration_ms=42,
    )
    assert finished is not None and finished.status == "succeeded"
    assert store.has_active_run(task.id) is False

    # Already-finished run untouched by recovery
    assert store.recover_interrupted_runs() == 0

    # limit honored on list_runs
    assert len(store.list_runs(task.id, limit=1)) == 1
    assert len(store.list_runs(task.id, limit=10)) == 2

    marked = store.mark_task_executed(task.id, ran_at=1600.0, next_run_at=2200.0, disable=False)
    assert marked is not None
    assert marked.run_count == 1
    assert marked.last_run_at == pytest.approx(1600.0)
    assert marked.next_run_at == pytest.approx(2200.0)

    # Cascade delete removes runs
    assert store.delete_task(task.id) is True
    assert store.delete_task(task.id) is False
    assert store.get_task(task.id) is None
    assert store.list_runs(task.id) == []


# =============================================================================
# ST-3: ScheduleRunner
# =============================================================================


def test_runner_executes_unattended_read_only_and_advances_schedule(tmp_path: Path) -> None:
    srv, engine_url, recorded_bodies = _start_loopback_llm([(200, "Cluster healthy.")])
    try:

        async def _run() -> None:
            cluster = _build_cluster(tmp_path, engine_url)
            cluster._proxy_client = httpx.AsyncClient()
            try:
                schedule_store, chat_store, runner = _build_runner(tmp_path, cluster)
                task = schedule_store.create_task(
                    ScheduledTaskCreate(
                        name="Health Check",
                        prompt="Report status.",
                        trigger_kind="interval",
                        trigger_spec="300",
                    ),
                    next_run_at=1000.0,
                )

                # Not due yet
                assert await runner.tick_once(now_ts=999.0) == []
                assert recorded_bodies == []

                # Due now
                run_ids = await runner.tick_once(now_ts=1000.0)
                assert len(run_ids) == 1
                assert len(recorded_bodies) == 1

                runs = schedule_store.list_runs(task.id)
                assert len(runs) == 1
                run = runs[0]
                assert run.status == "succeeded"
                assert run.conversation_id != ""
                assert run.node_id == "gpu-1"
                assert "Cluster healthy" in run.summary
                assert run.duration_ms is not None and run.duration_ms >= 0

                # Verify conversation enforces unattended read-only posture
                conv = chat_store.get_conversation(run.conversation_id)
                assert conv is not None
                assert conv.agent_mode == "plan"
                assert conv.auto_approve is False

                # Task advanced next_run_at and incremented run_count
                updated = schedule_store.get_task(task.id)
                assert updated is not None
                assert updated.enabled is True
                assert updated.run_count == 1
                assert updated.next_run_at is not None and updated.next_run_at > 1000.0
            finally:
                await cluster._proxy_client.aclose()

        asyncio.run(_run())
    finally:
        srv.shutdown()
        srv.server_close()


def test_runner_auto_disables_once_and_max_runs(tmp_path: Path) -> None:
    srv, engine_url, _ = _start_loopback_llm([(200, "Once done."), (200, "Max done.")])
    try:

        async def _run() -> None:
            cluster = _build_cluster(tmp_path, engine_url)
            cluster._proxy_client = httpx.AsyncClient()
            try:
                schedule_store, _, runner = _build_runner(tmp_path, cluster)
                once_task = schedule_store.create_task(
                    ScheduledTaskCreate(
                        name="One-Shot",
                        prompt="Run once.",
                        trigger_kind="once",
                        trigger_spec="2030-01-01T00:00:00+00:00",
                    ),
                    next_run_at=1000.0,
                )
                max_task = schedule_store.create_task(
                    ScheduledTaskCreate(
                        name="Max-1",
                        prompt="Run max once.",
                        trigger_kind="interval",
                        trigger_spec="60",
                        max_runs=1,
                    ),
                    next_run_at=1000.0,
                )

                await runner.tick_once(now_ts=1000.0)

                once_after = schedule_store.get_task(once_task.id)
                assert once_after is not None
                assert once_after.enabled is False
                assert once_after.next_run_at is None

                max_after = schedule_store.get_task(max_task.id)
                assert max_after is not None
                assert max_after.enabled is False
                assert max_after.run_count == 1
            finally:
                await cluster._proxy_client.aclose()

        asyncio.run(_run())
    finally:
        srv.shutdown()
        srv.server_close()


def test_runner_overlap_gaming_and_idle_gpu_policies(tmp_path: Path) -> None:
    srv, engine_url, recorded_bodies = _start_loopback_llm([])
    try:

        async def _run() -> None:
            cluster = _build_cluster(tmp_path, engine_url, gaming_active=False)
            cluster._proxy_client = httpx.AsyncClient()
            try:
                schedule_store, _, runner = _build_runner(tmp_path, cluster)

                # 1. Overlap policy
                overlap_task = schedule_store.create_task(
                    ScheduledTaskCreate(
                        name="Overlap Test",
                        prompt="Should skip.",
                        trigger_kind="interval",
                        trigger_spec="60",
                    ),
                    next_run_at=1000.0,
                )
                schedule_store.create_run(overlap_task.id, status="running", started_at=995.0)
                await runner.tick_once(now_ts=1000.0)
                assert recorded_bodies == []
                overlap_statuses = [r.status for r in schedule_store.list_runs(overlap_task.id)]
                assert "skipped_overlap" in overlap_statuses

                # Disable overlap task so subsequent ticks isolate gaming/idle checks
                schedule_store.update_task(overlap_task.id, ScheduledTaskUpdate(enabled=False))

                # 2. Gaming-Mode deferral
                cluster.nodes["gpu-1"].yield_until_ts = 2000.0
                gaming_task = schedule_store.create_task(
                    ScheduledTaskCreate(
                        name="Gaming Defer",
                        prompt="Defer during gaming.",
                        trigger_kind="interval",
                        trigger_spec="60",
                        defer_during_gaming=True,
                    ),
                    next_run_at=1000.0,
                )
                await runner.tick_once(now_ts=1000.0)
                assert recorded_bodies == []
                g_runs = schedule_store.list_runs(gaming_task.id)
                assert len(g_runs) == 1 and g_runs[0].status == "deferred_gaming"
                g_task_after = schedule_store.get_task(gaming_task.id)
                assert g_task_after is not None and g_task_after.next_run_at == pytest.approx(
                    1000.0
                )

                # Rate-limit check: immediate repeat tick must not spam extra deferred rows
                await runner.tick_once(now_ts=1005.0)
                assert len(schedule_store.list_runs(gaming_task.id)) == 1

                # Disable gaming task for idle-GPU check
                schedule_store.update_task(gaming_task.id, ScheduledTaskUpdate(enabled=False))
                cluster.nodes["gpu-1"].yield_until_ts = 0.0

                # 3. Idle-GPU deferral
                cluster.active_model_slots[("gpu-1", "qwen-32b")] = 1
                idle_task = schedule_store.create_task(
                    ScheduledTaskCreate(
                        name="Idle GPU Only",
                        prompt="Wait for idle GPU.",
                        trigger_kind="interval",
                        trigger_spec="60",
                        idle_gpu_only=True,
                    ),
                    next_run_at=1000.0,
                )
                await runner.tick_once(now_ts=1000.0)
                assert recorded_bodies == []
                idle_after = schedule_store.get_task(idle_task.id)
                assert idle_after is not None and idle_after.run_count == 0
                assert idle_after.next_run_at == pytest.approx(1000.0)
            finally:
                await cluster._proxy_client.aclose()

        asyncio.run(_run())
    finally:
        srv.shutdown()
        srv.server_close()


def test_runner_failure_capture_and_trigger_now_missing_key(tmp_path: Path) -> None:
    srv, engine_url, _ = _start_loopback_llm([(500, "Upstream boom")])
    try:

        async def _run() -> None:
            cluster = _build_cluster(tmp_path, engine_url)
            cluster._proxy_client = httpx.AsyncClient()
            try:
                schedule_store, _, runner = _build_runner(tmp_path, cluster)
                with pytest.raises(KeyError):
                    await runner.trigger_now("missing-id")

                task = schedule_store.create_task(
                    ScheduledTaskCreate(
                        name="Failing Task",
                        prompt="Trigger upstream 500.",
                        trigger_kind="interval",
                        trigger_spec="300",
                    ),
                    next_run_at=99999.0,
                )
                run = await runner.trigger_now(task.id)
                assert run.status == "failed"
                assert run.error
            finally:
                await cluster._proxy_client.aclose()

        asyncio.run(_run())
    finally:
        srv.shutdown()
        srv.server_close()


# =============================================================================
# ST-4: schedule_api.py
# =============================================================================


def test_schedule_api_full_lifecycle_and_validation(tmp_path: Path) -> None:
    srv, engine_url, _ = _start_loopback_llm([(200, "Manual run completed.")])
    try:
        cluster = _build_cluster(tmp_path, engine_url)
        schedule_store, _, runner = _build_runner(tmp_path, cluster)

        @asynccontextmanager
        async def _lifespan(_app: FastAPI):
            cluster._proxy_client = httpx.AsyncClient()
            try:
                yield
            finally:
                await cluster._proxy_client.aclose()

        app = FastAPI(lifespan=_lifespan)
        app.include_router(build_schedule_router(schedule_store, runner, cluster))

        with TestClient(app) as tc:
            assert tc.get("/api/schedules").json() == []

            # Invalid specs rejected with 400 or 422
            for bad_payload in (
                {
                    "name": "Bad Cron",
                    "prompt": "x",
                    "trigger_kind": "cron",
                    "trigger_spec": "bad cron",
                },
                {
                    "name": "Too Fast",
                    "prompt": "x",
                    "trigger_kind": "interval",
                    "trigger_spec": "30",
                },
                {
                    "name": "Bad TZ",
                    "prompt": "x",
                    "trigger_kind": "cron",
                    "trigger_spec": "0 * * * *",
                    "timezone": "Mars/Olympus",
                },
            ):
                bad_res = tc.post("/api/schedules", json=bad_payload)
                assert bad_res.status_code in (400, 422), bad_res.text

            # Valid create
            create_res = tc.post(
                "/api/schedules",
                json={
                    "name": "API Task",
                    "prompt": "Check nodes.",
                    "trigger_kind": "cron",
                    "trigger_spec": "*/15 * * * *",
                    "timezone": "UTC",
                },
            )
            assert create_res.status_code in (200, 201), create_res.text
            created = create_res.json()
            task_id = created["id"]
            assert created["capability_scope"] == "read_only"
            assert created["next_run_at"] is not None

            listed = tc.get("/api/schedules").json()
            assert [x["id"] for x in listed] == [task_id]

            # Update
            patch_res = tc.patch(
                f"/api/schedules/{task_id}",
                json={"name": "API Task Updated", "trigger_spec": "0 * * * *"},
            )
            assert patch_res.status_code == 200, patch_res.text
            assert patch_res.json()["name"] == "API Task Updated"

            # Missing ID 404s
            assert tc.patch("/api/schedules/missing", json={"name": "x"}).status_code == 404
            assert tc.delete("/api/schedules/missing").status_code == 404
            assert tc.post("/api/schedules/missing/run-now").status_code == 404
            assert tc.get("/api/schedules/missing/runs").status_code == 404

            # Manual run-now + runs listing
            run_res = tc.post(f"/api/schedules/{task_id}/run-now")
            assert run_res.status_code == 200, run_res.text
            run_data = run_res.json()
            assert run_data["status"] == "succeeded"
            assert run_data["conversation_id"] != ""

            runs_res = tc.get(f"/api/schedules/{task_id}/runs")
            assert runs_res.status_code == 200
            runs = runs_res.json()
            assert len(runs) == 1 and runs[0]["id"] == run_data["id"]

            # Delete cascades
            del_res = tc.delete(f"/api/schedules/{task_id}")
            assert del_res.status_code == 200
            assert tc.get("/api/schedules").json() == []
            assert tc.get(f"/api/schedules/{task_id}/runs").status_code == 404
    finally:
        srv.shutdown()
        srv.server_close()
