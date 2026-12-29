"""Unit tests for Splitch Agent Chat store, API, opt-in tool security, and sandboxed tools."""

from __future__ import annotations

import asyncio
import json
import threading
from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from backend.agent import main as agent_main
from backend.router.chat_api import ChatStore, build_chat_router
from backend.router.config import SplitchConfig
from backend.router.telemetry import ClusterState
from backend.router.web_search import _is_public_url, execute_web_search
from backend.shared.models import (
    AliasConfig,
    ChatMessageRecord,
    ConversationCreate,
    LoadedModel,
    NodeStatus,
    NodeTelemetry,
    ToolExecRequest,
)


def test_chat_store_persistence_and_trim(tmp_path: Path) -> None:
    store = ChatStore(tmp_path / "chats.db")
    c = store.create_conversation(ConversationCreate(title="Test Chat", model="fast"))
    assert c.title == "Test Chat"
    assert len(store.list_conversations()) == 1

    cluster = ClusterState(SplitchConfig())
    app = FastAPI()
    app.include_router(build_chat_router(cluster, tmp_path, tmp_path / "skills"))
    tc = TestClient(app)

    r = tc.patch(
        f"/api/chat/conversations/{c.id}",
        json={"title": "Renamed", "auto_approve": True, "enabled_skills": ["demo"]},
    )
    assert r.status_code == 200
    assert r.json()["title"] == "Renamed"
    assert r.json()["auto_approve"] is True
    assert r.json()["enabled_skills"] == ["demo"]

    assert tc.delete(f"/api/chat/conversations/{c.id}").status_code == 200
    assert tc.get("/api/chat/conversations").json() == []
    trash = tc.get("/api/chat/trash").json()
    assert len(trash) == 1 and trash[0]["id"] == c.id and trash[0]["deleted_at"] is not None

    # Restore from trash
    restored = tc.post(f"/api/chat/conversations/{c.id}/restore")
    assert restored.status_code == 200 and restored.json()["deleted_at"] is None
    assert len(tc.get("/api/chat/conversations").json()) == 1
    assert tc.get("/api/chat/trash").json() == []

    # Move back to trash and permanently delete
    assert tc.delete(f"/api/chat/conversations/{c.id}").status_code == 200
    assert tc.delete(f"/api/chat/conversations/{c.id}/permanent").status_code == 200
    assert tc.get("/api/chat/trash").json() == []

    # Create two more, soft-delete both, and empty trash
    c2 = tc.post(
        "/api/chat/conversations",
        json={
            "title": "B",
            "tools_enabled": False,
            "web_search_enabled": True,
            "auto_compact": False,
        },
    ).json()
    assert c2["tools_enabled"] is False
    assert c2["web_search_enabled"] is True
    assert c2["auto_compact"] is False

    # Verify non-destructive compaction persistence + clear
    saved_c = store.save_compaction(c2["id"], "- User asked about Splitch", 100.0)
    assert saved_c is not None and saved_c.compacted_summary.startswith("- User")
    cleared_res = tc.delete(f"/api/chat/conversations/{c2['id']}/compact")
    assert cleared_res.status_code == 200
    assert cleared_res.json()["compacted_summary"] == ""
    assert cleared_res.json()["compacted_through_ts"] == 0.0

    # Manual compact on empty chat returns compacted=False cleanly
    noop_c = tc.post(f"/api/chat/conversations/{c2['id']}/compact")
    assert noop_c.status_code == 200 and noop_c.json()["compacted"] is False

    tc.delete(f"/api/chat/conversations/{c2['id']}")
    empty_res = tc.delete("/api/chat/trash")
    assert empty_res.status_code == 200 and empty_res.json()["deleted_count"] == 1
    assert tc.get("/api/chat/trash").json() == []

    # Bulk soft-delete, bulk restore, and bulk permanent delete
    bulk_ids = [
        tc.post("/api/chat/conversations", json={"title": f"Cat {i}"}).json()["id"]
        for i in range(4)
    ]
    bd = tc.post("/api/chat/conversations/bulk-delete", json={"ids": bulk_ids[:3]})
    assert bd.status_code == 200 and bd.json()["affected_count"] == 3
    assert [x["id"] for x in tc.get("/api/chat/conversations").json()] == [bulk_ids[3]]
    assert len(tc.get("/api/chat/trash").json()) == 3

    br = tc.post("/api/chat/conversations/bulk-restore", json={"ids": bulk_ids[:2]})
    assert br.status_code == 200 and br.json()["affected_count"] == 2
    assert len(tc.get("/api/chat/conversations").json()) == 3
    assert len(tc.get("/api/chat/trash").json()) == 1

    bp = tc.post(
        "/api/chat/conversations/bulk-permanent-delete",
        json={"ids": [bulk_ids[2], bulk_ids[3]]},
    )
    assert bp.status_code == 200 and bp.json()["affected_count"] == 2
    assert len(tc.get("/api/chat/conversations").json()) == 2
    assert tc.get("/api/chat/trash").json() == []

    # Pinning floats older chat to top while preserving updated_at; unpinning restores order
    ordered_before = tc.get("/api/chat/conversations").json()
    older_id, newer_id = ordered_before[1]["id"], ordered_before[0]["id"]
    older_ts = ordered_before[1]["updated_at"]

    pin_res = tc.patch(f"/api/chat/conversations/{older_id}", json={"pinned": True})
    assert pin_res.status_code == 200
    assert pin_res.json()["pinned"] is True
    assert pin_res.json()["updated_at"] == older_ts
    assert [x["id"] for x in tc.get("/api/chat/conversations").json()] == [older_id, newer_id]

    unpin_res = tc.patch(f"/api/chat/conversations/{older_id}", json={"pinned": False})
    assert unpin_res.status_code == 200 and unpin_res.json()["pinned"] is False
    assert [x["id"] for x in tc.get("/api/chat/conversations").json()] == [newer_id, older_id]

    # Global and per-workspace (project) Skills & MCP scope defaults
    sc0 = tc.get("/api/chat/scopes").json()
    assert sc0["global_scope"] == {"skills": [], "mcps": []}

    sc_glob = tc.put(
        "/api/chat/scopes/global",
        json={"skills": ["code-reviewer"], "mcps": ["graphify"]},
    ).json()
    assert sc_glob["global_scope"]["mcps"] == ["graphify"]

    sc_ws = tc.put(
        "/api/chat/scopes/workspace",
        json={"workspace": "/projects/splitch/", "skills": ["rust-perf"], "mcps": ["git"]},
    ).json()
    assert sc_ws["workspaces"]["projects/splitch"]["skills"] == ["rust-perf"]
    assert sc_ws["workspaces"]["projects/splitch"]["mcps"] == ["git"]

    # Clearing workspace scope removes the key cleanly
    sc_clear = tc.put(
        "/api/chat/scopes/workspace",
        json={"workspace": "projects/splitch", "skills": [], "mcps": []},
    ).json()
    assert "projects/splitch" not in sc_clear["workspaces"]


def test_web_fetch_ssrf_guard() -> None:
    assert _is_public_url("http://127.0.0.1:8080/health")[0] is False
    assert _is_public_url("http://localhost:8090/metrics")[0] is False
    assert _is_public_url("http://192.168.1.1/")[0] is False
    assert _is_public_url("file:///etc/passwd")[0] is False


def test_workspace_tools_opt_in_and_sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_main, "WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setattr(agent_main, "AGENT_TOKEN", "secret-node-tok")
    monkeypatch.setattr(agent_main, "ENABLE_TOOLS", False)

    tc = TestClient(agent_main.app)

    # Missing bearer token must be rejected
    assert tc.get("/metrics").status_code == 401
    # Health remains accessible
    assert tc.get("/health").status_code == 200
    # Tools disabled by default -> 403 even with valid token
    r_disabled = tc.post(
        "/tools/execute",
        headers={"Authorization": "Bearer secret-node-tok"},
        json={"tool": "list_dir", "arguments": {"path": "."}},
    )
    assert r_disabled.status_code == 403

    # Opt-in tools enabled
    monkeypatch.setattr(agent_main, "ENABLE_TOOLS", True)
    r_ok = tc.post(
        "/tools/execute",
        headers={"Authorization": "Bearer secret-node-tok"},
        json={"tool": "list_dir", "arguments": {"path": "."}},
    )
    assert r_ok.status_code == 200 and r_ok.json()["ok"] is True

    # Write + diff
    w1 = agent_main._exec_fs_tool(
        ToolExecRequest(tool="write_file", arguments={"path": "hello.py", "content": "print('v1')\n"})
    )
    assert w1.ok is True
    assert "+print('v1')" in (w1.diff or "")

    # Overwrite diff shows change cleanly
    w2 = agent_main._exec_fs_tool(
        ToolExecRequest(tool="write_file", arguments={"path": "hello.py", "content": "print('v2')\n"})
    )
    assert "-print('v1')" in (w2.diff or "")
    assert "+print('v2')" in (w2.diff or "")

    # Read + grep + list
    rd = agent_main._exec_fs_tool(ToolExecRequest(tool="read_file", arguments={"path": "hello.py"}))
    assert "1: print('v2')" in rd.output

    gr = agent_main._exec_fs_tool(ToolExecRequest(tool="grep_search", arguments={"query": "v2"}))
    assert "hello.py:1:" in gr.output

    ls = agent_main._exec_fs_tool(ToolExecRequest(tool="list_dir", arguments={"path": "."}))
    assert "hello.py" in ls.output

    # Workspace directory browser inside sandbox
    (tmp_path / "proj_a").mkdir()
    (tmp_path / "proj_b").mkdir()
    r_dirs = tc.get(
        "/workspace/dirs",
        headers={"Authorization": "Bearer secret-node-tok"},
    )
    assert r_dirs.status_code == 200
    assert r_dirs.json()["dirs"] == ["proj_a", "proj_b"]
    assert (
        tc.get(
            "/workspace/dirs?subpath=../../etc",
            headers={"Authorization": "Bearer secret-node-tok"},
        ).status_code
        == 403
    )

    # Path traversal must be blocked with 403
    with pytest.raises(HTTPException) as exc:
        agent_main._exec_fs_tool(
            ToolExecRequest(tool="read_file", arguments={"path": "../../etc/passwd"})
        )
    assert exc.value.status_code == 403


