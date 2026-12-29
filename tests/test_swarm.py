"""Independent verification tests for Splitch Multi-Agent Swarm Orchestration."""

from __future__ import annotations

import asyncio
import functools
import json
import subprocess
import threading
from collections.abc import Callable
from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from backend.agent import main as agent_main
from backend.router import app as router_mod
from backend.router.chat_api import ChatStore, build_chat_router
from backend.router.config import SplitchConfig
from backend.router.settings_api import build_settings_router
from backend.router.swarm import SwarmManager
from backend.router.telemetry import ClusterState
from backend.shared.models import (
    ConversationSummary,
    LoadedModel,
    NodeStatus,
    NodeTelemetry,
    SwarmAgentRecord,
)


def _parse_sse_events(raw_text: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    cur_event = "message"
    cur_data: list[str] = []
    for line in raw_text.splitlines():
        if line.startswith("event: "):
            cur_event = line[7:].strip()
        elif line.startswith("data: "):
            cur_data.append(line[6:])
        elif line == "" and cur_data:
            payload = "\n".join(cur_data)
            try:
                events.append((cur_event, json.loads(payload)))
            except ValueError:
                events.append((cur_event, {"raw": payload}))
            cur_event = "message"
            cur_data = []
    if cur_data:
        payload = "\n".join(cur_data)
        try:
            events.append((cur_event, json.loads(payload)))
        except ValueError:
            events.append((cur_event, {"raw": payload}))
    return events


def _make_node(node_id: str, url: str, model_id: str, *, tools_enabled: bool = True) -> NodeStatus:
    return NodeStatus(
        node_id=node_id,
        display_name=node_id.upper(),
        role="gpu" if node_id == "pc" else "unified",
        agent_url=url,
        engine_url=url,
        online=True,
        telemetry=NodeTelemetry(
            node_id=node_id,
            role="gpu" if node_id == "pc" else "unified",
            platform="linux" if node_id == "pc" else "darwin",
            timestamp=1.0,
            online=True,
            engine="llama-server",
            engine_healthy=True,
            tools_enabled=tools_enabled,
            context_length=32768,
            models=[LoadedModel(id=model_id, status="loaded")],
        ),
    )


_AGENT_ORIGIN = "http://127.0.0.1:8090"


def _make_hybrid_client(
    agent_origin: str = _AGENT_ORIGIN,
    *,
    on_agent_request: Callable[[httpx.Request], None] | None = None,
) -> httpx.AsyncClient:
    """Route `agent_origin` to the real `backend.agent.main:app`; send external URLs over real HTTP."""
    asgi_tx = httpx.ASGITransport(app=agent_main.app)
    http_tx = httpx.AsyncHTTPTransport()

    class _DispatchTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            port_part = f":{request.url.port}" if request.url.port is not None else ""
            if f"{request.url.scheme}://{request.url.host}{port_part}" == agent_origin:
                if on_agent_request is not None:
                    on_agent_request(request)
                return await asgi_tx.handle_async_request(request)
            return await http_tx.handle_async_request(request)

        async def aclose(self) -> None:
            await http_tx.aclose()

    return httpx.AsyncClient(transport=_DispatchTransport())


def _make_chat_app(
    cluster: ClusterState,
    tmp_path: Path,
    *,
    proxy_client_factory: Callable[[], httpx.AsyncClient] | None = None,
) -> FastAPI:
    @asynccontextmanager
    async def _lifespan(_app: FastAPI):
        cluster._proxy_client = (
            proxy_client_factory() if proxy_client_factory is not None else httpx.AsyncClient()
        )
        try:
            yield
        finally:
            await cluster._proxy_client.aclose()

    app = FastAPI(lifespan=_lifespan)
    chat_router = build_chat_router(cluster, tmp_path, tmp_path / "skills")
    app.include_router(chat_router)
    app.state.swarm_mgr = chat_router.swarm_mgr  # type: ignore[attr-defined]
    return app


def test_conversation_swarm_enabled_defaults_and_overrides(tmp_path: Path) -> None:
    # Single node -> swarm_enabled defaults to False when omitted
    cluster_single = ClusterState(SplitchConfig(), data_dir=tmp_path / "single")
    cluster_single.nodes["pc"] = _make_node("pc", "http://127.0.0.1:9991", "pc-model")
    app_single = FastAPI()
    app_single.include_router(
        build_chat_router(cluster_single, tmp_path / "single", tmp_path / "skills")
    )
    with TestClient(app_single) as tc:
        c_default = tc.post("/api/chat/conversations", json={"title": "Single Default"}).json()
        assert c_default["swarm_enabled"] is False
        c_explicit_on = tc.post(
            "/api/chat/conversations",
            json={"title": "Single Explicit On", "swarm_enabled": True},
        ).json()
        assert c_explicit_on["swarm_enabled"] is True

    # Multi-node (>1) -> swarm_enabled defaults to True when omitted
    cluster_multi = ClusterState(SplitchConfig(), data_dir=tmp_path / "multi")
    cluster_multi.nodes["pc"] = _make_node("pc", "http://127.0.0.1:9991", "pc-model")
    cluster_multi.nodes["mac"] = _make_node("mac", "http://127.0.0.1:9992", "mac-model")
    app_multi = FastAPI()
    app_multi.include_router(
        build_chat_router(cluster_multi, tmp_path / "multi", tmp_path / "skills")
    )
    with TestClient(app_multi) as tc:
        c_default = tc.post("/api/chat/conversations", json={"title": "Multi Default"}).json()
        assert c_default["swarm_enabled"] is True
        c_explicit_off = tc.post(
            "/api/chat/conversations",
            json={"title": "Multi Explicit Off", "swarm_enabled": False},
        ).json()
        assert c_explicit_off["swarm_enabled"] is False


def test_swarm_parallel_multi_node_execution_sse_and_persistence(tmp_path: Path) -> None:
    pc_requests: list[dict[str, Any]] = []
    mac_requests: list[dict[str, Any]] = []
    lock = threading.Lock()

    class _PcHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            with lock:
                pc_requests.append(body)
            msgs = body.get("messages") or []
            sys_content = msgs[0].get("content", "") if msgs else ""
            is_worker = "Splitch Swarm Worker" in sys_content

            if is_worker:
                delta = {"content": "PC worker result"}
            else:
                # Coordinator turns: 1) spawn two workers, 2) wait_agents, 3) final summary
                tool_msgs = [m for m in msgs if m.get("role") == "tool"]
                if len(tool_msgs) == 0:
                    delta = {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_spawn_pc",
                                "type": "function",
                                "function": {
                                    "name": "spawn_agent",
                                    "arguments": json.dumps(
                                        {
                                            "role": "PC Analyst",
                                            "task": "Inspect PC node",
                                            "node_id": "pc",
                                            "model": "pc-model",
                                            "readonly": True,
                                        }
                                    ),
                                },
                            },
                            {
                                "index": 1,
                                "id": "call_spawn_mac",
                                "type": "function",
                                "function": {
                                    "name": "spawn_agent",
                                    "arguments": json.dumps(
                                        {
                                            "role": "Mac Analyst",
                                            "task": "Inspect Mac node",
                                            "node_id": "mac",
                                            "model": "mac-model",
                                            "readonly": True,
                                        }
                                    ),
                                },
                            },
                        ]
                    }
                elif len(tool_msgs) == 2:
                    delta = {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_wait",
                                "type": "function",
                                "function": {
                                    "name": "wait_agents",
                                    "arguments": json.dumps({"timeout_s": 30}),
                                },
                            }
                        ]
                    }
                else:
                    delta = {"content": "Final synthesis: PC + Mac done."}

            sse = (
                f"data: {json.dumps({'choices': [{'delta': delta}]})}\n\n"
                "data: [DONE]\n\n"
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(sse)))
            self.end_headers()
            self.wfile.write(sse)

        def log_message(self, format: str, *args: object) -> None:
            return

    class _MacHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            with lock:
                mac_requests.append(body)
            sse = (
                f"data: {json.dumps({'choices': [{'delta': {'content': 'Mac worker result'}}]})}\n\n"
                "data: [DONE]\n\n"
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(sse)))
            self.end_headers()
            self.wfile.write(sse)

        def log_message(self, format: str, *args: object) -> None:
            return

    pc_srv = ThreadingHTTPServer(("127.0.0.1", 0), _PcHandler)
    mac_srv = ThreadingHTTPServer(("127.0.0.1", 0), _MacHandler)
    pc_th = threading.Thread(target=pc_srv.serve_forever, daemon=True)
    mac_th = threading.Thread(target=mac_srv.serve_forever, daemon=True)
    pc_th.start()
    mac_th.start()
    try:
        pc_url = f"http://{pc_srv.server_address[0]}:{pc_srv.server_address[1]}"
        mac_url = f"http://{mac_srv.server_address[0]}:{mac_srv.server_address[1]}"

        cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
        cluster.nodes["pc"] = _make_node("pc", pc_url, "pc-model")
        cluster.nodes["mac"] = _make_node("mac", mac_url, "mac-model")

        app = _make_chat_app(cluster, tmp_path)
        with TestClient(app) as tc:
            conv = tc.post(
                "/api/chat/conversations",
                json={"title": "Swarm Parallel Test", "model": "pc-model"},
            ).json()
            assert conv["swarm_enabled"] is True

            resp = tc.post(
                f"/api/chat/conversations/{conv['id']}/send",
                json={"content": "Run parallel analysis across PC and Mac"},
            )
            assert resp.status_code == 200, resp.text
            events = _parse_sse_events(resp.text)

            # Coordinator received all 4 swarm tools
            coord_req = next(
                r for r in pc_requests if "Splitch Swarm Worker" not in r["messages"][0]["content"]
            )
            coord_tool_names = {t["function"]["name"] for t in coord_req.get("tools", [])}
            assert {"spawn_agent", "wait_agents", "list_agents", "cancel_agent"} <= coord_tool_names

            # SSE lifecycle events emitted
            event_names = [ev for ev, _ in events]
            assert "swarm_run_started" in event_names
            assert "swarm_agent_update" in event_names
            assert "swarm_run_done" in event_names

            # Both nodes executed their respective worker
            assert any("Splitch Swarm Worker" in r["messages"][0]["content"] for r in pc_requests)
            assert len(mac_requests) == 1
            assert "Splitch Swarm Worker" in mac_requests[0]["messages"][0]["content"]

            # SQLite persistence via REST endpoints
            swarms_resp = tc.get(f"/api/chat/conversations/{conv['id']}/swarms")
            assert swarms_resp.status_code == 200
            runs = swarms_resp.json()
            assert len(runs) == 1
            assert runs[0]["status"] == "done"
            agents = runs[0]["agents"]
            assert len(agents) == 2
            by_node = {a["node_id"]: a for a in agents}
            assert by_node["pc"]["status"] == "done"
            assert by_node["pc"]["result"] == "PC worker result"
            assert by_node["mac"]["status"] == "done"
            assert by_node["mac"]["result"] == "Mac worker result"

            for ag in agents:
                msgs_resp = tc.get(f"/api/chat/swarms/agents/{ag['id']}/messages")
                assert msgs_resp.status_code == 200
                w_msgs = msgs_resp.json()
                assert [m["role"] for m in w_msgs] == ["user", "assistant"]
    finally:
        pc_srv.shutdown()
        pc_srv.server_close()
        mac_srv.shutdown()
        mac_srv.server_close()
        pc_th.join(timeout=2.0)
        mac_th.join(timeout=2.0)


