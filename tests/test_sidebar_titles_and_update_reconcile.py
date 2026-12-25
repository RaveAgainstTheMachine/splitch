"""Spec-first acceptance tests for compact chat titles and cluster update reconciliation."""

from __future__ import annotations

import json
import threading
from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.router import app as router_app
from backend.router.app import reconcile_cluster_update_job
from backend.router.chat_api import ChatStore, build_chat_router, make_short_chat_title
from backend.router.config import SplitchConfig
from backend.router.telemetry import ClusterState
from backend.shared.models import (
    ClusterUpdateJob,
    LoadedModel,
    NodeStatus,
    NodeTelemetry,
    NodeUpdateRunResult,
)
from backend.version import __version__ as CURRENT_VERSION


def _assert_word_boundary_truncation(result: str, cleaned_full: str, max_len: int = 38) -> None:
    assert len(result) <= max_len
    assert result.endswith("…")
    body = result[:-1]
    assert body
    assert not body.endswith(" ")
    assert cleaned_full.startswith(body)
    assert len(body) == len(cleaned_full) or cleaned_full[len(body)] == " "


# ── Spec 1: Compact Word-Boundary Chat Titles ────────────────────────────────


def test_make_short_chat_title_short_prompt_unchanged() -> None:
    assert make_short_chat_title("Fix Mac tray icon") == "Fix Mac tray icon"


def test_make_short_chat_title_strips_markdown_collapses_ws_and_word_boundary() -> None:
    prompt = "\n\n###   Fix   the   excessively long chat title in sidebar right now please\nline 2"
    cleaned_first_line = "Fix the excessively long chat title in sidebar right now please"

    title = make_short_chat_title(prompt)
    assert not title.startswith("#")
    assert "  " not in title
    assert "line 2" not in title
    _assert_word_boundary_truncation(title, cleaned_first_line, max_len=38)

    # Leading list and blockquote markers on first non-empty line
    assert make_short_chat_title("\n-   Audit   router   logs") == "Audit router logs"
    assert make_short_chat_title("*   Check   worker   heartbeat") == "Check worker heartbeat"
    assert make_short_chat_title(">   Inspect   tray   status") == "Inspect tray status"

    # Custom max_len respects word boundary
    custom = make_short_chat_title("Alpha Bravo Charlie Delta", max_len=14)
    _assert_word_boundary_truncation(custom, "Alpha Bravo Charlie Delta", max_len=14)


def test_make_short_chat_title_single_long_token_hard_cuts() -> None:
    token = "a" * 60
    title = make_short_chat_title(token)
    assert len(title) <= 38
    assert title.endswith("…")
    assert len(title) > 1
    assert token.startswith(title[:-1])


def test_make_short_chat_title_blank_or_markers_only_returns_default() -> None:
    for raw in ("", "   \n\t\n  ", "###   ", "-   ", "*  ", ">   "):
        assert make_short_chat_title(raw) == "New Chat"


def test_chat_send_auto_titles_persisted_conversation(tmp_path: Path) -> None:
    class _LoopbackEngineHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            if length > 0:
                self.rfile.read(length)
            sse_chunk = (
                f"data: {json.dumps({'choices': [{'delta': {'content': 'Done.'}}]})}\n\n"
                "data: [DONE]\n\n"
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(sse_chunk)))
            self.end_headers()
            self.wfile.write(sse_chunk)

        def log_message(self, format: str, *args: object) -> None:
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _LoopbackEngineHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        host, port = srv.server_address
        engine_url = f"http://{host}:{port}"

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
                context_length=32768,
                models=[LoadedModel(id="qwen-32b", status="loaded")],
            ),
        )

        @asynccontextmanager
        async def _lifespan(_app: FastAPI):
            cluster._proxy_client = httpx.AsyncClient()
            try:
                yield
            finally:
                await cluster._proxy_client.aclose()

        app = FastAPI(lifespan=_lifespan)
        app.include_router(build_chat_router(cluster, tmp_path, tmp_path / "skills"))

        long_prompt = (
            "\n\n###   Fix   the   excessively long chat title in sidebar right now please\nline 2"
        )
        cleaned_first_line = "Fix the excessively long chat title in sidebar right now please"

        with TestClient(app) as tc:
            conv = tc.post(
                "/api/chat/conversations",
                json={
                    "title": "New Chat",
                    "model": "qwen-32b",
                    "tools_enabled": False,
                    "web_search_enabled": False,
                },
            ).json()
            conv_id = conv["id"]

            send_resp = tc.post(
                f"/api/chat/conversations/{conv_id}/send",
                json={"content": long_prompt},
            )
            assert send_resp.status_code == 200
            assert "event: done" in send_resp.text

            listed = tc.get("/api/chat/conversations").json()
            match = next(c for c in listed if c["id"] == conv_id)
            _assert_word_boundary_truncation(match["title"], cleaned_first_line, max_len=38)

        persisted = ChatStore(tmp_path / "chats.db").get_conversation(conv_id)
        assert persisted is not None
        _assert_word_boundary_truncation(persisted.title, cleaned_first_line, max_len=38)
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)


