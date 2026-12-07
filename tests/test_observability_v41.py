"""Independent verification tests for Splitch v0.41.1 observability, metrics, and trace store."""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.router import app as router_mod
from backend.router.config import RouterSettings, SplitchConfig
from backend.router.telemetry import ClusterState
from backend.router.trace_store import TraceStore
from backend.shared.models import (
    ClusterEvent,
    LoadedModel,
    NodeStatus,
    NodeTelemetry,
    TraceEntry,
)


@pytest.mark.asyncio
async def test_trace_store_durability_and_summary_math(tmp_path: Path) -> None:
    db_path = tmp_path / "traces.db"
    store = TraceStore(db_path)
    now = time.time()

    entries = [
        TraceEntry(
            id="tr-1",
            timestamp=now - 40.0,
            endpoint="/v1/chat/completions",
            requested_model="chat-smart",
            resolved_node="pc",
            resolved_model="qwen-32b",
            status_code=200,
            stream=True,
            ttft_ms=10.0,
            duration_ms=200.0,
            prompt_tokens=50,
            completion_tokens=40,
            tokens_per_sec=20.0,
            attempts=1,
            est_vram_mb=8192.0,
            route_latency_ms=1.2,
        ),
        TraceEntry(
            id="tr-2",
            timestamp=now - 30.0,
            endpoint="/v1/chat/completions",
            requested_model="chat-smart",
            resolved_node="mac",
            resolved_model="qwen-32b",
            fallback_reason="pc:gaming_mode",
            status_code=200,
            stream=True,
            ttft_ms=20.0,
            duration_ms=300.0,
            prompt_tokens=100,
            completion_tokens=50,
            tokens_per_sec=30.0,
            attempts=2,
            est_vram_mb=8192.0,
            route_latency_ms=2.4,
            skip_reasons={"pc": "gaming_mode"},
        ),
        TraceEntry(
            id="tr-3",
            timestamp=now - 20.0,
            endpoint="/v1/messages",
            requested_model="fast",
            resolved_node="mac",
            resolved_model="llama-8b",
            status_code=200,
            stream=False,
            ttft_ms=30.0,
            duration_ms=150.0,
            prompt_tokens=20,
            completion_tokens=10,
            tokens_per_sec=40.0,
            attempts=1,
            est_vram_mb=4096.0,
            route_latency_ms=0.8,
        ),
        TraceEntry(
            id="tr-4",
            timestamp=now - 10.0,
            endpoint="/v1/chat/completions",
            requested_model="fast",
            resolved_node="pc",
            resolved_model="llama-8b",
            status_code=503,
            stream=False,
            ttft_ms=100.0,
            duration_ms=500.0,
            prompt_tokens=30,
            completion_tokens=0,
            tokens_per_sec=None,
            attempts=1,
            error="upstream_timeout",
        ),
    ]
    for entry in entries:
        await store.append_trace(entry)

    event = ClusterEvent(
        id="ev-1",
        timestamp=now - 5.0,
        kind="gaming_yield",
        node_id="pc",
        detail="non_llm=6000MB util=85%",
    )
    await store.append_event(event)

    # Re-instantiate TraceStore on the same SQLite WAL database to prove durability across restarts.
    reopened = TraceStore(db_path)
    recent = await reopened.recent_traces(limit=10)
    assert [r.id for r in recent] == ["tr-4", "tr-3", "tr-2", "tr-1"]
    failover_row = next(r for r in recent if r.id == "tr-2")
    assert failover_row.skip_reasons == {"pc": "gaming_mode"}
    assert failover_row.attempts == 2
    assert failover_row.prompt_tokens == 100
    assert failover_row.completion_tokens == 50
    assert failover_row.est_vram_mb == 8192.0
    assert failover_row.route_latency_ms == 2.4

    summary = await reopened.summarize(3600)
    assert summary.window_s == 3600
    assert summary.total_requests == 4
    assert summary.error_count == 1
    assert summary.error_rate == 0.25
    assert summary.failover_count == 1
    assert summary.failover_rate == 0.25
    assert summary.ttft_p50_ms == 25.0
    assert summary.ttft_p95_ms == 89.5
    assert summary.avg_tps == 30.0
    assert summary.total_prompt_tokens == 200
    assert summary.total_completion_tokens == 100

    assert summary.by_node == {
        "pc": {"requests": 2, "errors": 1, "tokens": 40, "avg_tps": 20.0},
        "mac": {"requests": 2, "errors": 0, "tokens": 60, "avg_tps": 35.0},
    }
    assert summary.by_model == {
        "qwen-32b": {"requests": 2, "errors": 0, "tokens": 90, "avg_tps": 25.0},
        "llama-8b": {"requests": 2, "errors": 1, "tokens": 10, "avg_tps": 40.0},
    }
    assert len(summary.recent_events) == 1
    assert summary.recent_events[0].id == "ev-1"
    assert summary.recent_events[0].kind == "gaming_yield"
    assert summary.recent_events[0].node_id == "pc"