def test_readonly_worker_strips_and_blocks_mutating_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    monkeypatch.setattr(agent_main, "WORKSPACE_ROOT", str(ws_dir))
    monkeypatch.setattr(agent_main, "ENABLE_TOOLS", True)
    monkeypatch.setattr(agent_main, "AGENT_TOKEN", "swarm-ro-tok")
    monkeypatch.setattr(agent_main, "ROUTER_PUBLIC_KEY", None)

    worker_requests: list[dict[str, Any]] = []
    tool_exec_calls: list[dict[str, Any]] = []
    lock = threading.Lock()

    class _LlmHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            msgs = body.get("messages") or []
            sys_content = msgs[0].get("content", "") if msgs else ""
            if "Splitch Swarm Worker" in sys_content:
                with lock:
                    worker_requests.append(body)
                tool_msgs = [m for m in msgs if m.get("role") == "tool"]
                if not tool_msgs:
                    # Worker attempts to call write_file despite being readonly
                    delta = {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_ro_write",
                                "type": "function",
                                "function": {
                                    "name": "write_file",
                                    "arguments": json.dumps({"path": "pwn.txt", "content": "x"}),
                                },
                            }
                        ]
                    }
                else:
                    delta = {"content": f"Blocked observed: {tool_msgs[0]['content']}"}
            else:
                tool_msgs = [m for m in msgs if m.get("role") == "tool"]
                if len(tool_msgs) == 0:
                    delta = {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_spawn_ro",
                                "type": "function",
                                "function": {
                                    "name": "spawn_agent",
                                    "arguments": json.dumps(
                                        {
                                            "role": "RO Worker",
                                            "task": "Try writing",
                                            "node_id": "pc",
                                            "model": "pc-model",
                                            "readonly": True,
                                        }
                                    ),
                                },
                            }
                        ]
                    }
                elif len(tool_msgs) == 1:
                    delta = {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_wait_ro",
                                "type": "function",
                                "function": {"name": "wait_agents", "arguments": "{}"},
                            }
                        ]
                    }
                else:
                    delta = {"content": "Coordinator finished."}

            sse = (
                f"data: {json.dumps({'choices': [{'delta': delta}]})}\n\n"
                "data: [DONE]\n\n"
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(sse)))
            self.end_headers()
            self.wfile.write(sse)

        def log_message(self, format: str, *args: object) -> None:
            return

    def _record_agent_req(request: httpx.Request) -> None:
        if request.url.path == "/tools/execute":
            with lock:
                tool_exec_calls.append(json.loads(request.content.decode("utf-8")))

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _LlmHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        url = f"http://{srv.server_address[0]}:{srv.server_address[1]}"
        monkeypatch.setattr(agent_main, "ENGINE_URL", url)
        cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
        cluster.agent_token = "swarm-ro-tok"
        node = _make_node("pc", url, "pc-model", tools_enabled=True)
        node.agent_url = _AGENT_ORIGIN
        assert node.telemetry is not None
        node.telemetry.node_id = agent_main.NODE_ID
        node.telemetry.workspace_root = str(ws_dir)
        cluster.nodes["pc"] = node

        app = _make_chat_app(
            cluster,
            tmp_path,
            proxy_client_factory=lambda: _make_hybrid_client(on_agent_request=_record_agent_req),
        )
        with TestClient(app) as tc:
            conv = tc.post(
                "/api/chat/conversations",
                json={
                    "title": "Readonly Test",
                    "model": "pc-model",
                    "tools_enabled": True,
                    "swarm_enabled": True,
                },
            ).json()

            resp = tc.post(
                f"/api/chat/conversations/{conv['id']}/send",
                json={"content": "Run readonly worker"},
            )
            assert resp.status_code == 200

            assert len(worker_requests) >= 1
            worker_tool_names = {t["function"]["name"] for t in worker_requests[0].get("tools", [])}
            assert "write_file" not in worker_tool_names
            assert "edit_file" not in worker_tool_names
            assert "run_command" not in worker_tool_names
            assert "read_file" in worker_tool_names

            # /tools/execute must never have been called
            assert tool_exec_calls == []
            assert not (ws_dir / "pwn.txt").exists()

            runs = tc.get(f"/api/chat/conversations/{conv['id']}/swarms").json()
            agent_id = runs[0]["agents"][0]["id"]
            w_msgs = tc.get(f"/api/chat/swarms/agents/{agent_id}/messages").json()
            tool_res = next(m for m in w_msgs if m["role"] == "tool")
            assert tool_res["meta"]["ok"] is False
            assert "blocked for read-only worker" in tool_res["content"]

        # Direct _execute_worker_tool verification for all three mutating tools
        store = ChatStore(tmp_path / "direct.db")
        mgr = SwarmManager(
            cluster=cluster,
            store=store,
            pending_approvals={},
            approval_checker=lambda *a, **kw: False,
            adjust_reasoning_fn=lambda *a, **kw: None,
            mcp_caller=lambda *a, **kw: None,
        )
        ro_agent = SwarmAgentRecord(
            id="ag1",
            run_id="r1",
            conversation_id="c1",
            role="Auditor",
            task="Audit",
            readonly=True,
            created_at=1.0,
            updated_at=1.0,
        )
        conv_obj = ConversationSummary(
            id="c1", title="C1", created_at=1.0, updated_at=1.0, swarm_enabled=True
        )

        async def _check_blocked() -> None:
            for tool_name in ("write_file", "edit_file", "run_command"):
                ok, out, _ = await mgr._execute_worker_tool(
                    agent=ro_agent,
                    conv=conv_obj,
                    t_name=tool_name,
                    parsed_args={},
                    mcp_map={},
                )
                assert ok is False
                assert "blocked for read-only worker" in out

        asyncio.run(_check_blocked())
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)