# ── Spec 2: Cluster Update Status Reconciliation ─────────────────────────────


def _make_worker_node(
    node_id: str,
    *,
    online: bool = True,
    timestamp: float = 100.0,
    version: str = CURRENT_VERSION,
    with_telemetry: bool = True,
) -> NodeStatus:
    telemetry = (
        NodeTelemetry(
            node_id=node_id,
            role="gpu",
            platform="linux",
            timestamp=timestamp,
            online=online,
            version=version,
        )
        if with_telemetry
        else None
    )
    return NodeStatus(
        node_id=node_id,
        display_name=node_id.upper(),
        role="gpu",
        agent_url=f"http://{node_id}.local:8081",
        engine_url=f"http://{node_id}.local:18081",
        online=online,
        telemetry=telemetry,
    )


def test_reconcile_cluster_update_job_transitions_synced_or_fresh_workers() -> None:
    # (a) Fresh post-restart heartbeat after job.started_at transitions worker -> "done"
    job_fresh = ClusterUpdateJob(
        id="job-a",
        action="update",
        status="restarting",
        started_at=1000.0,
        router_restarting=True,
        nodes=[
            NodeUpdateRunResult(
                node_id="pc-1",
                display_name="PC 1",
                status="restarting",
                ok=True,
                updated=True,
            ),
            NodeUpdateRunResult(
                node_id="router",
                display_name="Router",
                status="restarting",
                ok=True,
                updated=True,
            ),
        ],
    )
    nodes_a: dict[str, NodeStatus] = {
        "pc-1": _make_worker_node("pc-1", online=True, timestamp=1005.0, version="0.72.5"),
        "router": _make_worker_node("router", online=True, timestamp=1005.0, version="0.72.6"),
    }
    res_a = reconcile_cluster_update_job(job_fresh, nodes_a, router_version="0.72.6")
    by_id_a = {e.node_id: e for e in res_a.nodes}
    assert by_id_a["pc-1"].status == "done"
    assert by_id_a["router"].status == "restarting"

    # (b) Job already done + worker reporting matching router_version transitions -> "done"
    #     even if telemetry timestamp <= started_at
    job_done = ClusterUpdateJob(
        id="job-b",
        action="update",
        status="done",
        started_at=1000.0,
        nodes=[
            NodeUpdateRunResult(
                node_id="pc-2",
                display_name="PC 2",
                status="restarting",
                ok=True,
                updated=True,
            ),
        ],
    )
    nodes_b = {
        "pc-2": _make_worker_node(
            "pc-2", online=True, timestamp=950.0, version=CURRENT_VERSION
        ),
    }
    res_b = reconcile_cluster_update_job(job_done, nodes_b)
    assert res_b.nodes[0].status == "done"