def _parse_sse_events(raw_text: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    cur_event = ""
    for line in raw_text.splitlines():
        if line.startswith("event: "):
            cur_event = line[7:].strip()
        elif line.startswith("data: "):
            events.append((cur_event, json.loads(line[6:])))
    return events


def _run_chat_send_against_loopback(
    tmp_path: Path,
    *,
    send_payload: dict[str, Any],
    upstream_outcomes: list[tuple[int, str]],
) -> tuple[list[dict[str, Any]], list[tuple[str, dict[str, Any]]], int]:
    """Start a real loopback HTTP server simulating llama-server and send a chat message."""
    recorded_bodies: list[dict[str, Any]] = []
    outcomes = list(upstream_outcomes)

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            recorded_bodies.append(json.loads(raw.decode("utf-8")))
            status, body_text = outcomes.pop(0) if outcomes else (500, "No more outcomes")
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
    try:
        host, port = srv.server_address
        engine_url = f"http://{host}:{port}"

        cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
        cluster.nodes["gpu-1"] = NodeStatus(
            node_id="gpu-1",
            display_name="GPU 1",
            role="gpu",
            agent_url="",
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
        with TestClient(app) as tc:
            conv = tc.post(
                "/api/chat/conversations",
                json={
                    "title": "Reasoning Test",
                    "model": "qwen-32b",
                    "tools_enabled": False,
                    "web_search_enabled": False,
                },
            ).json()
            resp = tc.post(
                f"/api/chat/conversations/{conv['id']}/send",
                json=send_payload,
            )
            return recorded_bodies, _parse_sse_events(resp.text), resp.status_code
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)


def test_chat_reasoning_effort_xhigh_accepted_and_forwarded(tmp_path: Path) -> None:
    bodies, events, status_code = _run_chat_send_against_loopback(
        tmp_path,
        send_payload={"content": "hi", "reasoning_effort": "xhigh"},
        upstream_outcomes=[(200, "ok-xhigh")],
    )
    assert status_code == 200
    assert len(bodies) == 1
    assert bodies[0]["reasoning_effort"] == "xhigh"
    assert ("token", {"text": "ok-xhigh"}) in events
    assert any(ev == "done" for ev, _ in events)


def test_chat_reasoning_effort_retry_high_to_xhigh(tmp_path: Path) -> None:
    err = (
        "Jinja Exception: Unexpected reasoning effort high. "
        "Supported types are xhigh (default), medium, and low."
    )
    bodies, events, status_code = _run_chat_send_against_loopback(
        tmp_path,
        send_payload={"content": "solve", "reasoning_effort": "high"},
        upstream_outcomes=[(500, err), (200, "retried-ok")],
    )
    assert status_code == 200
    assert len(bodies) == 2
    assert bodies[0]["reasoning_effort"] == "high"
    assert bodies[1]["reasoning_effort"] == "xhigh"
    assert ("token", {"text": "retried-ok"}) in events
    assert not any(ev == "error" for ev, _ in events)


def test_chat_reasoning_effort_retry_xhigh_to_high(tmp_path: Path) -> None:
    err = (
        "Jinja Exception: Unexpected reasoning effort xhigh. "
        "Supported types are high, medium, and low."
    )
    bodies, events, status_code = _run_chat_send_against_loopback(
        tmp_path,
        send_payload={"content": "solve", "reasoning_effort": "xhigh"},
        upstream_outcomes=[(400, err), (200, "retried-high")],
    )
    assert status_code == 200
    assert len(bodies) == 2
    assert bodies[0]["reasoning_effort"] == "xhigh"
    assert bodies[1]["reasoning_effort"] == "high"
    assert ("token", {"text": "retried-high"}) in events
    assert not any(ev == "error" for ev, _ in events)


def test_chat_reasoning_effort_retry_off_none_to_off(tmp_path: Path) -> None:
    err = (
        "Jinja Exception: Unexpected reasoning effort none. "
        "Supported types are off, low, medium, and high."
    )
    bodies, events, status_code = _run_chat_send_against_loopback(
        tmp_path,
        send_payload={"content": "solve", "reasoning_effort": "off"},
        upstream_outcomes=[(400, err), (200, "retried-off")],
    )
    assert status_code == 200
    assert len(bodies) == 2
    assert bodies[0]["reasoning_effort"] == "none"
    assert bodies[1]["reasoning_effort"] == "off"
    assert ("token", {"text": "retried-off"}) in events


def test_chat_reasoning_effort_strips_when_no_matching_replacement(tmp_path: Path) -> None:
    err = (
        "Jinja Exception: Unexpected reasoning effort medium. "
        "Supported types are minimal."
    )
    bodies, events, status_code = _run_chat_send_against_loopback(
        tmp_path,
        send_payload={"content": "solve", "reasoning_effort": "medium"},
        upstream_outcomes=[(500, err), (200, "stripped-ok")],
    )
    assert status_code == 200
    assert len(bodies) == 2
    assert bodies[0]["reasoning_effort"] == "medium"
    assert "reasoning_effort" not in bodies[1]
    assert ("token", {"text": "stripped-ok"}) in events
    assert not any(ev == "error" for ev, _ in events)


def test_chat_reasoning_effort_no_retry_on_unrelated_error(tmp_path: Path) -> None:
    bodies, events, status_code = _run_chat_send_against_loopback(
        tmp_path,
        send_payload={"content": "solve", "reasoning_effort": "high"},
        upstream_outcomes=[(500, "Out of memory"), (200, "should-not-reach")],
    )
    assert status_code == 200
    assert len(bodies) == 1
    assert bodies[0]["reasoning_effort"] == "high"
    assert ("error", {"message": "Upstream HTTP 500: Out of memory"}) in events
    assert not any(ev == "token" for ev, _ in events)


def test_chat_reasoning_effort_retries_at_most_once(tmp_path: Path) -> None:
    err = (
        "Jinja Exception: Unexpected reasoning effort high. "
        "Supported types are xhigh (default), medium, and low."
    )
    bodies, events, status_code = _run_chat_send_against_loopback(
        tmp_path,
        send_payload={"content": "solve", "reasoning_effort": "high"},
        upstream_outcomes=[(500, err), (500, "Still failing"), (200, "never")],
    )
    assert status_code == 200
    assert len(bodies) == 2
    assert ("error", {"message": "Upstream HTTP 500: Still failing"}) in events


def _run_agent_loop_against_loopback(
    tmp_path: Path,
    *,
    max_agent_steps: int,
    round_deltas: list[dict[str, Any]],
) -> tuple[list[tuple[str, dict[str, Any]]], list[dict[str, Any]]]:
    """Run a multi-round chat turn against a loopback HTTP server and return SSE events + stored messages."""
    deltas = list(round_deltas)

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            if length > 0:
                self.rfile.read(length)
            delta = deltas.pop(0) if deltas else {"content": "fallback"}
            sse_chunk = (
                f"data: {json.dumps({'choices': [{'delta': delta}]})}\n\n"
                "data: [DONE]\n\n"
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(sse_chunk)))
            self.end_headers()
            self.wfile.write(sse_chunk)

        def log_message(self, format: str, *args: object) -> None:
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        host, port = srv.server_address
        engine_url = f"http://{host}:{port}"

        cfg = SplitchConfig()
        cfg.router.max_agent_steps = max_agent_steps
        cluster = ClusterState(cfg, data_dir=tmp_path)
        cluster.nodes["gpu-1"] = NodeStatus(
            node_id="gpu-1",
            display_name="GPU 1",
            role="gpu",
            agent_url="",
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
        with TestClient(app) as tc:
            conv = tc.post(
                "/api/chat/conversations",
                json={
                    "title": "Max Rounds Test",
                    "model": "qwen-32b",
                    "tools_enabled": False,
                    "web_search_enabled": True,
                    "auto_approve": True,
                },
            ).json()
            resp = tc.post(
                f"/api/chat/conversations/{conv['id']}/send",
                json={"content": "test max rounds"},
            )
            assert resp.status_code == 200
            events = _parse_sse_events(resp.text)
            msgs_resp = tc.get(f"/api/chat/conversations/{conv['id']}/messages")
            assert msgs_resp.status_code == 200
            return events, msgs_resp.json()
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)


def test_chat_max_rounds_reached_emits_round_meta_and_persists_notice(tmp_path: Path) -> None:
    tool_delta_1 = {
        "tool_calls": [
            {
                "index": 0,
                "id": "call_r1",
                "type": "function",
                "function": {
                    "name": "web_fetch",
                    "arguments": '{"url": "http://127.0.0.1/blocked"}',
                },
            }
        ]
    }
    tool_delta_2 = {
        "tool_calls": [
            {
                "index": 0,
                "id": "call_r2",
                "type": "function",
                "function": {
                    "name": "web_fetch",
                    "arguments": '{"url": "http://127.0.0.1/blocked"}',
                },
            }
        ]
    }
    events, msgs = _run_agent_loop_against_loopback(
        tmp_path,
        max_agent_steps=2,
        round_deltas=[tool_delta_1, tool_delta_2],
    )

    meta_events = [data for ev, data in events if ev == "meta"]
    assert [(m["round"], m["max_rounds"]) for m in meta_events] == [(1, 2), (2, 2)]

    done_events = [data for ev, data in events if ev == "done"]
    assert len(done_events) == 1
    assert done_events[0]["max_rounds_reached"] is True
    assert done_events[0]["max_rounds"] == 2

    asst_msgs = [m for m in msgs if m["role"] == "assistant"]
    assert len(asst_msgs) == 2
    assert "max_rounds_reached" not in asst_msgs[0]["meta"]
    assert asst_msgs[1]["meta"]["max_rounds_reached"] is True
    assert asst_msgs[1]["meta"]["steps_used"] == 2
    assert asst_msgs[1]["meta"]["max_steps"] == 2


