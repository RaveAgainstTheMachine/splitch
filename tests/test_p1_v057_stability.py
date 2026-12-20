"""Independent verification tests for Splitch v0.57.0 (P1 Stability, Aliases & Agent Lifecycle)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.agent import main as agent_mod
from backend.router.auto_aliases import (
    inventory_signature,
    recompute_auto_aliases,
    score_candidate,
)
from backend.router.config import NodeConfig, RouterSettings, SplitchConfig
from backend.router.models_api import build_models_router
from backend.router.telemetry import ClusterState
from backend.shared.models import (
    AliasConfig,
    LoadedModel,
    NodeStatus,
    NodeTelemetry,
    TraceEntry,
)
from backend.shared.tasks import default_supervisor
from backend.shared.updater import _restart_detached_agent

StreamWriter = asyncio.StreamWriter
HttpHandler = Callable[[str, str, dict[str, Any], StreamWriter], Awaitable[None]]


async def _start_loopback_http(handler: HttpHandler) -> tuple[asyncio.AbstractServer, str]:
    async def _on_conn(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw_head = await reader.readuntil(b"\r\n\r\n")
            head_lines = raw_head.decode("latin-1").split("\r\n")
            method, path, _ = head_lines[0].split(" ", 2)
            content_length = 0
            for ln in head_lines[1:]:
                if ":" in ln:
                    k, v = ln.split(":", 1)
                    if k.strip().lower() == "content-length":
                        content_length = int(v.strip())
            raw_body = await reader.readexactly(content_length) if content_length > 0 else b""
            body = json.loads(raw_body.decode("utf-8")) if raw_body else {}
            await handler(method, path, body, writer)
        except (asyncio.IncompleteReadError, ConnectionResetError, ValueError):
            pass
        finally:
            if not writer.is_closing():
                writer.close()
                with contextlib.suppress(OSError):
                    await writer.wait_closed()

    server = await asyncio.start_server(_on_conn, "127.0.0.1", 0)
    host, port = server.sockets[0].getsockname()[:2]
    return server, f"http://{host}:{port}"


async def _write_json(writer: StreamWriter, status: int, payload: dict[str, Any]) -> None:
    raw = json.dumps(payload).encode("utf-8")
    reason = "OK" if status == 200 else "Internal Server Error"
    header = (
        f"HTTP/1.1 {status} {reason}\r\n"
        f"Content-Type: application/json\r\n"
        f"Content-Length: {len(raw)}\r\n"
        f"Connection: close\r\n\r\n"
    ).encode("latin-1")
    writer.write(header + raw)
    await writer.drain()


async def _drain_bg_tasks() -> None:
    for _ in range(5):
        pending = [t for t in list(default_supervisor._tasks) if not t.done()]
        if not pending:
            break
        await asyncio.gather(*pending, return_exceptions=True)


def _make_node(
    node_id: str,
    *,
    role: str = "gpu",
    vram_total_mb: float = 24576.0,
    models: list[LoadedModel] | None = None,
    online: bool = True,
) -> NodeStatus:
    return NodeStatus(
        node_id=node_id,
        display_name=node_id.upper(),
        role=role,  # type: ignore[arg-type]
        agent_url=f"http://{node_id}:9001",
        engine_url=f"http://{node_id}:8080",
        online=online,
        latency_ms=5.0,
        telemetry=NodeTelemetry(
            node_id=node_id,
            platform="linux" if role == "gpu" else "darwin",
            timestamp=time.time(),
            vram_total_mb=vram_total_mb,
            vram_used_mb=4096.0,
            vram_free_mb=max(0.0, vram_total_mb - 4096.0),
            engine_healthy=True,
            models=models or [],
        ),
    )


# ── 1. Node health hysteresis (ClusterState._poll_single) ────────────────────


async def test_node_health_hysteresis_http_and_connection_errors(tmp_path: Path) -> None:
    server_state: dict[str, Any] = {"mode": "ok"}

    async def _handler(
        method: str, path: str, _body: dict[str, Any], writer: StreamWriter
    ) -> None:
        if method == "GET" and path == "/metrics":
            if server_state["mode"] == "ok":
                telemetry = NodeTelemetry(
                    node_id="n1",
                    role="gpu",
                    platform="linux",
                    timestamp=time.time(),
                    engine="llama-server",
                    engine_healthy=True,
                    storage_mounted=True,
                )
                await _write_json(writer, 200, telemetry.model_dump(mode="json"))
                return
            await _write_json(writer, 500, {"error": "injected failure"})
            return
        await _write_json(writer, 404, {"error": "not found"})

    server, base_url = await _start_loopback_http(_handler)
    cfg = SplitchConfig(
        router=RouterSettings(),  # defaults: offline=3, online=2
        nodes=[
            NodeConfig(
                id="n1",
                display_name="Node 1",
                role="gpu",
                agent_url=base_url,
                engine_url=base_url,
            )
        ],
    )
    cluster = ClusterState(cfg, data_dir=tmp_path)
    cluster._poll_client = httpx.AsyncClient(timeout=2.0)

    try:
        node = cluster.nodes["n1"]
        assert cluster.config.router.health_offline_threshold == 3
        assert cluster.config.router.health_online_threshold == 2
        assert node.online is False
        assert node.ever_online is False

        # First poll success brings cold-start node online immediately.
        await cluster._poll_single(node)
        await _drain_bg_tasks()
        assert node.online is True
        assert node.ever_online is True
        assert node.poll_failures == 0
        assert node.poll_successes == 1
        events = await cluster.trace_store.recent_events(limit=50)
        assert [e.kind for e in events] == ["node_online"]

        # 2 consecutive 500 failures keep node.online == True (threshold is 3).
        server_state["mode"] = "err"
        await cluster._poll_single(node)
        await _drain_bg_tasks()
        assert node.online is True
        assert node.poll_failures == 1

        await cluster._poll_single(node)
        await _drain_bg_tasks()
        assert node.online is True
        assert node.poll_failures == 2
        events = await cluster.trace_store.recent_events(limit=50)
        assert [e.kind for e in events] == ["node_online"]

        # 3rd failure flips node.online == False and emits node_offline.
        await cluster._poll_single(node)
        await _drain_bg_tasks()
        assert node.online is False
        assert node.poll_failures == 3
        assert node.busy_reason == "n1_offline"
        events = await cluster.trace_store.recent_events(limit=50)
        assert [e.kind for e in events] == ["node_offline", "node_online"]

        # 1 success while offline keeps node.online == False (online threshold is 2).
        server_state["mode"] = "ok"
        await cluster._poll_single(node)
        await _drain_bg_tasks()
        assert node.online is False
        assert node.poll_successes == 1
        assert node.poll_failures == 0
        events = await cluster.trace_store.recent_events(limit=50)
        assert [e.kind for e in events] == ["node_offline", "node_online"]

        # 2nd consecutive success flips node.online == True and emits node_online.
        await cluster._poll_single(node)
        await _drain_bg_tasks()
        assert node.online is True
        assert node.poll_successes == 2
        events = await cluster.trace_store.recent_events(limit=50)
        assert [e.kind for e in events] == ["node_online", "node_offline", "node_online"]

        # Real connection errors after shutting down the server follow the same 3-strike hysteresis.
        server.close()
        await server.wait_closed()
        await cluster._poll_single(node)
        await cluster._poll_single(node)
        assert node.online is True
        assert node.poll_failures == 2

        await cluster._poll_single(node)
        await _drain_bg_tasks()
        assert node.online is False
        assert node.poll_failures == 3
        events = await cluster.trace_store.recent_events(limit=50)
        assert events[0].kind == "node_offline"
    finally:
        await cluster._poll_client.aclose()
        server.close()
        with contextlib.suppress(OSError):
            await server.wait_closed()


# ── 2. Stale loading watchdog & load-time profiling (backend/agent/main.py) ─


async def test_stale_loading_watchdog_and_load_time_profiling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine_state: dict[str, Any] = {
        "status": "loading",
        "unload_calls": [],
    }

    async def _handler(
        method: str, path: str, body: dict[str, Any], writer: StreamWriter
    ) -> None:
        if method == "GET" and path == "/models":
            await _write_json(
                writer,
                200,
                {"data": [{"id": "qwen3-8b.gguf", "status": engine_state["status"]}]},
            )
            return
        if method == "POST" and path == "/models/unload":
            engine_state["unload_calls"].append(body)
            await _write_json(writer, 200, {"ok": True})
            return
        await _write_json(writer, 404, {"error": "not found"})

    server, engine_url = await _start_loopback_http(_handler)
    monkeypatch.setattr(agent_mod, "ENGINE_URL", engine_url)
    monkeypatch.setattr(agent_mod, "MEDIA_URL", engine_url)
    monkeypatch.setattr(agent_mod, "STRATA_URL", engine_url)
    monkeypatch.setattr(agent_mod, "STORAGE_PATH", str(tmp_path))
    monkeypatch.setenv("SPLITCH_STALE_LOADING_TIMEOUT_S", "0.05")

    st = agent_mod.AgentState()
    st.client = httpx.AsyncClient(timeout=httpx.Timeout(2.0, connect=0.5))

    try:
        # Poll 1: records loading_since_ts, not yet stalled.
        await st.poll_once()
        m1 = st.snapshot.models[0]
        assert m1.status == "loading"
        assert m1.loading_since_ts is not None
        assert m1.loading_stalled is False
        assert len(engine_state["unload_calls"]) == 0

        # Wait past 0.05s threshold -> poll 2 marks loading_stalled and fires 1 unload.
        await asyncio.sleep(0.06)
        await st.poll_once()
        m2 = st.snapshot.models[0]
        assert m2.loading_stalled is True
        assert len(engine_state["unload_calls"]) == 1
        assert engine_state["unload_calls"][0] == {"model": "qwen3-8b.gguf"}

        # Poll 3 within 120s cooldown stays stalled but does NOT fire a duplicate unload.
        await st.poll_once()
        m3 = st.snapshot.models[0]
        assert m3.loading_stalled is True
        assert len(engine_state["unload_calls"]) == 1

        # Transition loading -> loaded records cold load timing.
        engine_state["status"] = "loaded"
        await st.poll_once()
        m4 = st.snapshot.models[0]
        assert m4.status == "loaded"
        assert m4.loading_since_ts is None
        assert m4.loading_stalled is False
        assert m4.last_load_ms is not None and m4.last_load_ms >= 0.0
        assert m4.last_load_kind == "cold"

        # Second loading -> loaded records warm load timing.
        engine_state["status"] = "loading"
        await st.poll_once()
        assert st.snapshot.models[0].loading_since_ts is not None

        engine_state["status"] = "loaded"
        await st.poll_once()
        m6 = st.snapshot.models[0]
        assert m6.last_load_ms is not None and m6.last_load_ms >= 0.0
        assert m6.last_load_kind == "warm"
    finally:
        await st.client.aclose()
        server.close()
        await server.wait_closed()


async def test_post_models_load_returns_cold_then_warm_timing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loaded_models: set[str] = set()

    async def _handler(
        method: str, path: str, body: dict[str, Any], writer: StreamWriter
    ) -> None:
        if method == "GET" and path == "/models":
            status = "loaded" if "load-probe.gguf" in loaded_models else "unloaded"
            await _write_json(
                writer,
                200,
                {"data": [{"id": "load-probe.gguf", "status": status}]},
            )
            return
        if method == "POST" and path == "/models/load":
            loaded_models.add(str(body.get("model", "")))
            await _write_json(writer, 200, {"ok": True})
            return
        await _write_json(writer, 404, {"error": "not found"})

    server, engine_url = await _start_loopback_http(_handler)
    st = agent_mod.state
    saved_seen = set(st._seen_loaded_models)
    saved_stats = dict(st._model_load_stats)
    saved_since = dict(st._model_loading_since)
    saved_prev = dict(st._model_prev_status)
    saved_unload_ts = dict(st._model_stalled_unload_ts)
    saved_snapshot = st.snapshot.model_copy(deep=True)
    saved_client = st.client

    st._seen_loaded_models.clear()
    st._model_load_stats.clear()
    st._model_loading_since.clear()
    st._model_prev_status.clear()
    st._model_stalled_unload_ts.clear()
    st.snapshot = st.snapshot.model_copy(update={"engine": "llama-server"})
    st.client = httpx.AsyncClient(timeout=5.0)

    monkeypatch.setattr(agent_mod, "AGENT_TOKEN", "")
    monkeypatch.setattr(agent_mod, "ROUTER_PUBLIC_KEY", None)
    monkeypatch.setattr(agent_mod, "ENGINE_URL", engine_url)
    monkeypatch.setattr(agent_mod, "MEDIA_URL", engine_url)
    monkeypatch.setattr(agent_mod, "STRATA_URL", engine_url)
    monkeypatch.setattr(agent_mod, "STORAGE_PATH", str(tmp_path))

    try:
        transport = httpx.ASGITransport(app=agent_mod.app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8090"
        ) as client:
            r1 = await client.post("/models/load", json={"model": "load-probe.gguf"})
            assert r1.status_code == 200
            d1 = r1.json()
            assert d1["ok"] is True
            assert isinstance(d1["load_ms"], float) and d1["load_ms"] >= 0.0
            assert d1["load_kind"] == "cold"

            r2 = await client.post("/models/load", json={"model": "load-probe.gguf"})
            assert r2.status_code == 200
            d2 = r2.json()
            assert d2["ok"] is True
            assert isinstance(d2["load_ms"], float) and d2["load_ms"] >= 0.0
            assert d2["load_kind"] == "warm"
            await _drain_bg_tasks()
    finally:
        await st.client.aclose()
        st.client = saved_client
        st._seen_loaded_models = saved_seen
        st._model_load_stats = saved_stats
        st._model_loading_since = saved_since
        st._model_prev_status = saved_prev
        st._model_stalled_unload_ts = saved_unload_ts
        st.snapshot = saved_snapshot
        server.close()
        await server.wait_closed()


# ── 3. Alias churn elimination & deleted alias tombstones ────────────────────


async def test_cosmetic_perf_drift_does_not_rewrite_aliases_or_emit_event(
    tmp_path: Path,
) -> None:
    nodes = {
        "n1": _make_node(
            "n1",
            models=[LoadedModel(id="Qwen3-8B-Q4_K_M.gguf", status="loaded", params_b=8.0)],
        )
    }
    aliases: dict[str, AliasConfig] = {}

    changed1, updated1 = recompute_auto_aliases(
        nodes,
        aliases,
        perf_stats={("n1", "Qwen3-8B-Q4_K_M.gguf"): {"sample_count": 10.0, "median_tps": 42.0}},
    )
    assert changed1 is True
    assert "fast" in updated1
    assert "42tok/s" in (aliases["fast"].auto_reason or "")

    # Cosmetic perf change with identical winning route returns (False, []) and updates in place.
    changed2, updated2 = recompute_auto_aliases(
        nodes,
        aliases,
        perf_stats={("n1", "Qwen3-8B-Q4_K_M.gguf"): {"sample_count": 10.0, "median_tps": 67.0}},
    )
    assert changed2 is False
    assert updated2 == []
    assert "67tok/s" in (aliases["fast"].auto_reason or "")

    # End-to-end ClusterState.sync_auto_aliases does not rewrite aliases.json or emit event.
    data_dir = tmp_path / "router_data"
    cfg = SplitchConfig(
        nodes=[
            NodeConfig(
                id="n1",
                display_name="Node 1",
                role="gpu",
                agent_url="http://127.0.0.1:19991",
                engine_url="http://127.0.0.1:19992",
            )
        ]
    )
    cluster = ClusterState(cfg, data_dir=data_dir)
    cluster.nodes["n1"] = nodes["n1"]

    for idx in range(5):
        await cluster.trace_store.append_trace(
            TraceEntry(
                id=f"t1-{idx}",
                timestamp=time.time(),
                endpoint="/v1/chat/completions",
                requested_model="fast",
                resolved_alias="fast",
                resolved_node="n1",
                resolved_model="Qwen3-8B-Q4_K_M.gguf",
                status_code=200,
                duration_ms=250.0,
                ttft_ms=100.0,
                tokens_per_sec=40.0,
            )
        )

    first_updated = await cluster.sync_auto_aliases(force=True)
    await _drain_bg_tasks()
    assert "fast" in first_updated
    aliases_file = data_dir / "aliases.json"
    assert aliases_file.is_file()
    initial_bytes = aliases_file.read_bytes()
    initial_mtime = aliases_file.stat().st_mtime_ns
    events_before = await cluster.trace_store.recent_events(limit=50)
    auto_events_before = [e for e in events_before if e.kind == "auto_aliases_updated"]
    assert len(auto_events_before) == 1

    # Add traces with higher TPS -> same winning route -> perf_stale recompute must not rewrite/emit.
    for idx in range(5):
        await cluster.trace_store.append_trace(
            TraceEntry(
                id=f"t2-{idx}",
                timestamp=time.time(),
                endpoint="/v1/chat/completions",
                requested_model="fast",
                resolved_alias="fast",
                resolved_node="n1",
                resolved_model="Qwen3-8B-Q4_K_M.gguf",
                status_code=200,
                duration_ms=180.0,
                ttft_ms=90.0,
                tokens_per_sec=85.0,
            )
        )
    cluster._last_auto_alias_perf_ts = 0.0
    cluster._last_auto_alias_recompute_ts = 0.0

    await asyncio.sleep(0.02)
    second_updated = await cluster.sync_auto_aliases(force=False)
    await _drain_bg_tasks()
    assert second_updated == []
    assert aliases_file.stat().st_mtime_ns == initial_mtime
    assert aliases_file.read_bytes() == initial_bytes
    events_after = await cluster.trace_store.recent_events(limit=50)
    auto_events_after = [e for e in events_after if e.kind == "auto_aliases_updated"]
    assert len(auto_events_after) == 1


def test_inventory_signature_ignores_loading_vs_unloaded_flicker() -> None:
    n_unloaded = {
        "n1": _make_node(
            "n1",
            models=[LoadedModel(id="m.gguf", status="unloaded", capabilities=["chat"])],
        )
    }
    n_loading = {
        "n1": _make_node(
            "n1",
            models=[LoadedModel(id="m.gguf", status="loading", capabilities=["chat"])],
        )
    }
    n_loaded = {
        "n1": _make_node(
            "n1",
            models=[LoadedModel(id="m.gguf", status="loaded", capabilities=["chat"])],
        )
    }
    assert inventory_signature(n_unloaded) == inventory_signature(n_loading)
    assert inventory_signature(n_unloaded) != inventory_signature(n_loaded)


def test_score_candidate_smooth_sample_ramp() -> None:
    model = LoadedModel(id="Qwen3-8B-Q4_K_M.gguf", status="loaded", params_b=8.0, quant="Q4_K_M")
    node = _make_node("n1", models=[model])

    s_none, _ = score_candidate("fast", node, model, perf_stats=None)
    s_two, _ = score_candidate(
        "fast",
        node,
        model,
        perf_stats={("n1", model.id): {"sample_count": 2.0, "median_tps": 90.0, "ttft_p50_ms": 100.0}},
    )
    s_three, _ = score_candidate(
        "fast",
        node,
        model,
        perf_stats={("n1", model.id): {"sample_count": 3.0, "median_tps": 90.0, "ttft_p50_ms": 100.0}},
    )
    s_eight, _ = score_candidate(
        "fast",
        node,
        model,
        perf_stats={("n1", model.id): {"sample_count": 8.0, "median_tps": 90.0, "ttft_p50_ms": 100.0}},
    )
    s_twenty, _ = score_candidate(
        "fast",
        node,
        model,
        perf_stats={("n1", model.id): {"sample_count": 20.0, "median_tps": 90.0, "ttft_p50_ms": 100.0}},
    )

    assert s_two == pytest.approx(s_none)
    assert s_three > s_two
    assert s_three < s_eight
    assert s_eight == pytest.approx(s_twenty)


def test_deleted_alias_tombstones_persist_across_recompute_and_restart(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "router_data"

    def _build_app() -> tuple[ClusterState, FastAPI]:
        cfg = SplitchConfig(
            nodes=[
                NodeConfig(
                    id="n1",
                    display_name="Node 1",
                    role="gpu",
                    agent_url="http://127.0.0.1:19991",
                    engine_url="http://127.0.0.1:19992",
                )
            ]
        )
        cluster = ClusterState(cfg, data_dir=data_dir)
        cluster.nodes["n1"] = _make_node(
            "n1",
            models=[
                LoadedModel(
                    id="Qwen3-8B-Q4_K_M.gguf",
                    status="loaded",
                    params_b=8.0,
                    capabilities=["chat"],
                ),
                LoadedModel(
                    id="nomic-embed-text-v1.5.Q8_0.gguf",
                    status="loaded",
                    capabilities=["embed"],
                    model_kind="embed",
                ),
            ],
        )
        app = FastAPI()
        app.include_router(build_models_router(cluster, data_dir))
        return cluster, app

    cluster1, app1 = _build_app()
    with TestClient(app1, base_url="http://127.0.0.1:8080") as tc1:
        r_rec = tc1.post("/api/aliases/recompute")
        assert r_rec.status_code == 200
        assert "fast" in {a["alias"] for a in r_rec.json()["aliases"]}

        # DELETE creates deleted_aliases.json tombstone.
        r_del = tc1.delete("/api/aliases/fast")
        assert r_del.status_code == 200
        tomb_file = data_dir / "deleted_aliases.json"
        assert tomb_file.is_file()
        assert json.loads(tomb_file.read_text(encoding="utf-8")) == ["fast"]
        assert "fast" in cluster1.deleted_aliases
        assert "fast" not in {a["alias"] for a in tc1.get("/api/aliases").json()}

        # Recompute does NOT resurrect deleted alias.
        r_rec2 = tc1.post("/api/aliases/recompute")
        assert r_rec2.status_code == 200
        assert "fast" not in {a["alias"] for a in r_rec2.json()["aliases"]}

    # Fresh build_models_router with the same data_dir respects tombstone.
    cluster2, app2 = _build_app()
    with TestClient(app2, base_url="http://127.0.0.1:8080") as tc2:
        assert "fast" in cluster2.deleted_aliases
        assert "fast" not in {a["alias"] for a in tc2.get("/api/aliases").json()}
        r_rec3 = tc2.post("/api/aliases/recompute")
        assert r_rec3.status_code == 200
        assert "fast" not in {a["alias"] for a in r_rec3.json()["aliases"]}

        # PUT /api/aliases/fast clears the tombstone.
        r_put = tc2.put(
            "/api/aliases/fast",
            json={
                "alias": "fast",
                "task_kind": "chat",
                "primary_node": "n1",
                "primary_model": "Qwen3-8B-Q4_K_M.gguf",
            },
        )
        assert r_put.status_code == 200
        assert "fast" not in cluster2.deleted_aliases
        assert json.loads((data_dir / "deleted_aliases.json").read_text(encoding="utf-8")) == []

        # Delete again, then restore-defaults clears tombstone and restores auto alias.
        assert tc2.delete("/api/aliases/fast").status_code == 200
        assert "fast" in cluster2.deleted_aliases
        r_rest = tc2.post("/api/aliases/restore-defaults")
        assert r_rest.status_code == 200
        body_rest = r_rest.json()
        assert body_rest["ok"] is True
        assert "fast" in body_rest["restored"]
        assert "fast" in body_rest["updated"]
        assert "fast" in {a["alias"] for a in body_rest["aliases"]}
        assert "fast" not in cluster2.deleted_aliases
        assert json.loads((data_dir / "deleted_aliases.json").read_text(encoding="utf-8")) == []


# ── 4. Detached splitch-agent restart on update (backend/shared/updater.py) ─


def test_restart_detached_agent_terminates_old_and_spawns_new(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))

    old_proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    marker_file = tmp_path / "new_agent_ran.txt"
    pid_file = tmp_path / "agent.pid"
    launch_file = tmp_path / "agent_launch.json"

    try:
        pid_file.write_text(str(old_proc.pid), encoding="utf-8")
        launch_file.write_text(
            json.dumps(
                {
                    "argv": [
                        sys.executable,
                        "-c",
                        (
                            "from pathlib import Path; "
                            f"Path({str(marker_file)!r}).write_text('restarted', encoding='utf-8')"
                        ),
                    ],
                    "cwd": str(tmp_path),
                }
            ),
            encoding="utf-8",
        )

        ok = _restart_detached_agent()
        assert ok is True

        # Reap and confirm old process was terminated.
        old_rc = old_proc.wait(timeout=5.0)
        assert old_rc is not None

        # Confirm new process ran and updated agent.pid.
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not marker_file.is_file():
            time.sleep(0.05)
        assert marker_file.is_file()
        assert marker_file.read_text(encoding="utf-8") == "restarted"

        new_pid = int(pid_file.read_text(encoding="utf-8").strip())
        assert new_pid > 0
        assert new_pid != old_proc.pid
    finally:
        if old_proc.poll() is None:
            old_proc.kill()
            old_proc.wait(timeout=3.0)