def test_reconcile_cluster_update_job_guards_non_reconcilable_states() -> None:
    job = ClusterUpdateJob(
        id="job-guards",
        action="update",
        status="done",
        started_at=1000.0,
        nodes=[
            NodeUpdateRunResult(
                node_id="offline-node",
                display_name="Offline",
                status="restarting",
                ok=True,
                updated=True,
            ),
            NodeUpdateRunResult(
                node_id="no-telemetry",
                display_name="No Telemetry",
                status="restarting",
                ok=True,
                updated=True,
            ),
            NodeUpdateRunResult(
                node_id="missing-node",
                display_name="Missing",
                status="restarting",
                ok=True,
                updated=True,
            ),
            NodeUpdateRunResult(
                node_id="not-ok",
                display_name="Not OK",
                status="restarting",
                ok=False,
                updated=True,
            ),
            NodeUpdateRunResult(
                node_id="failed-node",
                display_name="Failed",
                status="failed",
                ok=False,
            ),
            NodeUpdateRunResult(
                node_id="rolled-back-node",
                display_name="Rolled Back",
                status="rolled_back",
                ok=False,
                rolled_back=True,
            ),
            NodeUpdateRunResult(
                node_id="stale-version",
                display_name="Stale",
                status="restarting",
                ok=True,
                updated=True,
            ),
        ],
    )
    nodes: dict[str, NodeStatus] = {
        "offline-node": _make_worker_node(
            "offline-node", online=False, timestamp=1050.0, version="0.72.6"
        ),
        "no-telemetry": _make_worker_node(
            "no-telemetry", online=True, with_telemetry=False
        ),
        "not-ok": _make_worker_node(
            "not-ok", online=True, timestamp=1050.0, version="0.72.6"
        ),
        "failed-node": _make_worker_node(
            "failed-node", online=True, timestamp=1050.0, version="0.72.6"
        ),
        "rolled-back-node": _make_worker_node(
            "rolled-back-node", online=True, timestamp=1050.0, version="0.72.6"
        ),
        "stale-version": _make_worker_node(
            "stale-version", online=True, timestamp=1000.0, version="0.72.5"
        ),
    }
    res = reconcile_cluster_update_job(job, nodes, router_version="0.72.6")
    statuses = {e.node_id: e.status for e in res.nodes}
    assert statuses["offline-node"] == "restarting"
    assert statuses["no-telemetry"] == "restarting"
    assert statuses["missing-node"] == "restarting"
    assert statuses["not-ok"] == "restarting"
    assert statuses["failed-node"] == "failed"
    assert statuses["rolled-back-node"] == "rolled_back"
    assert statuses["stale-version"] == "restarting"

    # When job.status != "done" and timestamp <= started_at, matching version alone does not flip
    job_restarting = ClusterUpdateJob(
        id="job-still-restarting",
        action="update",
        status="restarting",
        started_at=1000.0,
        nodes=[
            NodeUpdateRunResult(
                node_id="same-ver-old-ts",
                display_name="Same Ver Old TS",
                status="restarting",
                ok=True,
                updated=True,
            ),
        ],
    )
    res_still = reconcile_cluster_update_job(
        job_restarting,
        {"same-ver-old-ts": _make_worker_node("same-ver-old-ts", timestamp=999.0, version="0.72.6")},
        router_version="0.72.6",
    )
    assert res_still.nodes[0].status == "restarting"


def test_get_cluster_update_status_reconciles_restarting_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(router_app, "API_KEY", "")
    old_job = router_app._cluster_update_job
    old_nodes = dict(router_app.cluster.nodes)
    try:
        router_app.cluster.nodes.clear()
        router_app.cluster.nodes["pc-worker"] = _make_worker_node(
            "pc-worker", online=True, timestamp=2005.0, version=CURRENT_VERSION
        )
        router_app.cluster.nodes["offline-worker"] = _make_worker_node(
            "offline-worker", online=False, timestamp=2005.0, version=CURRENT_VERSION
        )
        router_app._cluster_update_job = ClusterUpdateJob(
            id="job-endpoint",
            action="update",
            status="restarting",
            started_at=2000.0,
            router_restarting=True,
            nodes=[
                NodeUpdateRunResult(
                    node_id="pc-worker",
                    display_name="PC Worker",
                    status="restarting",
                    ok=True,
                    updated=True,
                ),
                NodeUpdateRunResult(
                    node_id="offline-worker",
                    display_name="Offline Worker",
                    status="restarting",
                    ok=True,
                    updated=True,
                ),
                NodeUpdateRunResult(
                    node_id="router",
                    display_name="Router",
                    status="restarting",
                    ok=True,
                    updated=True,
                ),
            ],
        )

        tc = TestClient(router_app.app)
        resp = tc.get("/api/system/update-cluster/status")
        assert resp.status_code == 200
        payload = resp.json()
        by_id: dict[str, dict[str, Any]] = {n["node_id"]: n for n in payload["nodes"]}
        assert by_id["pc-worker"]["status"] == "done"
        assert by_id["offline-worker"]["status"] == "restarting"
        assert by_id["router"]["status"] == "restarting"
    finally:
        router_app._cluster_update_job = old_job
        router_app.cluster.nodes.clear()
        router_app.cluster.nodes.update(old_nodes)