def test_chat_normal_turn_does_not_set_max_rounds_reached(tmp_path: Path) -> None:
    events, msgs = _run_agent_loop_against_loopback(
        tmp_path,
        max_agent_steps=2,
        round_deltas=[{"content": "hello world"}],
    )

    meta_events = [data for ev, data in events if ev == "meta"]
    assert [(m["round"], m["max_rounds"]) for m in meta_events] == [(1, 2)]

    done_events = [data for ev, data in events if ev == "done"]
    assert len(done_events) == 1
    assert "max_rounds_reached" not in done_events[0]

    asst_msgs = [m for m in msgs if m["role"] == "assistant"]
    assert len(asst_msgs) == 1
    assert "max_rounds_reached" not in asst_msgs[0]["meta"]
    assert "steps_used" not in asst_msgs[0]["meta"]
    assert "max_steps" not in asst_msgs[0]["meta"]


def test_chat_final_round_without_tool_calls_does_not_set_max_rounds_reached(
    tmp_path: Path,
) -> None:
    tool_delta_1 = {
        "tool_calls": [
            {
                "index": 0,
                "id": "call_r1",
                "type": "function",
                "function": {
                    "name": "web_fetch",
                    "arguments": '{"url": "http://127.0.0.1/blocked"}',
                },
            }
        ]
    }
    events, msgs = _run_agent_loop_against_loopback(
        tmp_path,
        max_agent_steps=2,
        round_deltas=[tool_delta_1, {"content": "done after tool"}],
    )

    meta_events = [data for ev, data in events if ev == "meta"]
    assert [(m["round"], m["max_rounds"]) for m in meta_events] == [(1, 2), (2, 2)]

    done_events = [data for ev, data in events if ev == "done"]
    assert len(done_events) == 1
    assert "max_rounds_reached" not in done_events[0]

    asst_msgs = [m for m in msgs if m["role"] == "assistant"]
    assert len(asst_msgs) == 2
    assert all("max_rounds_reached" not in m["meta"] for m in asst_msgs)


def _run_compaction_against_loopback(
    tmp_path: Path,
    *,
    gaming_mode: bool = False,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    """Run /compact against two real loopback servers (gpu-1=heavy, mac-1=fast)."""
    gpu_requests: list[dict[str, Any]] = []
    mac_requests: list[dict[str, Any]] = []

    def _make_handler(sink: list[dict[str, Any]], summary_text: str):
        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b"{}"
                sink.append(json.loads(raw.decode("utf-8")))
                payload = json.dumps(
                    {
                        "choices": [
                            {"message": {"role": "assistant", "content": summary_text}}
                        ]
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args: object) -> None:
                return

        return _Handler

    gpu_srv = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(gpu_requests, "- GPU summary"))
    mac_srv = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(mac_requests, "- Mac summary"))
    gpu_th = threading.Thread(target=gpu_srv.serve_forever, daemon=True)
    mac_th = threading.Thread(target=mac_srv.serve_forever, daemon=True)
    gpu_th.start()
    mac_th.start()
    try:
        gpu_url = f"http://{gpu_srv.server_address[0]}:{gpu_srv.server_address[1]}"
        mac_url = f"http://{mac_srv.server_address[0]}:{mac_srv.server_address[1]}"

        cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
        cluster.control.gaming_mode = gaming_mode
        cluster.nodes["gpu-1"] = NodeStatus(
            node_id="gpu-1",
            display_name="GPU 1",
            role="gpu",
            agent_url="",
            engine_url=gpu_url,
            online=True,
            yield_on_gaming=True,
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
        cluster.nodes["mac-1"] = NodeStatus(
            node_id="mac-1",
            display_name="Mac 1",
            role="unified",
            agent_url="",
            engine_url=mac_url,
            online=True,
            yield_on_gaming=False,
            telemetry=NodeTelemetry(
                node_id="mac-1",
                role="unified",
                platform="darwin",
                timestamp=1.0,
                online=True,
                engine="llama-server",
                engine_healthy=True,
                context_length=32768,
                models=[LoadedModel(id="qwen-7b", status="loaded")],
            ),
        )
        cluster.aliases["heavy"] = AliasConfig(
            alias="heavy",
            task_kind="code",
            primary_node="gpu-1",
            primary_model="qwen-32b",
        )
        cluster.aliases["fast"] = AliasConfig(
            alias="fast",
            task_kind="chat",
            primary_node="mac-1",
            primary_model="qwen-7b",
        )
        cluster.config.router.memory_auto_extract = False

        @asynccontextmanager
        async def _lifespan(_app: FastAPI):
            cluster._proxy_client = httpx.AsyncClient()
            try:
                yield
            finally:
                await cluster._proxy_client.aclose()

        app = FastAPI(lifespan=_lifespan)
        app.include_router(build_chat_router(cluster, tmp_path, tmp_path / "skills"))
        with TestClient(app) as tc:
            conv = tc.post(
                "/api/chat/conversations",
                json={"title": "Compaction Routing Test", "model": "fast"},
            ).json()
            store = ChatStore(tmp_path / "chats.db")
            for i in range(20):
                store.add_message(
                    ChatMessageRecord(
                        id=f"m_{i}",
                        conversation_id=conv["id"],
                        role="user" if i % 2 == 0 else "assistant",
                        content=f"msg{i}_" + ("x" * 2500),
                        created_at=float(1000 + i),
                    )
                )
            resp = tc.post(f"/api/chat/conversations/{conv['id']}/compact?keep_recent=4")
            assert resp.status_code == 200, resp.text
            return resp.json(), gpu_requests, mac_requests
    finally:
        gpu_srv.shutdown()
        gpu_srv.server_close()
        mac_srv.shutdown()
        mac_srv.server_close()
        gpu_th.join(timeout=2.0)
        mac_th.join(timeout=2.0)


def test_compaction_prefers_heavy_node_and_caps_payload(tmp_path: Path) -> None:
    body, gpu_reqs, mac_reqs = _run_compaction_against_loopback(tmp_path, gaming_mode=False)
    assert body["compacted"] is True
    assert body["summary"] == "- GPU summary"
    assert len(gpu_reqs) == 1
    assert len(mac_reqs) == 0

    req = gpu_reqs[0]
    assert req["model"] == "qwen-32b"
    assert req["max_tokens"] == 500
    assert req["chat_template_kwargs"] == {"enable_thinking": False}

    transcript = req["messages"][1]["content"]
    assert len(transcript) <= 14_000
    assert " ...[truncated]" in transcript
    for line in transcript.split("\n\n"):
        assert len(line) <= 1030


def test_compaction_falls_back_to_fast_when_gpu_gaming(tmp_path: Path) -> None:
    body, gpu_reqs, mac_reqs = _run_compaction_against_loopback(tmp_path, gaming_mode=True)
    assert body["compacted"] is True
    assert body["summary"] == "- Mac summary"
    assert len(gpu_reqs) == 0
    assert len(mac_reqs) == 1

    req = mac_reqs[0]
    assert req["model"] == "qwen-7b"
    assert req["max_tokens"] == 500
    assert req["chat_template_kwargs"] == {"enable_thinking": False}


def test_mcp_awareness_system_prompt_and_suggest_mcp_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _offline_get(self: Any, url: Any, *args: Any, **kwargs: Any) -> Any:
        raise httpx.ConnectError("registry unreachable in test")

    monkeypatch.setattr(httpx.AsyncClient, "get", _offline_get)

    captured_reqs: list[dict[str, Any]] = []
    round_deltas: list[dict[str, Any]] = [
        {
            "tool_calls": [
                {
                    "index": 0,
                    "id": "call_pg",
                    "type": "function",
                    "function": {
                        "name": "suggest_mcp",
                        "arguments": json.dumps(
                            {"query": "postgres", "reason": "Need SQL database"}
                        ),
                    },
                }
            ]
        },
        {
            "tool_calls": [
                {
                    "index": 0,
                    "id": "call_gh",
                    "type": "function",
                    "function": {
                        "name": "suggest_mcp",
                        "arguments": json.dumps(
                            {"query": "github", "reason": "Check GitHub issues"}
                        ),
                    },
                }
            ]
        },
        {"content": "Done."},
    ]

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            payload = json.loads(raw.decode("utf-8"))
            if self.path == "/mcp":
                rpc_resp = json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": payload.get("id", 2),
                        "result": {
                            "tools": [
                                {
                                    "name": "list_issues",
                                    "description": "List repo issues",
                                    "inputSchema": {"type": "object", "properties": {}},
                                }
                            ]
                        },
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(rpc_resp)))
                self.end_headers()
                self.wfile.write(rpc_resp)
                return

            captured_reqs.append(payload)
            delta = round_deltas.pop(0) if round_deltas else {"content": "fallback"}
            sse_chunk = (
                f"data: {json.dumps({'choices': [{'delta': delta}]})}\n\n"
                "data: [DONE]\n\n"
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(sse_chunk)))
            self.end_headers()
            self.wfile.write(sse_chunk)

        def log_message(self, format: str, *args: object) -> None:
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        host, port = srv.server_address
        engine_url = f"http://{host}:{port}"

        (tmp_path / "mcp_servers.json").write_text(
            json.dumps(
                [
                    {
                        "id": "github",
                        "name": "GitHub",
                        "description": "GitHub repositories and issues",
                        "transport": "http",
                        "url": f"{engine_url}/mcp",
                        "enabled": True,
                    },
                    {
                        "id": "postgres",
                        "name": "Postgres",
                        "description": "PostgreSQL database queries",
                        "transport": "stdio",
                        "enabled": False,
                    },
                ]
            ),
            encoding="utf-8",
        )

        cfg = SplitchConfig()
        cluster = ClusterState(cfg, data_dir=tmp_path)
        cluster.nodes["gpu-1"] = NodeStatus(
            node_id="gpu-1",
            display_name="GPU 1",
            role="gpu",
            agent_url="",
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
        with TestClient(app) as tc:
            conv = tc.post(
                "/api/chat/conversations",
                json={
                    "title": "MCP Awareness Test",
                    "model": "qwen-32b",
                    "tools_enabled": True,
                    "enabled_mcps": ["github"],
                    "auto_approve": True,
                },
            ).json()
            resp = tc.post(
                f"/api/chat/conversations/{conv['id']}/send",
                json={"content": "Query postgres and check github"},
            )
            assert resp.status_code == 200, resp.text
            events = _parse_sse_events(resp.text)

        assert len(captured_reqs) == 3
        first_req = captured_reqs[0]
        tool_names = [t["function"]["name"] for t in first_req.get("tools", [])]
        assert "suggest_mcp" in tool_names
        assert "mcp__github__list_issues" in tool_names

        sys_prompt = first_req["messages"][0]["content"]
        assert "Enabled MCP Servers" in sys_prompt
        assert "`github` (GitHub)" in sys_prompt
        assert "mcp__github__list_issues" in sys_prompt
        assert "Installed-but-Inactive MCP Servers" not in sys_prompt
        assert "`postgres` (Postgres)" not in sys_prompt
        assert "suggest_mcp(query, reason)" in sys_prompt

        tool_results = [
            json.loads(data["output"])
            for ev, data in events
            if ev == "tool_result" and data.get("name") == "suggest_mcp"
        ]
        assert len(tool_results) == 2

        pg_res, gh_res = tool_results
        assert pg_res["query"] == "postgres"
        assert pg_res["registry_matches"] == []
        assert len(pg_res["local_matches"]) == 1
        assert pg_res["local_matches"][0]["id"] == "postgres"
        assert pg_res["local_matches"][0]["enabled_in_chat"] is False
        assert pg_res["local_matches"][0]["server_enabled"] is False

        assert gh_res["query"] == "github"
        assert gh_res["registry_matches"] == []
        assert len(gh_res["local_matches"]) == 1
        assert gh_res["local_matches"][0]["id"] == "github"
        assert gh_res["local_matches"][0]["enabled_in_chat"] is True
        assert gh_res["local_matches"][0]["server_enabled"] is True
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)