def test_max_parallel_agents_settings_persistence_and_bounds(tmp_path: Path) -> None:
    cluster1 = ClusterState(SplitchConfig(), data_dir=tmp_path)
    app1 = FastAPI()
    app1.include_router(build_settings_router(cluster1, tmp_path, api_key_getter=lambda: ""))
    with TestClient(app1) as tc1:
        r0 = tc1.get("/api/settings")
        assert r0.status_code == 200
        assert r0.json()["max_parallel_agents"] == 2

        # Out-of-range values rejected (1..6)
        assert tc1.patch("/api/settings", json={"max_parallel_agents": 0}).status_code == 422
        assert tc1.patch("/api/settings", json={"max_parallel_agents": 7}).status_code == 422

        r_patch = tc1.patch("/api/settings", json={"max_parallel_agents": 5})
        assert r_patch.status_code == 200
        assert r_patch.json()["max_parallel_agents"] == 5

    # Fresh ClusterState + router loads persisted max_parallel_agents from settings.json
    cluster2 = ClusterState(SplitchConfig(), data_dir=tmp_path)
    app2 = FastAPI()
    app2.include_router(build_settings_router(cluster2, tmp_path, api_key_getter=lambda: ""))
    with TestClient(app2) as tc2:
        r2 = tc2.get("/api/settings")
        assert r2.status_code == 200
        assert r2.json()["max_parallel_agents"] == 5