def test_snapshot_exposes_live_reserved_vram_and_slots(tmp_path: Path) -> None:
    cfg = SplitchConfig(router=RouterSettings(state_file=str(tmp_path / "control.json")))
    cluster = ClusterState(cfg, data_dir=tmp_path)
    node = NodeStatus(
        node_id="gpu-1",
        display_name="GPU 1",
        role="gpu",
        agent_url="http://127.0.0.1:19001",
        engine_url="http://127.0.0.1:19002",
        online=True,
        telemetry=NodeTelemetry(
            node_id="gpu-1",
            role="gpu",
            platform="linux",
            timestamp=time.time(),
            vram_total_mb=16384.0,
            vram_free_mb=12288.0,
            storage_mounted=True,
            engine="llama-server",
            engine_healthy=True,
            models=[LoadedModel(id="qwen-32b", status="unloaded")],
        ),
    )
    cluster.nodes["gpu-1"] = node

    lease = cluster.acquire_gpu_lease(node, "qwen-32b", est_vram_mb=8192.0)
    snap_busy = cluster.build_snapshot()
    busy_node = next(n for n in snap_busy.nodes if n.node_id == "gpu-1")
    assert busy_node.reserved_vram_mb > 0
    assert busy_node.reserved_vram_mb == 8192.0
    assert busy_node.active_model_slots == {"qwen-32b": 1}

    lease.release()
    snap_idle = cluster.build_snapshot()
    idle_node = next(n for n in snap_idle.nodes if n.node_id == "gpu-1")
    assert idle_node.reserved_vram_mb == 0.0
    assert idle_node.active_model_slots == {}


def test_metrics_endpoint_prometheus_format_and_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(router_mod, "API_KEY", "")
    monkeypatch.setattr(router_mod, "API_KEY_HASH", "")

    cluster = router_mod.cluster
    old_nodes = dict(cluster.nodes)
    old_requests = dict(cluster.metric_requests)
    old_reserved = dict(cluster.reserved_vram_mb)
    old_slots = dict(cluster.active_model_slots)

    cluster.nodes["obs-node"] = NodeStatus(
        node_id="obs-node",
        display_name="Obs Node",
        role="gpu",
        agent_url="http://127.0.0.1:19011",
        engine_url="http://127.0.0.1:19012",
        online=True,
        telemetry=NodeTelemetry(
            node_id="obs-node",
            role="gpu",
            platform="linux",
            timestamp=time.time(),
            vram_total_mb=16384.0,
            vram_used_mb=2048.0,
            vram_free_mb=14336.0,
            gpu_util_percent=25.0,
        ),
    )
    cluster.reserved_vram_mb[("obs-node", "qwen-32b")] = 4096.0
    cluster.metric_requests[("obs-node", "qwen-32b", "/v1/chat/completions", 200)] = 3

    try:
        client = TestClient(router_mod.app)
        resp = client.get("/metrics")
        assert resp.status_code == 200
        assert "text/plain" in resp.headers.get("content-type", "")
        text = resp.text
        assert "splitch_node_online" in text
        assert "splitch_gpu_vram_used_bytes" in text
        assert "splitch_reserved_vram_bytes" in text
        assert "splitch_requests_total" in text

        monkeypatch.setattr(router_mod, "API_KEY", "test-secret")
        unauth = client.get("/metrics")
        assert unauth.status_code == 401

        authed = client.get("/metrics", headers={"Authorization": "Bearer test-secret"})
        assert authed.status_code == 200
        assert "splitch_node_online" in authed.text
    finally:
        cluster.nodes.clear()
        cluster.nodes.update(old_nodes)
        cluster.metric_requests.clear()
        cluster.metric_requests.update(old_requests)
        cluster.reserved_vram_mb.clear()
        cluster.reserved_vram_mb.update(old_reserved)
        cluster.active_model_slots.clear()
        cluster.active_model_slots.update(old_slots)


def test_traces_summary_endpoint_returns_valid_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(router_mod, "API_KEY", "")
    monkeypatch.setattr(router_mod, "API_KEY_HASH", "")

    client = TestClient(router_mod.app)
    resp = client.get("/api/traces/summary?window=1h")
    assert resp.status_code == 200
    body = resp.json()
    assert body["window_s"] == 3600
    for key in (
        "total_requests",
        "error_count",
        "error_rate",
        "failover_count",
        "failover_rate",
        "total_completion_tokens",
        "total_prompt_tokens",
        "by_node",
        "by_model",
        "recent_events",
    ):
        assert key in body
    assert isinstance(body["total_requests"], int)
    assert isinstance(body["by_node"], dict)
    assert isinstance(body["by_model"], dict)
    assert isinstance(body["recent_events"], list)