def test_mcp_awareness_omits_suggest_mcp_when_tools_disabled(tmp_path: Path) -> None:
    captured_reqs: list[dict[str, Any]] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            captured_reqs.append(json.loads(raw.decode("utf-8")))
            sse_chunk = (
                f"data: {json.dumps({'choices': [{'delta': {'content': 'No tools.'}}]})}\n\n"
                "data: [DONE]\n\n"
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(sse_chunk)))
            self.end_headers()
            self.wfile.write(sse_chunk)

        def log_message(self, format: str, *args: object) -> None:
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        host, port = srv.server_address
        engine_url = f"http://{host}:{port}"
        (tmp_path / "mcp_servers.json").write_text(
            json.dumps(
                [
                    {
                        "id": "postgres",
                        "name": "Postgres",
                        "description": "PostgreSQL database queries",
                        "transport": "stdio",
                        "enabled": True,
                    }
                ]
            ),
            encoding="utf-8",
        )
        cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
        cluster.nodes["gpu-1"] = NodeStatus(
            node_id="gpu-1",
            display_name="GPU 1",
            role="gpu",
            agent_url="",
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
        with TestClient(app) as tc:
            conv = tc.post(
                "/api/chat/conversations",
                json={
                    "title": "No Tools Test",
                    "model": "qwen-32b",
                    "tools_enabled": False,
                },
            ).json()
            resp = tc.post(
                f"/api/chat/conversations/{conv['id']}/send",
                json={"content": "Hello"},
            )
            assert resp.status_code == 200, resp.text

        assert len(captured_reqs) == 1
        tool_names = [t["function"]["name"] for t in captured_reqs[0].get("tools", [])]
        assert "suggest_mcp" not in tool_names
        sys_prompt = captured_reqs[0]["messages"][0]["content"]
        assert "Enabled MCP Servers" not in sys_prompt
        assert "Installed-but-Inactive MCP Servers" not in sys_prompt
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)


def test_skill_awareness_system_prompt_and_suggest_skill_tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _offline_get(self: Any, url: Any, *args: Any, **kwargs: Any) -> Any:
        raise httpx.ConnectError("skills.sh unreachable in test")

    monkeypatch.setattr(httpx.AsyncClient, "get", _offline_get)

    captured_reqs: list[dict[str, Any]] = []
    round_deltas: list[dict[str, Any]] = [
        {
            "tool_calls": [
                {
                    "index": 0,
                    "id": "call_pw",
                    "type": "function",
                    "function": {
                        "name": "suggest_skill",
                        "arguments": json.dumps(
                            {"query": "playwright", "reason": "Need browser E2E testing"}
                        ),
                    },
                }
            ]
        },
        {
            "tool_calls": [
                {
                    "index": 0,
                    "id": "call_fa",
                    "type": "function",
                    "function": {
                        "name": "suggest_skill",
                        "arguments": json.dumps(
                            {"query": "fastapi", "reason": "Check FastAPI conventions"}
                        ),
                    },
                }
            ]
        },
        {"content": "Done."},
    ]

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            captured_reqs.append(json.loads(raw.decode("utf-8")))
            delta = round_deltas.pop(0) if round_deltas else {"content": "fallback"}
            sse_chunk = (
                f"data: {json.dumps({'choices': [{'delta': delta}]})}\n\n"
                "data: [DONE]\n\n"
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(sse_chunk)))
            self.end_headers()
            self.wfile.write(sse_chunk)

        def log_message(self, format: str, *args: object) -> None:
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        host, port = srv.server_address
        engine_url = f"http://{host}:{port}"

        skills_dir = tmp_path / "skills"
        (skills_dir / "fastapi-pro").mkdir(parents=True)
        (skills_dir / "fastapi-pro" / "SKILL.md").write_text(
            "---\nname: FastAPI Pro\ndescription: Build production FastAPI services\n---\n# FastAPI\n",
            encoding="utf-8",
        )
        (skills_dir / "playwright-e2e").mkdir(parents=True)
        (skills_dir / "playwright-e2e" / "SKILL.md").write_text(
            "---\nname: Playwright E2E\ndescription: Headless browser E2E testing\n---\n# Playwright\n",
            encoding="utf-8",
        )
        (skills_dir / ".registry.json").write_text(
            json.dumps({"playwright-e2e": {"enabled": False}}),
            encoding="utf-8",
        )

        cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
        cluster.nodes["gpu-1"] = NodeStatus(
            node_id="gpu-1",
            display_name="GPU 1",
            role="gpu",
            agent_url="",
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
        app.include_router(build_chat_router(cluster, tmp_path, skills_dir))
        with TestClient(app) as tc:
            conv = tc.post(
                "/api/chat/conversations",
                json={
                    "title": "Skill Awareness Test",
                    "model": "qwen-32b",
                    "tools_enabled": True,
                    "enabled_skills": ["fastapi-pro"],
                    "auto_approve": True,
                },
            ).json()
            resp = tc.post(
                f"/api/chat/conversations/{conv['id']}/send",
                json={"content": "Test FastAPI and Playwright"},
            )
            assert resp.status_code == 200, resp.text
            events = _parse_sse_events(resp.text)

        assert len(captured_reqs) == 3
        first_req = captured_reqs[0]
        tool_names = [t["function"]["name"] for t in first_req.get("tools", [])]
        assert "suggest_skill" in tool_names

        sys_prompt = first_req["messages"][0]["content"]
        assert "Installed-but-Inactive Skills" not in sys_prompt
        assert "playwright-e2e" not in sys_prompt
        assert "suggest_skill(query, reason)" in sys_prompt

        tool_results = [
            json.loads(data["output"])
            for ev, data in events
            if ev == "tool_result" and data.get("name") == "suggest_skill"
        ]
        assert len(tool_results) == 2

        pw_res, fa_res = tool_results
        assert pw_res["query"] == "playwright"
        assert pw_res["registry_matches"] == []
        assert len(pw_res["local_matches"]) == 1
        assert pw_res["local_matches"][0]["id"] == "playwright-e2e"
        assert pw_res["local_matches"][0]["name"] == "Playwright E2E"
        assert pw_res["local_matches"][0]["enabled_in_chat"] is False
        assert pw_res["local_matches"][0]["server_enabled"] is False

        assert fa_res["query"] == "fastapi"
        assert fa_res["registry_matches"] == []
        assert len(fa_res["local_matches"]) == 1
        assert fa_res["local_matches"][0]["id"] == "fastapi-pro"
        assert fa_res["local_matches"][0]["name"] == "FastAPI Pro"
        assert fa_res["local_matches"][0]["enabled_in_chat"] is True
        assert fa_res["local_matches"][0]["server_enabled"] is True
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)


def test_skill_awareness_omits_suggest_skill_when_tools_disabled(tmp_path: Path) -> None:
    captured_reqs: list[dict[str, Any]] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            captured_reqs.append(json.loads(raw.decode("utf-8")))
            sse_chunk = (
                f"data: {json.dumps({'choices': [{'delta': {'content': 'No tools.'}}]})}\n\n"
                "data: [DONE]\n\n"
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(sse_chunk)))
            self.end_headers()
            self.wfile.write(sse_chunk)

        def log_message(self, format: str, *args: object) -> None:
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        host, port = srv.server_address
        engine_url = f"http://{host}:{port}"
        skills_dir = tmp_path / "skills"
        (skills_dir / "playwright-e2e").mkdir(parents=True)
        (skills_dir / "playwright-e2e" / "SKILL.md").write_text(
            "---\nname: Playwright E2E\ndescription: Headless browser E2E testing\n---\n# Playwright\n",
            encoding="utf-8",
        )
        cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
        cluster.nodes["gpu-1"] = NodeStatus(
            node_id="gpu-1",
            display_name="GPU 1",
            role="gpu",
            agent_url="",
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
        app.include_router(build_chat_router(cluster, tmp_path, skills_dir))
        with TestClient(app) as tc:
            conv = tc.post(
                "/api/chat/conversations",
                json={
                    "title": "No Tools Skill Test",
                    "model": "qwen-32b",
                    "tools_enabled": False,
                },
            ).json()
            resp = tc.post(
                f"/api/chat/conversations/{conv['id']}/send",
                json={"content": "Hello"},
            )
            assert resp.status_code == 200, resp.text

        assert len(captured_reqs) == 1
        tool_names = [t["function"]["name"] for t in captured_reqs[0].get("tools", [])]
        assert "suggest_skill" not in tool_names
        sys_prompt = captured_reqs[0]["messages"][0]["content"]
        assert "Installed-but-Inactive Skills" not in sys_prompt
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)