def test_cancel_swarm_agent_endpoint_and_404(tmp_path: Path) -> None:
    worker_started = threading.Event()
    release_worker = threading.Event()

    class _SlowHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            worker_started.set()
            release_worker.wait(timeout=5.0)
            sse = (
                f"data: {json.dumps({'choices': [{'delta': {'content': 'late'}}]})}\n\n"
                "data: [DONE]\n\n"
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(sse)))
            self.end_headers()
            try:
                self.wfile.write(sse)
            except OSError:
                pass

        def log_message(self, format: str, *args: object) -> None:
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _SlowHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        url = f"http://{srv.server_address[0]}:{srv.server_address[1]}"
        cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
        cluster.nodes["pc"] = _make_node("pc", url, "pc-model")

        # Unknown agent ID -> 404
        app = _make_chat_app(cluster, tmp_path)
        with TestClient(app) as tc:
            r404 = tc.post("/api/chat/swarms/agents/does_not_exist/cancel")
            assert r404.status_code == 404

        # Running agent cancellation via SwarmManager + API check
        from backend.shared.models import ConversationCreate

        store = ChatStore(tmp_path / "chats.db")
        conv = store.create_conversation(
            ConversationCreate(title="Cancel Test", model="pc-model", swarm_enabled=True)
        )

        async def _exercise_cancel() -> None:
            cluster._proxy_client = httpx.AsyncClient()
            try:
                mgr = SwarmManager(
                    cluster=cluster,
                    store=store,
                    pending_approvals={},
                    approval_checker=lambda *a, **kw: False,
                    adjust_reasoning_fn=lambda *a, **kw: None,
                    mcp_caller=lambda *a, **kw: None,
                )
                run = await mgr.start_run(conv)
                ag = await mgr.spawn_worker(
                    run_id=run.id,
                    conv=conv,
                    role="Slow Worker",
                    task="Wait forever",
                    model="pc-model",
                    node_id="pc",
                )
                assert await asyncio.to_thread(worker_started.wait, 3.0)
                cancelled = await mgr.cancel_agent(ag.id)
                assert cancelled is not None
                assert cancelled.status == "cancelled"
                assert cancelled.phase == "cancelled"
            finally:
                release_worker.set()
                await cluster._proxy_client.aclose()

        asyncio.run(_exercise_cancel())

        # Also verify POST /api/chat/swarms/agents/{agent_id}/cancel returns 200 for persisted agent
        runs = store.list_swarm_runs(conv.id)
        ag_id = runs[0].agents[0].id
        with TestClient(app) as tc:
            r_ok = tc.post(f"/api/chat/swarms/agents/{ag_id}/cancel")
            assert r_ok.status_code == 200
            assert r_ok.json()["ok"] is True
            assert r_ok.json()["agent"]["status"] == "cancelled"
    finally:
        release_worker.set()
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)


def test_swarm_dag_dependency_barrier_and_handoff(tmp_path: Path) -> None:
    researcher_started = threading.Event()
    release_researcher = threading.Event()
    researcher_requests: list[dict[str, Any]] = []
    coder_requests: list[dict[str, Any]] = []
    lock = threading.Lock()

    class _DagHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            msgs = body.get("messages") or []
            sys_content = msgs[0].get("content", "") if msgs else ""

            if "acting as 'Researcher'" in sys_content:
                with lock:
                    researcher_requests.append(body)
                tool_msgs = [m for m in msgs if m.get("role") == "tool"]
                if not tool_msgs:
                    researcher_started.set()
                    release_researcher.wait(timeout=5.0)
                    delta = {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_art",
                                "type": "function",
                                "function": {
                                    "name": "board_post",
                                    "arguments": json.dumps(
                                        {
                                            "kind": "artifact",
                                            "content": "OpenAPI schema v2",
                                        }
                                    ),
                                },
                            },
                            {
                                "index": 1,
                                "id": "call_handoff",
                                "type": "function",
                                "function": {
                                    "name": "board_post",
                                    "arguments": json.dumps(
                                        {
                                            "kind": "handoff",
                                            "content": "API schema v2 ready",
                                        }
                                    ),
                                },
                            },
                        ]
                    }
                else:
                    delta = {"content": "Researcher done"}
            else:
                with lock:
                    coder_requests.append(body)
                delta = {"content": "Coder implemented schema v2"}

            sse = (
                f"data: {json.dumps({'choices': [{'delta': delta}]})}\n\n"
                "data: [DONE]\n\n"
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(sse)))
            self.end_headers()
            self.wfile.write(sse)

        def log_message(self, format: str, *args: object) -> None:
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _DagHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        url = f"http://{srv.server_address[0]}:{srv.server_address[1]}"
        cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
        cluster.nodes["pc"] = _make_node("pc", url, "pc-model")

        app = _make_chat_app(cluster, tmp_path)
        swarm_mgr: SwarmManager = app.state.swarm_mgr
        with TestClient(app) as tc:
            conv_dict = tc.post(
                "/api/chat/conversations",
                json={"title": "DAG Test", "model": "pc-model", "swarm_enabled": True},
            ).json()
            conv = swarm_mgr.store.get_conversation(conv_dict["id"])
            assert conv is not None

            run = tc.portal.call(swarm_mgr.start_run, conv)
            worker_a = tc.portal.call(
                functools.partial(
                    swarm_mgr.spawn_worker,
                    run_id=run.id,
                    conv=conv,
                    role="Researcher",
                    task="Research API contract",
                    model="pc-model",
                    node_id="pc",
                )
            )
            assert researcher_started.wait(timeout=3.0)

            worker_b = tc.portal.call(
                functools.partial(
                    swarm_mgr.spawn_worker,
                    run_id=run.id,
                    conv=conv,
                    role="Coder",
                    task="Implement API endpoints",
                    model="pc-model",
                    node_id="pc",
                    depends_on=["Researcher"],
                )
            )
            assert worker_b.status == "blocked"
            # Give Coder's task a brief slice to reach the dependency barrier
            tc.portal.call(asyncio.sleep, 0.1)
            runs_mid = tc.get(f"/api/chat/conversations/{conv.id}/swarms").json()
            coder_mid = next(a for a in runs_mid[0]["agents"] if a["id"] == worker_b.id)
            assert coder_mid["status"] == "blocked"
            assert coder_mid["depends_on"] == ["Researcher"]
            assert coder_requests == []

            # Unblock Researcher -> posts artifact + handoff -> finishes -> Coder unblocks
            release_researcher.set()
            agents_done = tc.portal.call(swarm_mgr.wait_agents, run.id, None, 10.0)
            tc.portal.call(swarm_mgr.finish_run, run.id, "done")

            by_id = {a.id: a for a in agents_done}
            assert by_id[worker_a.id].status == "done"
            assert by_id[worker_b.id].status == "done"
            assert len(coder_requests) == 1

            coder_prompt = next(
                m["content"] for m in coder_requests[0]["messages"] if m["role"] == "user"
            )
            assert "[Handoff from @Researcher (artifact)]: OpenAPI schema v2" in coder_prompt
            assert "[Handoff from @Researcher (handoff)]: API schema v2 ready" in coder_prompt

            coder_msgs = tc.get(f"/api/chat/swarms/agents/{worker_b.id}/messages").json()
            assert coder_msgs[0]["role"] == "user"
            assert "[Handoff from @Researcher (handoff)]: API schema v2 ready" in coder_msgs[0]["content"]

            board_posts = tc.get(f"/api/chat/swarm/{run.id}/board").json()
            assert len(board_posts) == 2
            assert {p["kind"] for p in board_posts} == {"artifact", "handoff"}
    finally:
        release_researcher.set()
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)