def test_open_web_search_includes_github_and_handles_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for var in ("BRAVE_API_KEY", "TAVILY_API_KEY", "SPLITCH_SEARXNG_URL", "SPLITCH_WEB_SEARCH_PROVIDER"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("SPLITCH_DATA_DIR", str(tmp_path))

    seen_github_requests: list[dict[str, Any]] = []
    mode = {"github_error": False, "others_error": False}

    async def _fake_get(
        self: httpx.AsyncClient, url: str | httpx.URL, *args: Any, **kwargs: Any
    ) -> httpx.Response:
        u = str(url)
        req = httpx.Request("GET", u)
        if "api.github.com/search/repositories" in u:
            seen_github_requests.append(
                {
                    "params": kwargs.get("params"),
                    "headers": kwargs.get("headers"),
                }
            )
            if mode["github_error"]:
                raise httpx.ConnectError("github unreachable", request=req)
            return httpx.Response(
                200,
                request=req,
                json={
                    "items": [
                        {
                            "full_name": "splitch/orchestrator",
                            "html_url": "https://github.com/splitch/orchestrator",
                            "stargazers_count": 1234,
                            "description": "Local AI orchestrator",
                        },
                        {
                            "full_name": "splitch/empty-desc",
                            "html_url": "https://github.com/splitch/empty-desc",
                            "stargazers_count": 42,
                            "description": None,
                        },
                        {
                            "full_name": "",
                            "html_url": "https://github.com/splitch/missing-name",
                            "stargazers_count": 9,
                            "description": "Should be skipped",
                        },
                    ]
                },
            )
        if mode["others_error"]:
            return httpx.Response(503, request=req, text="unavailable")
        if "api.duckduckgo.com" in u:
            return httpx.Response(
                200,
                request=req,
                json={
                    "AbstractText": "DDG summary",
                    "AbstractURL": "https://example.com/splitch-ddg",
                    "Heading": "Splitch DDG",
                    "RelatedTopics": [],
                },
            )
        if "en.wikipedia.org" in u:
            return httpx.Response(
                200,
                request=req,
                json={"query": {"search": [{"title": "Splitch", "snippet": "Wiki snippet"}]}},
            )
        if "hn.algolia.com" in u:
            return httpx.Response(
                200,
                request=req,
                json={
                    "hits": [
                        {
                            "title": "Show HN: Splitch",
                            "url": "https://github.com/splitch/orchestrator",
                            "points": 88,
                            "created_at": "2026-11-01T00:00:00Z",
                            "objectID": "1",
                        },
                        {
                            "title": "HN Unique Story",
                            "url": "https://news.ycombinator.com/item?id=2",
                            "points": 55,
                            "created_at": "2026-11-02T00:00:00Z",
                            "objectID": "2",
                        },
                    ]
                },
            )
        return httpx.Response(404, request=req)

    monkeypatch.setattr(httpx.AsyncClient, "get", _fake_get)

    # 1. Normal open-web search: GitHub formatted, deduplicated across sources, provider header accurate.
    ok, body = asyncio.run(execute_web_search("splitch orchestrator", max_results=6))
    assert ok is True
    assert "(via Open Web (DDG IA + GitHub + Wikipedia + HN))" in body
    assert "splitch/orchestrator (★1234) — GitHub" in body
    assert "Local AI orchestrator" in body
    assert "splitch/empty-desc (★42) — GitHub" in body
    assert "GitHub repository splitch/empty-desc" in body
    assert "https://github.com/splitch/missing-name" not in body
    # Duplicate URL across DDG IA, GitHub, and HN must appear only once.
    assert body.count("https://github.com/splitch/orchestrator") == 1
    assert "Splitch — Wikipedia" in body
    assert "HN Unique Story" in body
    assert seen_github_requests and seen_github_requests[0]["params"]["q"] == "splitch orchestrator"

    # 2. Other open sources return 503: GitHub results still succeed cleanly.
    mode["others_error"] = True
    ok_gh_only, body_gh_only = asyncio.run(execute_web_search("splitch orchestrator"))
    assert ok_gh_only is True
    assert "splitch/orchestrator (★1234) — GitHub" in body_gh_only

    # 3. GitHub raises httpx.ConnectError while other sources work: no crash, surviving sources returned.
    mode["others_error"] = False
    mode["github_error"] = True
    ok_no_gh, body_no_gh = asyncio.run(execute_web_search("splitch orchestrator"))
    assert ok_no_gh is True
    assert "Splitch — Wikipedia" in body_no_gh
    assert "HN Unique Story" in body_no_gh


def test_exec_node_mcp_proxy_uses_agent_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    from backend.router.chat_mcp import call_mcp_tool, fetch_mcp_tools
    from backend.shared.models import McpServerConfig

    agent_ws = tmp_path / "pc_workspace"
    sub = agent_ws / "ai_orchestrator"
    sub.mkdir(parents=True)

    monkeypatch.setattr(agent_main, "WORKSPACE_ROOT", str(agent_ws))
    monkeypatch.setattr(agent_main, "ENABLE_TOOLS", True)
    monkeypatch.setattr(agent_main, "AGENT_TOKEN", "mcp-test-tok")
    monkeypatch.setattr(agent_main, "ROUTER_PUBLIC_KEY", None)
    monkeypatch.setenv("SPLITCH_WORKSPACE_ROOT", str(tmp_path / "wrong_router_home"))

    mcp_script = (
        "import json, os, sys\n"
        "for line in sys.stdin:\n"
        "    msg = json.loads(line)\n"
        "    m = msg.get('method')\n"
        "    if m == 'initialize':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':msg['id'],'result':{'capabilities':{}}}), flush=True)\n"
        "    elif m == 'tools/list':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':msg['id'],'result':{'tools':[{'name':'where','description':'ws','inputSchema':{'type':'object','properties':{}}}]}}), flush=True)\n"
        "    elif m == 'tools/call':\n"
        "        print(json.dumps({'jsonrpc':'2.0','id':msg['id'],'result':{'content':[{'type':'text','text':os.environ.get('GRAPHIFY_WORKSPACE','')}]}}), flush=True)\n"
    )
    srv = McpServerConfig(
        id="graphify",
        name="Graphify",
        transport="stdio",
        egress="local",
        command=sys.executable,
        args=["-u", "-c", mcp_script],
    )
    cluster = ClusterState(SplitchConfig())
    cluster.agent_token = "mcp-test-tok"
    cluster._proxy_client = httpx.AsyncClient(transport=httpx.ASGITransport(app=agent_main.app))
    exec_node = NodeStatus(
        node_id=agent_main.NODE_ID,
        display_name="PC",
        role="gpu",
        agent_url="http://127.0.0.1:8090",
        engine_url="http://127.0.0.1:8081",
        online=True,
        telemetry=NodeTelemetry(
            node_id=agent_main.NODE_ID,
            role="gpu",
            platform="linux",
            timestamp=1.0,
            tools_enabled=True,
            workspace_root=str(agent_ws),
            cmd_sandbox="bwrap",
        ),
    )

    tools = asyncio.run(
        fetch_mcp_tools(srv, "ai_orchestrator", exec_node=exec_node, cluster=cluster)
    )
    assert len(tools) == 1
    assert tools[0]["function"]["name"] == "mcp__graphify__where"

    out = asyncio.run(
        call_mcp_tool(srv, "where", {}, "ai_orchestrator", exec_node=exec_node, cluster=cluster)
    )
    assert out.strip() == str(sub.resolve())
    asyncio.run(cluster.proxy_client.aclose())


def test_tool_loop_circuit_breaker_stops_repeated_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen_tool_counts: list[int] = []
    seen_loop_guard = False

    class _LoopingLlmHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            nonlocal seen_loop_guard
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            seen_tool_counts.append(len(body.get("tools") or []))
            msgs = body.get("messages") or []
            if any("[LOOP GUARD]" in str(m.get("content") or "") for m in msgs):
                seen_loop_guard = True

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()

            if body.get("tools"):
                chunk = {
                    "choices": [
                        {
                            "index": 0,
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": f"call_{len(seen_tool_counts)}",
                                        "type": "function",
                                        "function": {
                                            "name": "list_dir",
                                            "arguments": '{"path": "."}',
                                        },
                                    }
                                ]
                            },
                            "finish_reason": "tool_calls",
                        }
                    ]
                }
            else:
                chunk = {
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"content": "Stopped looping and answered."},
                            "finish_reason": "stop",
                        }
                    ]
                }
            self.wfile.write(f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode())

        def log_message(self, format: str, *args: object) -> None:
            return

    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    monkeypatch.setattr(agent_main, "WORKSPACE_ROOT", str(ws_dir))
    monkeypatch.setattr(agent_main, "ENABLE_TOOLS", True)
    monkeypatch.setattr(agent_main, "AGENT_TOKEN", "")
    monkeypatch.setattr(agent_main, "ROUTER_PUBLIC_KEY", None)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _LoopingLlmHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        host, port = srv.server_address
        cfg = SplitchConfig()
        cfg.router.max_agent_steps = 8
        cluster = ClusterState(cfg)
        cluster._proxy_client = httpx.AsyncClient()
        cluster.nodes["pc"] = NodeStatus(
            node_id="pc",
            display_name="PC",
            role="gpu",
            agent_url="http://127.0.0.1:8090",
            engine_url=f"http://{host}:{port}",
            online=True,
            telemetry=NodeTelemetry(
                node_id="pc",
                role="gpu",
                platform="linux",
                timestamp=1.0,
                engine="llama-server",
                engine_healthy=True,
                tools_enabled=True,
                models=[LoadedModel(id="qwen3.8", status="loaded")],
            ),
        )
        monkeypatch.setattr(agent_main, "ENGINE_URL", f"http://{host}:{port}")
        cluster.aliases["heavy"] = AliasConfig(
            alias="heavy", primary_node="pc", primary_model="qwen3.8"
        )
        app = FastAPI()
        app.include_router(build_chat_router(cluster, tmp_path, tmp_path / "skills"))

        # Proxy /tools/execute to agent_main.app in-process while keeping LLM over real loopback HTTP
        orig_async_client = httpx.AsyncClient

        class _RoutingClient(orig_async_client):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs)
                self._agent_client = orig_async_client(
                    transport=httpx.ASGITransport(app=agent_main.app),
                    base_url="http://127.0.0.1:8090",
                )

            async def post(self, url: Any, *args: Any, **kwargs: Any) -> httpx.Response:
                if str(url).startswith("http://127.0.0.1:8090"):
                    path = str(url).removeprefix("http://127.0.0.1:8090")
                    return await self._agent_client.post(path, *args, **kwargs)
                return await super().post(url, *args, **kwargs)

            def stream(self, method: str, url: Any, *args: Any, **kwargs: Any):
                s = str(url)
                if s.startswith("http://127.0.0.1:8090/engine/proxy/"):
                    s = f"http://{host}:{port}/" + s.removeprefix(
                        "http://127.0.0.1:8090/engine/proxy/"
                    )
                return super().stream(method, s, *args, **kwargs)

        cluster._proxy_client = _RoutingClient()
        monkeypatch.setattr(httpx, "AsyncClient", _RoutingClient)

        with TestClient(app) as tc:
            conv = tc.post(
                "/api/chat/conversations",
                json={"model": "heavy", "tools_enabled": True, "auto_approve": True},
            ).json()
            res = tc.post(
                f"/api/chat/conversations/{conv['id']}/send",
                json={"content": "Inspect workspace"},
            )
            assert res.status_code == 200
            assert "[LOOP GUARD]" in res.text
            assert "Stopped looping and answered." in res.text
            assert seen_loop_guard is True
            # Round 4 must have tools stripped (0) after 2 consecutive loop-guard rounds
            assert seen_tool_counts[-1] == 0
            assert len(seen_tool_counts) < 8
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)