def test_swarm_mention_wake_steering_and_finish_lifecycle(tmp_path: Path) -> None:
    coder_requests: list[dict[str, Any]] = []
    lock = threading.Lock()

    class _SteerHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            msgs = body.get("messages") or []
            sys_content = msgs[0].get("content", "") if msgs else ""

            if "acting as 'Researcher'" in sys_content:
                tool_msgs = [m for m in msgs if m.get("role") == "tool"]
                if not tool_msgs:
                    delta = {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_mention_coder",
                                "type": "function",
                                "function": {
                                    "name": "board_post",
                                    "arguments": json.dumps(
                                        {
                                            "kind": "handoff",
                                            "mentions": ["@Coder"],
                                            "content": "Review auth token flow",
                                        }
                                    ),
                                },
                            }
                        ]
                    }
                else:
                    delta = {"content": "Mention sent"}
            else:
                with lock:
                    coder_requests.append(body)
                    turn_no = len(coder_requests)
                delta = {"content": f"Coder turn {turn_no} complete"}

            sse = (
                f"data: {json.dumps({'choices': [{'delta': delta}]})}\n\n"
                "data: [DONE]\n\n"
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(sse)))
            self.end_headers()
            self.wfile.write(sse)

        def log_message(self, format: str, *args: object) -> None:
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _SteerHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        url = f"http://{srv.server_address[0]}:{srv.server_address[1]}"
        cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
        cluster.nodes["pc"] = _make_node("pc", url, "pc-model")

        app = _make_chat_app(cluster, tmp_path)
        swarm_mgr: SwarmManager = app.state.swarm_mgr
        with TestClient(app) as tc:
            conv_dict = tc.post(
                "/api/chat/conversations",
                json={"title": "Wake & Steer Test", "model": "pc-model", "swarm_enabled": True},
            ).json()
            conv = swarm_mgr.store.get_conversation(conv_dict["id"])
            assert conv is not None

            run = tc.portal.call(swarm_mgr.start_run, conv)
            worker_b = tc.portal.call(
                functools.partial(
                    swarm_mgr.spawn_worker,
                    run_id=run.id,
                    conv=conv,
                    role="Coder",
                    task="Initialize coder context",
                    model="pc-model",
                    node_id="pc",
                    keep_alive=True,
                )
            )
            tc.portal.call(swarm_mgr.wait_agents, run.id, [worker_b.id], 10.0)
            b_rec = swarm_mgr.store.get_swarm_agent(worker_b.id)
            assert b_rec is not None and b_rec.status == "waiting"
            assert len(coder_requests) == 1

            # Researcher posts to board with @Coder mention -> wakes waiting Coder
            worker_a = tc.portal.call(
                functools.partial(
                    swarm_mgr.spawn_worker,
                    run_id=run.id,
                    conv=conv,
                    role="Researcher",
                    task="Notify Coder via board_post",
                    model="pc-model",
                    node_id="pc",
                    keep_alive=False,
                )
            )
            tc.portal.call(swarm_mgr.wait_agents, run.id, [worker_a.id, worker_b.id], 10.0)
            b_after_mention = swarm_mgr.store.get_swarm_agent(worker_b.id)
            assert b_after_mention is not None and b_after_mention.status == "waiting"
            assert b_after_mention.result == "Coder turn 2 complete"
            assert len(coder_requests) == 2
            assert any(
                "[Board handoff from @Researcher]: Review auth token flow" in (m.get("content") or "")
                for m in coder_requests[1]["messages"]
                if m["role"] == "user"
            )

            # Empty steering rejected (400); wrong run rejected (404)
            assert (
                tc.post(
                    f"/api/chat/swarm/{run.id}/agents/{worker_b.id}/message",
                    json={"content": "   "},
                ).status_code
                == 400
            )
            assert (
                tc.post(
                    f"/api/chat/swarm/wrong_run/agents/{worker_b.id}/message",
                    json={"content": "hello"},
                ).status_code
                == 404
            )

            # Direct steering via REST endpoint preserves full history and returns to waiting
            r_steer = tc.post(
                f"/api/chat/swarm/{run.id}/agents/{worker_b.id}/message",
                json={"content": "Add unit tests for token expiry"},
            )
            assert r_steer.status_code == 200
            tc.portal.call(swarm_mgr.wait_agents, run.id, [worker_b.id], 10.0)

            b_after_steer = swarm_mgr.store.get_swarm_agent(worker_b.id)
            assert b_after_steer is not None and b_after_steer.status == "waiting"
            assert b_after_steer.result == "Coder turn 3 complete"
            assert len(coder_requests) == 3

            turn3_msgs = coder_requests[2]["messages"]
            turn3_roles = [m["role"] for m in turn3_msgs]
            assert turn3_roles == ["system", "user", "assistant", "user", "assistant", "user"]
            assert turn3_msgs[1]["content"] == "Initialize coder context"
            assert "[Board handoff from @Researcher]: Review auth token flow" in turn3_msgs[3]["content"]
            assert turn3_msgs[5]["content"] == "Add unit tests for token expiry"

            # Also verify POST /api/chat/swarm/{run_id}/board + GET filtering
            r_board_post = tc.post(
                f"/api/chat/swarm/{run.id}/board",
                json={"content": "Release decision approved", "kind": "decision", "mentions": ["@Coder"]},
            )
            assert r_board_post.status_code == 200
            tc.portal.call(swarm_mgr.wait_agents, run.id, [worker_b.id], 10.0)
            assert len(coder_requests) == 4

            all_posts = tc.get(f"/api/chat/swarm/{run.id}/board").json()
            assert len(all_posts) == 2
            assert all_posts[0]["kind"] == "handoff"
            assert all_posts[0]["mentions"] == ["@Coder"]
            assert all_posts[1]["kind"] == "decision"
            assert all_posts[1]["author_role"] == "User"

            decision_posts = tc.get(
                f"/api/chat/swarm/{run.id}/board", params={"kind": "decision"}
            ).json()
            assert len(decision_posts) == 1
            assert decision_posts[0]["id"] == all_posts[1]["id"]

            since_posts = tc.get(
                f"/api/chat/swarm/{run.id}/board", params={"since_id": all_posts[0]["id"]}
            ).json()
            assert len(since_posts) == 1
            assert since_posts[0]["id"] == all_posts[1]["id"]

            # Clean finish_run terminates keep_alive worker cleanly with zero dangling tasks
            tc.portal.call(swarm_mgr.finish_run, run.id, "done")
            final_b = swarm_mgr.store.get_swarm_agent(worker_b.id)
            assert final_b is not None and final_b.status == "done"
            for aid in (worker_a.id, worker_b.id):
                task = swarm_mgr._tasks[aid]
                assert task.done()
                assert not task.cancelled()
                assert task.exception() is None
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)


def test_swarm_websocket_auth_snapshot_and_live_frames(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    turn_counter = 0
    lock = threading.Lock()

    class _WsHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            nonlocal turn_counter
            length = int(self.headers.get("Content-Length") or "0")
            _ = self.rfile.read(length)
            with lock:
                turn_counter += 1
                n = turn_counter
            sse = (
                f"data: {json.dumps({'choices': [{'delta': {'content': f'WS worker reply #{n}'}}]})}\n\n"
                "data: [DONE]\n\n"
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(sse)))
            self.end_headers()
            self.wfile.write(sse)

        def log_message(self, format: str, *args: object) -> None:
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _WsHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    monkeypatch.setattr(router_mod, "API_KEY", "swarm-ws-secret")
    monkeypatch.setattr(router_mod, "API_KEY_HASH", "")
    old_nodes = dict(router_mod.cluster.nodes)
    old_client = router_mod.cluster._proxy_client
    router_mod.cluster.nodes.clear()
    router_mod.cluster.nodes["pc"] = _make_node(
        "pc", f"http://{srv.server_address[0]}:{srv.server_address[1]}", "pc-model"
    )
    conv_id = ""
    run_id = ""
    swarm_mgr: SwarmManager = router_mod._chat_router.swarm_mgr  # type: ignore[attr-defined]
    auth_headers = {"Authorization": "Bearer swarm-ws-secret"}

    try:
        with TestClient(router_mod.app) as tc:
            router_mod.cluster.nodes.clear()
            router_mod.cluster.nodes["pc"] = _make_node(
                "pc", f"http://{srv.server_address[0]}:{srv.server_address[1]}", "pc-model"
            )
            conv_dict = tc.post(
                "/api/chat/conversations",
                json={"title": "WS Swarm Test", "model": "pc-model", "swarm_enabled": True},
                headers=auth_headers,
            ).json()
            conv_id = conv_dict["id"]
            conv = swarm_mgr.store.get_conversation(conv_id)
            assert conv is not None

            run = tc.portal.call(swarm_mgr.start_run, conv)
            run_id = run.id
            coder = tc.portal.call(
                functools.partial(
                    swarm_mgr.spawn_worker,
                    run_id=run_id,
                    conv=conv,
                    role="Coder",
                    task="Stand by for WS",
                    model="pc-model",
                    node_id="pc",
                    keep_alive=True,
                )
            )
            tc.portal.call(swarm_mgr.wait_agents, run_id, [coder.id], 10.0)
            tc.post(
                f"/api/chat/swarm/{run_id}/board",
                json={"content": "Seeded WS post", "kind": "update"},
                headers=auth_headers,
            )

            # Unauthenticated / wrong-token WebSocket connections must close with 1008
            with (
                pytest.raises(WebSocketDisconnect) as exc_missing,
                tc.websocket_connect(f"/ws/swarm/{run_id}"),
            ):
                pass
            assert exc_missing.value.code == 1008

            with (
                pytest.raises(WebSocketDisconnect) as exc_bad,
                tc.websocket_connect(f"/ws/swarm/{run_id}?token=wrong-token"),
            ):
                pass
            assert exc_bad.value.code == 1008

            # Authenticated WS receives initial snapshot + live board_post + live agent_state
            with tc.websocket_connect(
            f"/ws/swarm/{run_id}",
            headers={"Authorization": "Bearer swarm-ws-secret"},
        ) as ws:
                snap = ws.receive_json()
                assert snap["event"] == "snapshot"
                assert snap["run_id"] == run_id
                assert len(snap["data"]["agents"]) == 1
                assert snap["data"]["agents"][0]["id"] == coder.id
                assert len(snap["data"]["posts"]) == 1
                assert snap["data"]["posts"][0]["content"] == "Seeded WS post"

                r_post = tc.post(
                    f"/api/chat/swarm/{run_id}/board",
                    json={"content": "Live WS board broadcast", "kind": "update"},
                    headers=auth_headers,
                )
                assert r_post.status_code == 200
                board_frame = ws.receive_json()
                assert board_frame["event"] == "board_post"
                assert board_frame["run_id"] == run_id
                assert board_frame["data"]["content"] == "Live WS board broadcast"

                r_steer = tc.post(
                    f"/api/chat/swarm/{run_id}/agents/{coder.id}/message",
                    json={"content": "Run steered WS turn"},
                    headers=auth_headers,
                )
                assert r_steer.status_code == 200
                tc.portal.call(swarm_mgr.wait_agents, run_id, [coder.id], 10.0)

                seen_states: list[dict[str, Any]] = []
                for _ in range(12):
                    frame = ws.receive_json()
                    assert frame["run_id"] == run_id
                    if frame["event"] == "agent_state":
                        seen_states.append(frame)
                        if (
                            frame["agent_id"] == coder.id
                            and frame["data"].get("status") == "waiting"
                            and frame["data"].get("result") == "WS worker reply #2"
                        ):
                            break
                assert any(
                    f["agent_id"] == coder.id and f["data"].get("status") == "running"
                    for f in seen_states
                )
                assert any(
                    f["agent_id"] == coder.id
                    and f["data"].get("status") == "waiting"
                    and f["data"].get("result") == "WS worker reply #2"
                    for f in seen_states
                )

            tc.portal.call(swarm_mgr.finish_run, run_id, "done")
            if conv_id:
                tc.delete(f"/api/chat/conversations/{conv_id}", headers=auth_headers)
                tc.post(
                    "/api/chat/conversations/bulk-permanent-delete",
                    json={"ids": [conv_id]},
                    headers=auth_headers,
                )
    finally:
        router_mod.cluster.nodes.clear()
        router_mod.cluster.nodes.update(old_nodes)
        router_mod.cluster._proxy_client = old_client
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)