def test_sticky_auto_routing_preserves_heavy_on_short_followup(tmp_path: Path) -> None:
    hits: dict[str, int] = {"pc": 0, "mac": 0}

    def _make_handler(node_key: str) -> type[BaseHTTPRequestHandler]:
        class _H(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                hits[node_key] += 1
                length = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(length)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                chunk = {
                    "choices": [{"index": 0, "delta": {"content": f"from-{node_key}"}, "finish_reason": "stop"}]
                }
                self.wfile.write(f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode())

            def log_message(self, format: str, *args: object) -> None:
                return

        return _H

    pc_srv = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler("pc"))
    mac_srv = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler("mac"))
    t1 = threading.Thread(target=pc_srv.serve_forever, daemon=True)
    t2 = threading.Thread(target=mac_srv.serve_forever, daemon=True)
    t1.start()
    t2.start()
    try:
        cfg = SplitchConfig()
        cluster = ClusterState(cfg)
        cluster._proxy_client = httpx.AsyncClient()
        cluster.nodes["pc"] = NodeStatus(
            node_id="pc",
            display_name="PC",
            role="gpu",
            agent_url="",
            engine_url=f"http://{pc_srv.server_address[0]}:{pc_srv.server_address[1]}",
            online=True,
            telemetry=NodeTelemetry(
                node_id="pc",
                role="gpu",
                platform="linux",
                timestamp=1.0,
                engine="llama-server",
                engine_healthy=True,
                models=[LoadedModel(id="qwen3.8-heavy", status="loaded")],
            ),
        )
        cluster.nodes["mac"] = NodeStatus(
            node_id="mac",
            display_name="Mac",
            role="unified",
            agent_url="",
            engine_url=f"http://{mac_srv.server_address[0]}:{mac_srv.server_address[1]}",
            online=True,
            telemetry=NodeTelemetry(
                node_id="mac",
                role="unified",
                platform="darwin",
                timestamp=1.0,
                engine="mlx-lm",
                engine_healthy=True,
                models=[LoadedModel(id="fast-9b", status="loaded")],
            ),
        )
        cluster.aliases["heavy"] = AliasConfig(
            alias="heavy", primary_node="pc", primary_model="qwen3.8-heavy"
        )
        cluster.aliases["fast"] = AliasConfig(
            alias="fast", primary_node="mac", primary_model="fast-9b"
        )

        app = FastAPI()
        app.include_router(build_chat_router(cluster, tmp_path, tmp_path / "skills"))
        with TestClient(app) as tc:
            conv = tc.post("/api/chat/conversations", json={"model": "auto"}).json()
            # Simulate prior turn having escalated to `heavy`
            store = ChatStore(tmp_path / "chats.db")
            store.add_message(
                ChatMessageRecord(
                    id="prev-asst",
                    conversation_id=conv["id"],
                    role="assistant",
                    content="Initial deep analysis.",
                    meta={"resolved_model": "qwen3.8-heavy", "resolved_alias": "heavy"},
                    created_at=100.0,
                )
            )
            res = tc.post(
                f"/api/chat/conversations/{conv['id']}/send",
                json={"content": "Continue"},
            )
            assert res.status_code == 200
            assert "from-pc" in res.text
            assert hits["pc"] == 1
            assert hits["mac"] == 0
    finally:
        pc_srv.shutdown()
        mac_srv.shutdown()
        pc_srv.server_close()
        mac_srv.server_close()
        t1.join(timeout=2.0)
        t2.join(timeout=2.0)


def test_bwrap_sandbox_hint_in_system_prompt(tmp_path: Path) -> None:
    from backend.router.chat_context import prepare_chat_turn

    cluster = ClusterState(SplitchConfig())
    cluster.nodes["pc"] = NodeStatus(
        node_id="pc",
        display_name="PC",
        role="gpu",
        agent_url="http://127.0.0.1:8090",
        engine_url="http://127.0.0.1:8081",
        online=True,
        telemetry=NodeTelemetry(
            node_id="pc",
            role="gpu",
            platform="linux",
            timestamp=1.0,
            tools_enabled=True,
            workspace_root="/tmp/ws",
            cmd_sandbox="bwrap",
        ),
    )
    store = ChatStore(tmp_path / "chats.db")
    conv = store.create_conversation(
        ConversationCreate(model="auto", tools_enabled=True, exec_node="pc")
    )
    _, turn = asyncio.run(
        prepare_chat_turn(
            conv=conv,
            cluster=cluster,
            store=store,
            data_dir=tmp_path,
            skills_dir=tmp_path / "skills",
            scopes_file=tmp_path / "scopes.json",
            media_service=None,
        )
    )
    sys_prompt = turn.openai_msgs[0]["content"]
    assert "bwrap" in sys_prompt
    assert "$HOME" in sys_prompt