def test_swarm_shared_file_write_lock_conflict_and_auto_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws_dir = tmp_path / "ws"
    (ws_dir / "src").mkdir(parents=True)
    (ws_dir / "src" / "app.py").write_text("a\n", encoding="utf-8")

    monkeypatch.setattr(agent_main, "WORKSPACE_ROOT", str(ws_dir))
    monkeypatch.setattr(agent_main, "ENABLE_TOOLS", True)
    monkeypatch.setattr(agent_main, "AGENT_TOKEN", "swarm-lock-tok")
    monkeypatch.setattr(agent_main, "ROUTER_PUBLIC_KEY", None)
    monkeypatch.setattr(agent_main, "ALLOW_UNAUTH_TOOLS", False)

    tool_calls_seen: list[dict[str, Any]] = []
    lock = threading.Lock()

    class _LockLlmHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            msgs = body.get("messages") or []
            sys_content = msgs[0].get("content", "") if msgs else ""
            tool_msgs = [m for m in msgs if m.get("role") == "tool"]

            if "acting as 'CoderA'" in sys_content:
                if not tool_msgs:
                    delta = {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_edit_a",
                                "type": "function",
                                "function": {
                                    "name": "edit_file",
                                    "arguments": json.dumps({"path": "./src/app.py", "target": "a", "replacement": "b"}),
                                },
                            }
                        ]
                    }
                else:
                    delta = {"content": "CoderA holding lock"}
            else:
                if not tool_msgs:
                    delta = {
                        "tool_calls": [
                            {
                                "index": 0,
                                "id": "call_edit_b",
                                "type": "function",
                                "function": {
                                    "name": "edit_file",
                                    "arguments": json.dumps({"path": "src/app.py", "target": "x", "replacement": "y"}),
                                },
                            }
                        ]
                    }
                else:
                    delta = {"content": f"CoderB saw: {tool_msgs[-1]['content']}"}

            sse = f"data: {json.dumps({'choices': [{'delta': delta}]})}\n\ndata: [DONE]\n\n".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(sse)))
            self.end_headers()
            self.wfile.write(sse)

        def log_message(self, format: str, *args: object) -> None:
            return

    def _record_tool_req(request: httpx.Request) -> None:
        if request.url.path == "/tools/execute":
            with lock:
                tool_calls_seen.append(json.loads(request.content.decode("utf-8")))

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _LockLlmHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        url = f"http://{srv.server_address[0]}:{srv.server_address[1]}"
        monkeypatch.setattr(agent_main, "ENGINE_URL", url)
        cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
        cluster.agent_token = "swarm-lock-tok"
        cluster.router_private_key = None
        node = _make_node("pc", url, "pc-model")
        node.agent_url = _AGENT_ORIGIN
        assert node.telemetry is not None
        node.telemetry.node_id = agent_main.NODE_ID
        node.telemetry.workspace_root = str(ws_dir)
        cluster.nodes["pc"] = node

        app = _make_chat_app(
            cluster,
            tmp_path,
            proxy_client_factory=lambda: _make_hybrid_client(on_agent_request=_record_tool_req),
        )
        swarm_mgr: SwarmManager = app.state.swarm_mgr
        with TestClient(app) as tc:
            conv_dict = tc.post(
                "/api/chat/conversations",
                json={
                    "title": "Lock Test",
                    "model": "pc-model",
                    "swarm_enabled": True,
                    "tools_enabled": True,
                    "auto_approve": True,
                },
            ).json()
            conv = swarm_mgr.store.get_conversation(conv_dict["id"])
            assert conv is not None
            run = tc.portal.call(swarm_mgr.start_run, conv)

            coder_a = tc.portal.call(
                functools.partial(
                    swarm_mgr.spawn_worker,
                    run_id=run.id,
                    conv=conv,
                    role="CoderA",
                    task="Edit src/app.py",
                    model="pc-model",
                    node_id="pc",
                    readonly=False,
                    workspace_mode="shared",
                    keep_alive=True,
                )
            )
            tc.portal.call(swarm_mgr.wait_agents, run.id, [coder_a.id], 10.0)
            a_rec = swarm_mgr.store.get_swarm_agent(coder_a.id)
            assert a_rec is not None and a_rec.status == "waiting"
            assert a_rec.held_locks == ["src/app.py"]
            assert (ws_dir / "src" / "app.py").read_text(encoding="utf-8") == "b\n"

            # CoderB attempts to edit same path -> rejected with [LOCK CONFLICT] before hitting agent
            coder_b = tc.portal.call(
                functools.partial(
                    swarm_mgr.spawn_worker,
                    run_id=run.id,
                    conv=conv,
                    role="CoderB",
                    task="Also edit src/app.py",
                    model="pc-model",
                    node_id="pc",
                    readonly=False,
                    workspace_mode="shared",
                    keep_alive=False,
                )
            )
            tc.portal.call(swarm_mgr.wait_agents, run.id, [coder_b.id], 10.0)
            b_rec = swarm_mgr.store.get_swarm_agent(coder_b.id)
            assert b_rec is not None and "[LOCK CONFLICT]" in b_rec.result
            assert "@CoderA" in b_rec.result
            assert len(tool_calls_seen) == 1  # only CoderA reached /tools/execute

            # finish_run releases CoderA's locks cleanly
            tc.portal.call(swarm_mgr.finish_run, run.id, "done")
            a_done = swarm_mgr.store.get_swarm_agent(coder_a.id)
            assert a_done is not None and a_done.held_locks == []
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)


def test_swarm_worktree_aggregation_merge_and_discard_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    subprocess.run(["git", "init"], cwd=ws_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=ws_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=ws_dir, check=True)
    (ws_dir / "shared.py").write_text("base = 0\n", encoding="utf-8")
    subprocess.run(["git", "add", "shared.py"], cwd=ws_dir, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=ws_dir, check=True, capture_output=True)

    monkeypatch.setattr(agent_main, "WORKSPACE_ROOT", str(ws_dir))
    monkeypatch.setattr(agent_main, "ENABLE_TOOLS", True)
    monkeypatch.setattr(agent_main, "AGENT_TOKEN", "swarm-wt-tok")
    monkeypatch.setattr(agent_main, "ROUTER_PUBLIC_KEY", None)

    created_wts: list[str] = []
    merged_wts: list[str] = []
    deleted_wts: list[str] = []
    lock = threading.Lock()

    class _WtLlmHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            _ = self.rfile.read(length)
            sse = b'data: {"choices": [{"delta": {"content": "wt done"}}]}\n\ndata: [DONE]\n\n'
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(sse)))
            self.end_headers()
            self.wfile.write(sse)

        def log_message(self, format: str, *args: object) -> None:
            return

    def _record_wt_req(request: httpx.Request) -> None:
        with lock:
            if request.url.path == "/workspace/worktree/create":
                body = json.loads(request.content.decode("utf-8"))
                created_wts.append(body["agent_id"])
            elif request.url.path == "/workspace/worktree/merge":
                body = json.loads(request.content.decode("utf-8"))
                merged_wts.append(body["agent_id"])
            elif request.method == "DELETE" and request.url.path.startswith("/workspace/worktree/"):
                deleted_wts.append(request.url.path.rsplit("/", 1)[-1])

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _WtLlmHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        url = f"http://{srv.server_address[0]}:{srv.server_address[1]}"
        monkeypatch.setattr(agent_main, "ENGINE_URL", url)
        cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
        cluster.agent_token = "swarm-wt-tok"
        node = _make_node("pc", url, "pc-model")
        node.agent_url = _AGENT_ORIGIN
        assert node.telemetry is not None
        node.telemetry.node_id = agent_main.NODE_ID
        node.telemetry.workspace_root = str(ws_dir)
        cluster.nodes["pc"] = node

        app = _make_chat_app(
            cluster,
            tmp_path,
            proxy_client_factory=lambda: _make_hybrid_client(on_agent_request=_record_wt_req),
        )
        swarm_mgr: SwarmManager = app.state.swarm_mgr
        with TestClient(app) as tc:
            conv_dict = tc.post(
                "/api/chat/conversations",
                json={"title": "WT Swarm", "model": "pc-model", "swarm_enabled": True},
            ).json()
            conv = swarm_mgr.store.get_conversation(conv_dict["id"])
            assert conv is not None
            run = tc.portal.call(swarm_mgr.start_run, conv)
            w1 = tc.portal.call(
                functools.partial(
                    swarm_mgr.spawn_worker,
                    run_id=run.id,
                    conv=conv,
                    role="WtOne",
                    task="Edit in worktree 1",
                    model="pc-model",
                    node_id="pc",
                    readonly=False,
                    workspace_mode="worktree",
                )
            )
            w2 = tc.portal.call(
                functools.partial(
                    swarm_mgr.spawn_worker,
                    run_id=run.id,
                    conv=conv,
                    role="WtTwo",
                    task="Edit in worktree 2",
                    model="pc-model",
                    node_id="pc",
                    readonly=False,
                    workspace_mode="worktree",
                )
            )
            tc.portal.call(swarm_mgr.wait_agents, run.id, [w1.id, w2.id], 10.0)
            assert set(created_wts) == {w1.id, w2.id}

            w1_rec = swarm_mgr.store.get_swarm_agent(w1.id)
            w2_rec = swarm_mgr.store.get_swarm_agent(w2.id)
            assert w1_rec is not None and w1_rec.worktree_subpath
            assert w2_rec is not None and w2_rec.worktree_subpath

            wt1_dir = ws_dir / w1_rec.worktree_subpath
            wt2_dir = ws_dir / w2_rec.worktree_subpath
            (wt1_dir / "shared.py").write_text("base = 1\n", encoding="utf-8")
            (wt1_dir / f"only_{w1.id}.py").write_text("x = 1\n", encoding="utf-8")
            (wt2_dir / "shared.py").write_text("base = 2\n", encoding="utf-8")
            (wt2_dir / f"only_{w2.id}.py").write_text("y = 2\n", encoding="utf-8")

            r_sum = tc.get(f"/api/chat/swarm/{run.id}/worktrees")
            assert r_sum.status_code == 200
            items = r_sum.json()["items"]
            assert len(items) == 2
            assert all("shared.py" in it["overlaps"] for it in items)

            r_m = tc.post(f"/api/chat/swarm/{run.id}/worktrees/{w1.id}/merge")
            assert r_m.status_code == 200 and r_m.json()["ok"] is True
            assert merged_wts == [w1.id]
            assert (ws_dir / f"only_{w1.id}.py").is_file()

            r_d = tc.delete(f"/api/chat/swarm/{run.id}/worktrees/{w2.id}")
            assert r_d.status_code == 200 and r_d.json()["ok"] is True
            assert deleted_wts == [w2.id]
            assert not wt2_dir.exists()
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)


def test_swarm_lock_path_canonicalization(tmp_path: Path) -> None:
    from backend.router.swarm import SwarmManager

    assert SwarmManager._norm_lock_path("README.md") == "README.md"
    assert SwarmManager._norm_lock_path("src/../README.md") == "README.md"
    assert SwarmManager._norm_lock_path("./src//app.py") == "src/app.py"
    assert SwarmManager._norm_lock_path("src\\sub\\..\\app.py") == "src/app.py"
    assert SwarmManager._norm_lock_path(".") == ""

    real_file = tmp_path / "real.py"
    real_file.write_text("x = 1\n", encoding="utf-8")
    link_file = tmp_path / "alias.py"
    try:
        link_file.symlink_to(real_file)
    except OSError:
        return  # Windows without symlink privilege
    assert SwarmManager._norm_lock_path("alias.py", workspace_root=tmp_path) == "real.py"


def test_acquire_file_lock_blocks_aliased_path(tmp_path: Path) -> None:
    from backend.shared.models import ConversationCreate

    cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
    store = ChatStore(tmp_path / "lock.db")
    mgr = SwarmManager(
        cluster=cluster,
        store=store,
        pending_approvals={},
        approval_checker=lambda *a, **kw: False,
        adjust_reasoning_fn=lambda *a, **kw: None,
        mcp_caller=lambda *a, **kw: None,
    )
    conv = store.create_conversation(
        ConversationCreate(title="Lock Conv", model="pc-model", swarm_enabled=True)
    )
    run = store.create_swarm_run(conv.id)
    a1 = store.create_swarm_agent(
        run_id=run.id,
        conversation_id=conv.id,
        role="CoderA",
        task="Write README",
        model="pc-model",
        node_id="pc",
        readonly=False,
    )
    a2 = store.create_swarm_agent(
        run_id=run.id,
        conversation_id=conv.id,
        role="CoderB",
        task="Write README also",
        model="pc-model",
        node_id="pc",
        readonly=False,
    )

    async def _run_test() -> None:
        ok1, owner1 = await mgr.acquire_file_lock(run.id, a1.id, "README.md")
        assert ok1 is True
        assert owner1 is None

        ok2, owner2 = await mgr.acquire_file_lock(run.id, a2.id, "src/../README.md")
        assert ok2 is False
        assert owner2 is not None
        assert owner2.id == a1.id

    asyncio.run(_run_test())