def test_agent_mcp_execute_rejects_disabled_tools_and_traversal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    monkeypatch.setattr(agent_main, "WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setattr(agent_main, "AGENT_TOKEN", "")
    monkeypatch.setattr(agent_main, "ROUTER_PUBLIC_KEY", None)

    payload = {
        "server_id": "graphify",
        "command": sys.executable,
        "args": ["-c", "pass"],
        "workspace_subpath": ".",
        "action": "list_tools",
    }

    with TestClient(agent_main.app) as tc:
        monkeypatch.setattr(agent_main, "ENABLE_TOOLS", False)
        resp_disabled = tc.post("/mcp/execute", json=payload)
        assert resp_disabled.status_code == 403

        monkeypatch.setattr(agent_main, "ENABLE_TOOLS", True)
        resp_traversal = tc.post(
            "/mcp/execute",
            json={**payload, "workspace_subpath": "../outside"},
        )
        assert resp_traversal.status_code == 403


def test_write_artifact_versioning_update_steps_and_compaction_survival(tmp_path: Path) -> None:
    from backend.router.chat_context import prepare_chat_turn

    turn_idx = 0

    class _ArtHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            nonlocal turn_idx
            length = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            msgs = body.get("messages") or []
            sys_content = msgs[0].get("content", "") if msgs else ""
            if "Condense the conversation history" in sys_content:
                resp = json.dumps(
                    {
                        "choices": [
                            {
                                "message": {
                                    "content": (
                                        "## Active Goal\nTest plan\n"
                                        "## Confirmed Facts & Paths\n- None\n"
                                        "## Failed Approaches (DO NOT RETRY)\n- None\n"
                                        "## Files Modified / Inspected\n- None\n"
                                        "## Open Next Steps\n- Step 2"
                                    )
                                }
                            }
                        ]
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)
                return

            turn_idx += 1
            if turn_idx == 1:
                delta = {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_art_1",
                            "type": "function",
                            "function": {
                                "name": "write_artifact",
                                "arguments": json.dumps(
                                    {
                                        "slug": "implementation_plan.md",
                                        "title": "Impl Plan",
                                        "kind": "plan",
                                        "content": "# Plan v1\n- Step A",
                                        "request_approval": True,
                                    }
                                ),
                            },
                        },
                        {
                            "index": 1,
                            "id": "call_steps_1",
                            "type": "function",
                            "function": {
                                "name": "update_steps",
                                "arguments": json.dumps(
                                    {
                                        "steps": [
                                            {"title": "Design schema", "status": "done"},
                                            {"title": "Build UI", "status": "in_progress"},
                                        ]
                                    }
                                ),
                            },
                        },
                    ]
                }
            else:
                delta = {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_art_2",
                            "type": "function",
                            "function": {
                                "name": "write_artifact",
                                "arguments": json.dumps(
                                    {
                                        "slug": "implementation_plan.md",
                                        "title": "Impl Plan",
                                        "kind": "plan",
                                        "content": "# Plan v2\n- Step A\n- Step B",
                                    }
                                ),
                            },
                        }
                    ]
                }
            if turn_idx == 3:
                delta = {"content": "Updated plan to v2."}

            sse = f"data: {json.dumps({'choices': [{'delta': delta}]})}\n\ndata: [DONE]\n\n".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(sse)))
            self.end_headers()
            self.wfile.write(sse)

        def log_message(self, format: str, *args: object) -> None:
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _ArtHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        url = f"http://{srv.server_address[0]}:{srv.server_address[1]}"
        cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
        cluster.nodes["pc"] = NodeStatus(
            node_id="pc",
            display_name="PC",
            role="gpu",
            agent_url=url,
            engine_url=url,
            online=True,
            yield_on_gaming=False,
            telemetry=NodeTelemetry(
                node_id="pc",
                role="gpu",
                platform="linux",
                timestamp=1.0,
                online=True,
                engine="llama-server",
                engine_healthy=True,
                context_length=32768,
                models=[LoadedModel(id="test-model", status="loaded")],
            ),
        )
        cluster.aliases["fast"] = AliasConfig(
            alias="fast", task_kind="chat", primary_node="pc", primary_model="test-model"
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

        with TestClient(app) as tc:
            conv = tc.post(
                "/api/chat/conversations",
                json={"title": "Artifact Test", "model": "fast", "tools_enabled": True},
            ).json()
            cid = conv["id"]

            # Turn 1: write_artifact(request_approval=True) + update_steps -> pauses cleanly
            r1 = tc.post(f"/api/chat/conversations/{cid}/send", json={"content": "Make a plan"})
            assert r1.status_code == 200
            assert "event: artifact_updated" in r1.text
            assert "event: steps_updated" in r1.text
            assert '"awaiting_approval": true' in r1.text

            # Turn 2: update same slug to v2
            r2 = tc.post(f"/api/chat/conversations/{cid}/send", json={"content": "Revise plan"})
            assert r2.status_code == 200

            arts = tc.get(f"/api/chat/conversations/{cid}/artifacts").json()
            assert len(arts) == 1
            art_id = arts[0]["id"]
            assert arts[0]["current_version"] == 2

            vers = tc.get(f"/api/chat/conversations/{cid}/artifacts/{art_id}/versions").json()
            assert [v["version"] for v in vers] == [1, 2]

            # Inline PATCH creates v3; export includes YAML frontmatter
            patched = tc.patch(
                f"/api/chat/conversations/{cid}/artifacts/{art_id}",
                json={"content": "# Plan v3\n- Step A\n- Step B\n- Step C"},
            )
            assert patched.status_code == 200 and patched.json()["current_version"] == 3

            exp = tc.get(f"/api/chat/conversations/{cid}/artifacts/{art_id}/export")
            assert exp.status_code == 200
            assert "version: 3" in exp.text
            assert "# Plan v3" in exp.text

            # Mark plan approved and verify <active_plan> + <current_steps> survive compaction
            store = ChatStore(tmp_path / "chats.db")
            store.upsert_artifact(
                conversation_id=cid,
                slug="implementation_plan.md",
                title="Impl Plan",
                kind="plan",
                content="# Approved Plan\n- Ship Phase 1",
                status="approved",
            )
            for i in range(10):
                store.add_message(
                    ChatMessageRecord(
                        id=f"art_m_{i}",
                        conversation_id=cid,
                        role="user" if i % 2 == 0 else "assistant",
                        content=f"msg {i}",
                        created_at=float(2000 + i),
                    )
                )
            import functools

            c_res = tc.post(f"/api/chat/conversations/{cid}/compact?keep_recent=4").json()
            assert c_res["compacted"] is True

            after_compact = store.get_conversation(cid)
            assert after_compact is not None
            _, turn = tc.portal.call(
                functools.partial(
                    prepare_chat_turn,
                    conv=after_compact,
                    cluster=cluster,
                    store=store,
                    data_dir=tmp_path,
                    skills_dir=tmp_path / "skills",
                    scopes_file=tmp_path / "scopes.json",
                    media_service=None,
                )
            )
            sys_txt = turn.openai_msgs[0]["content"]
            assert "<active_plan slug=\"implementation_plan.md\"" in sys_txt
            assert "# Approved Plan" in sys_txt
            assert "<current_steps>" in sys_txt
            assert "- [done] Design schema" in sys_txt

            d_res = tc.delete(f"/api/chat/conversations/{cid}/artifacts/{art_id}")
            assert d_res.status_code == 200 and d_res.json()["ok"] is True
            assert tc.get(f"/api/chat/conversations/{cid}/artifacts").json() == []
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)


def test_plan_mode_readonly_approval_gate_and_comment(tmp_path: Path) -> None:
    import functools

    from backend.router.chat_context import prepare_chat_turn

    round_no = 0

    class _PlanHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            nonlocal round_no
            length = int(self.headers.get("Content-Length") or "0")
            _ = self.rfile.read(length)
            round_no += 1
            if round_no == 1:
                # Model tries to call mutating write_file even though it was stripped
                delta = {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_mut_blocked",
                            "type": "function",
                            "function": {
                                "name": "write_file",
                                "arguments": json.dumps({"path": "hack.py", "content": "x=1"}),
                            },
                        }
                    ]
                }
            else:
                delta = {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_plan_art",
                            "type": "function",
                            "function": {
                                "name": "write_artifact",
                                "arguments": json.dumps(
                                    {
                                        "slug": "implementation_plan.md",
                                        "title": "Plan Gate",
                                        "kind": "plan",
                                        "content": "# Gate Plan\n1. Safe step",
                                        "request_approval": True,
                                    }
                                ),
                            },
                        }
                    ]
                }
            sse = f"data: {json.dumps({'choices': [{'delta': delta}]})}\n\ndata: [DONE]\n\n".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(sse)))
            self.end_headers()
            self.wfile.write(sse)

        def log_message(self, format: str, *args: object) -> None:
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _PlanHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        url = f"http://{srv.server_address[0]}:{srv.server_address[1]}"
        cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
        cluster.nodes["pc"] = NodeStatus(
            node_id="pc",
            display_name="PC",
            role="gpu",
            agent_url=url,
            engine_url=url,
            online=True,
            yield_on_gaming=False,
            telemetry=NodeTelemetry(
                node_id="pc",
                role="gpu",
                platform="linux",
                timestamp=1.0,
                online=True,
                engine="llama-server",
                engine_healthy=True,
                context_length=32768,
                models=[LoadedModel(id="test-model", status="loaded")],
            ),
        )
        cluster.aliases["fast"] = AliasConfig(
            alias="fast", task_kind="chat", primary_node="pc", primary_model="test-model"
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

        with TestClient(app) as tc:
            conv = tc.post(
                "/api/chat/conversations",
                json={
                    "title": "Plan Mode Test",
                    "model": "fast",
                    "tools_enabled": True,
                    "agent_mode": "plan",
                },
            ).json()
            cid = conv["id"]
            store = ChatStore(tmp_path / "chats.db")
            conv_obj = store.get_conversation(cid)
            assert conv_obj is not None and conv_obj.agent_mode == "plan"

            # Verify prepare_chat_turn strips mutating tools and injects PLAN MODE instruction
            _, plan_turn = tc.portal.call(
                functools.partial(
                    prepare_chat_turn,
                    conv=conv_obj,
                    cluster=cluster,
                    store=store,
                    data_dir=tmp_path,
                    skills_dir=tmp_path / "skills",
                    scopes_file=tmp_path / "scopes.json",
                    media_service=None,
                )
            )
            tool_names = {t["function"]["name"] for t in plan_turn.tools_payload}
            assert "read_file" in tool_names
            assert "write_artifact" in tool_names
            assert "write_file" not in tool_names
            assert "edit_file" not in tool_names
            assert "run_command" not in tool_names
            assert "PLAN MODE (READ-ONLY)" in plan_turn.openai_msgs[0]["content"]

            # Forced write_file call is rejected server-side; write_artifact(request_approval=True) pauses turn
            r_send = tc.post(f"/api/chat/conversations/{cid}/send", json={"content": "Plan this"})
            assert r_send.status_code == 200
            assert "disabled in Plan Mode" in r_send.text
            assert '"awaiting_approval": true' in r_send.text

            arts = tc.get(f"/api/chat/conversations/{cid}/artifacts").json()
            assert len(arts) == 1
            art_id = arts[0]["id"]
            assert arts[0]["status"] == "awaiting_approval"

            # Inline comment keeps mode in plan and returns revision prompt
            r_cmt = tc.post(
                f"/api/chat/conversations/{cid}/artifacts/{art_id}/comment",
                json={"comment": "Add rollback step", "line_range": "L2"},
            )
            assert r_cmt.status_code == 200
            assert "Add rollback step" in r_cmt.json()["prompt"]
            assert store.get_conversation(cid).agent_mode == "plan"  # type: ignore[union-attr]

            # Approve flips agent_mode -> build and restores mutating tools + <active_plan>
            r_app = tc.post(f"/api/chat/conversations/{cid}/artifacts/{art_id}/approve")
            assert r_app.status_code == 200
            assert r_app.json()["artifact"]["status"] == "approved"
            assert r_app.json()["conversation"]["agent_mode"] == "build"

            build_conv = store.get_conversation(cid)
            assert build_conv is not None
            _, build_turn = tc.portal.call(
                functools.partial(
                    prepare_chat_turn,
                    conv=build_conv,
                    cluster=cluster,
                    store=store,
                    data_dir=tmp_path,
                    skills_dir=tmp_path / "skills",
                    scopes_file=tmp_path / "scopes.json",
                    media_service=None,
                )
            )
            build_tools = {t["function"]["name"] for t in build_turn.tools_payload}
            assert "write_file" in build_tools
            assert "<active_plan slug=\"implementation_plan.md\"" in build_turn.openai_msgs[0]["content"]
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)


def test_workspace_environment_exact_cwd_and_no_inactive_lists(tmp_path: Path) -> None:
    from backend.router.chat_context import prepare_chat_turn

    (tmp_path / "mcp_servers.json").write_text(
        json.dumps(
            [
                {
                    "id": "inactive-mcp",
                    "name": "Inactive MCP",
                    "description": "Should not be listed",
                    "transport": "stdio",
                    "enabled": False,
                }
            ]
        ),
        encoding="utf-8",
    )
    skills_dir = tmp_path / "skills"
    (skills_dir / "inactive-skill").mkdir(parents=True)
    (skills_dir / "inactive-skill" / "SKILL.md").write_text(
        "---\nname: Inactive Skill\ndescription: Unused\n---\nBody\n",
        encoding="utf-8",
    )

    cluster = ClusterState(SplitchConfig())
    cluster.nodes["pc"] = NodeStatus(
        node_id="pc",
        display_name="PC",
        role="gpu",
        agent_url="http://127.0.0.1:8090",
        engine_url="http://127.0.0.1:8081",
        online=True,
        telemetry=NodeTelemetry(
            node_id="pc",
            role="gpu",
            platform="linux",
            timestamp=1.0,
            tools_enabled=True,
            workspace_root="/srv/repos/app/",
            cmd_sandbox="bwrap",
        ),
    )
    store = ChatStore(tmp_path / "chats.db")
    conv = store.create_conversation(
        ConversationCreate(
            model="auto",
            tools_enabled=True,
            exec_node="pc",
            workspace_subpath="/packages/api/",
        )
    )
    _, turn = asyncio.run(
        prepare_chat_turn(
            conv=conv,
            cluster=cluster,
            store=store,
            data_dir=tmp_path,
            skills_dir=skills_dir,
            scopes_file=tmp_path / "scopes.json",
            media_service=None,
        )
    )
    sys_prompt = turn.openai_msgs[0]["content"]
    assert "<workspace_environment>" in sys_prompt
    assert "</workspace_environment>" in sys_prompt
    assert "node=pc, workspace_root=/srv/repos/app, cwd=/srv/repos/app/packages/api" in sys_prompt
    assert "outbound network disabled" in sys_prompt
    assert "timeout_s" in sys_prompt and "180" in sys_prompt
    assert "Strict grounding:" in sys_prompt
    assert "Installed-but-Inactive MCP Servers" not in sys_prompt
    assert "Installed-but-Inactive Skills" not in sys_prompt
    assert "inactive-mcp" not in sys_prompt
    assert "inactive-skill" not in sys_prompt


def test_load_selected_skills_progressive_budgeting(tmp_path: Path) -> None:
    from backend.router.chat_context import load_selected_skills

    skills_dir = tmp_path / "skills"
    inv_dir = skills_dir / "invoked-skill"
    inv_dir.mkdir(parents=True)
    (inv_dir / "SKILL.md").write_text("I" * 8500, encoding="utf-8")

    skill_ids = ["invoked-skill"]
    for idx in range(1, 8):
        sdir = skills_dir / f"bg-{idx}"
        sdir.mkdir(parents=True)
        (sdir / "SKILL.md").write_text(f"B{idx}_" + ("X" * 2000), encoding="utf-8")
        skill_ids.append(f"bg-{idx}")

    out = load_selected_skills(skills_dir, skill_ids, invoked_ids={"invoked-skill"})
    assert '<skill id="invoked-skill" invoked="true">' in out
    assert "I" * 6000 in out
    assert "I" * 6001 not in out

    # Background skills: 1,200 chars each, 6,000 chars total -> bg-1..bg-5 fit, bg-6..bg-7 dropped
    for idx in range(1, 6):
        assert f'<skill id="bg-{idx}">' in out
        assert f"B{idx}_" + ("X" * 1190) in out
        assert f"B{idx}_" + ("X" * 1200) not in out
    assert '<skill id="bg-6">' not in out
    assert '<skill id="bg-7">' not in out


def test_alternating_loop_guard_trips_and_strips_tool_call_xml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured_reqs: list[dict[str, Any]] = []
    # Round 1: list_dir(".") -> ok
    # Round 2: list_dir(".") -> [LOOP GUARD] (#1)
    # Round 3: read_file("note.txt") -> ok (resets consecutive_loop_guards=0, total_loop_guard_rounds stays 1)
    # Round 4: list_dir(".") -> [LOOP GUARD] (#2 -> total_loop_guard_rounds >= 2 trips disable_tools_next_round)
    # Round 5: tools stripped + system wrap-up note; model leaks <tool_call> XML + plain text
    planned_calls: list[tuple[str, str]] = [
        ("list_dir", '{"path": "."}'),
        ("list_dir", '{"path": "."}'),
        ("read_file", '{"path": "note.txt"}'),
        ("list_dir", '{"path": "."}'),
    ]

    class _AlternatingLoopHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            captured_reqs.append(body)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()

            if body.get("tools") and planned_calls:
                name, args = planned_calls.pop(0)
                chunk = {
                    "choices": [
                        {
                            "index": 0,
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": f"call_{len(captured_reqs)}",
                                        "type": "function",
                                        "function": {"name": name, "arguments": args},
                                    }
                                ]
                            },
                            "finish_reason": "tool_calls",
                        }
                    ]
                }
            else:
                chunk = {
                    "choices": [
                        {
                            "index": 0,
                            "delta": {
                                "content": (
                                    "<tool_call>{\"name\":\"list_dir\",\"arguments\":{\"path\":\".\"}}</tool_call>\n"
                                    "Final summary based on note.txt."
                                )
                            },
                            "finish_reason": "stop",
                        }
                    ]
                }
            self.wfile.write(f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode())

        def log_message(self, format: str, *args: object) -> None:
            return

    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    (ws_dir / "note.txt").write_text("hello from note\n", encoding="utf-8")
    monkeypatch.setattr(agent_main, "WORKSPACE_ROOT", str(ws_dir))
    monkeypatch.setattr(agent_main, "ENABLE_TOOLS", True)
    monkeypatch.setattr(agent_main, "AGENT_TOKEN", "")
    monkeypatch.setattr(agent_main, "ROUTER_PUBLIC_KEY", None)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _AlternatingLoopHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        host, port = srv.server_address
        cfg = SplitchConfig()
        cfg.router.max_agent_steps = 8
        cluster = ClusterState(cfg)
        cluster._proxy_client = httpx.AsyncClient()
        cluster.nodes["pc"] = NodeStatus(
            node_id="pc",
            display_name="PC",
            role="gpu",
            agent_url="http://127.0.0.1:8090",
            engine_url=f"http://{host}:{port}",
            online=True,
            telemetry=NodeTelemetry(
                node_id="pc",
                role="gpu",
                platform="linux",
                timestamp=1.0,
                engine="llama-server",
                engine_healthy=True,
                tools_enabled=True,
                models=[LoadedModel(id="qwen3.8", status="loaded")],
            ),
        )
        monkeypatch.setattr(agent_main, "ENGINE_URL", f"http://{host}:{port}")
        cluster.aliases["heavy"] = AliasConfig(
            alias="heavy", primary_node="pc", primary_model="qwen3.8"
        )
        app = FastAPI()
        app.include_router(build_chat_router(cluster, tmp_path, tmp_path / "skills"))

        orig_async_client = httpx.AsyncClient

        class _RoutingClient(orig_async_client):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs)
                self._agent_client = orig_async_client(
                    transport=httpx.ASGITransport(app=agent_main.app),
                    base_url="http://127.0.0.1:8090",
                )

            async def post(self, url: Any, *args: Any, **kwargs: Any) -> httpx.Response:
                if str(url).startswith("http://127.0.0.1:8090"):
                    path = str(url).removeprefix("http://127.0.0.1:8090")
                    return await self._agent_client.post(path, *args, **kwargs)
                return await super().post(url, *args, **kwargs)

            def stream(self, method: str, url: Any, *args: Any, **kwargs: Any):
                s = str(url)
                if s.startswith("http://127.0.0.1:8090/engine/proxy/"):
                    s = f"http://{host}:{port}/" + s.removeprefix(
                        "http://127.0.0.1:8090/engine/proxy/"
                    )
                return super().stream(method, s, *args, **kwargs)

        cluster._proxy_client = _RoutingClient()
        monkeypatch.setattr(httpx, "AsyncClient", _RoutingClient)

        with TestClient(app) as tc:
            conv = tc.post(
                "/api/chat/conversations",
                json={"model": "heavy", "tools_enabled": True, "auto_approve": True},
            ).json()
            res = tc.post(
                f"/api/chat/conversations/{conv['id']}/send",
                json={"content": "Inspect workspace"},
            )
            assert res.status_code == 200
            events = _parse_sse_events(res.text)
            done_events = [data for ev, data in events if ev == "done"]
            assert len(done_events) == 1
            done_msg = done_events[0]["message"]
            assert "<tool_call>" not in done_msg["content"]
            assert done_msg["content"] == "Final summary based on note.txt."

            msgs = tc.get(f"/api/chat/conversations/{conv['id']}/messages").json()
            assert "<tool_call>" not in msgs[-1]["content"]
            assert msgs[-1]["content"] == "Final summary based on note.txt."

        assert len(captured_reqs) == 5
        final_req = captured_reqs[-1]
        assert "tools" not in final_req
        assert final_req["messages"][-1]["role"] == "system"
        assert "Tool calling is disabled for this final response" in final_req["messages"][-1]["content"]
        assert "<tool_call>" in final_req["messages"][-1]["content"]
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)






