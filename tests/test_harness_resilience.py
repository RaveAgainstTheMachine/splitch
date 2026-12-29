"""Spec-first acceptance tests for Splitch v0.73.0 Harness Resilience Sprint (HR-1 through HR-6).

Follows AGENTS.md §4 strictly:
  - Zero standard-lib mock imports.
  - Zero `monkeypatch.setattr` on internal `backend.*` functions/methods.
  - Uses real `backend.agent.main:app`, real `TestClient`, real loopback `uvicorn`,
    real temporary git repos, real SQLite WAL databases, and a real loopback HTTP
    server solely for stubbing the external LLM upstream.
"""

from __future__ import annotations

import copy
import json
import re
import socket
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.agent import main as agent_main
from backend.agent.tools import _apply_resilient_edit, exec_fs_tool
from backend.router.chat_api import ChatStore, build_chat_router
from backend.router.config import SplitchConfig
from backend.router.telemetry import ClusterState
from backend.shared.log_compressor import (
    decay_stale_tool_outputs,
    default_raw_output_store,
)
from backend.shared.models import (
    AliasConfig,
    ArtifactRecord,
    GitCheckpointCreateRequest,
    GitCheckpointCreateResponse,
    GitCheckpointRestoreRequest,
    GitCheckpointRestoreResponse,
    LoadedModel,
    NodeStatus,
    NodeTelemetry,
    ToolExecRequest,
)
from backend.shared.tool_arg_repair import ToolArgParseResult, parse_and_repair_tool_args

AGENT_TOK = "hr-test-agent-token"
AGENT_HEADERS = {"Authorization": f"Bearer {AGENT_TOK}"}


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _parse_sse_events(raw_text: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    cur_event = ""
    for line in raw_text.splitlines():
        if line.startswith("event:"):
            cur_event = line[len("event:") :].strip()
        elif line.startswith("data:"):
            payload_str = line[len("data:") :].strip()
            if payload_str and payload_str != "[DONE]":
                try:
                    data = json.loads(payload_str)
                except json.JSONDecodeError:
                    data = {"raw": payload_str}
                events.append((cur_event, data))
            cur_event = ""
    return events


def _init_git_repo(repo_dir: Path) -> str:
    subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "hr@example.com"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "HR Tester"], cwd=repo_dir, check=True)
    (repo_dir / "README.md").write_text("# HR Repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)
    return (
        subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repo_dir,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
    )


def _sse_tool_call_response(
    tool_calls: list[tuple[str, str, str]],
) -> list[dict[str, Any]]:
    """Build OpenAI SSE delta chunks for one or more `(id, name, arguments_json)` calls."""
    deltas: list[dict[str, Any]] = []
    for idx, (tc_id, name, args_str) in enumerate(tool_calls):
        deltas.append(
            {
                "choices": [
                    {
                        "index": 0,
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": idx,
                                    "id": tc_id,
                                    "type": "function",
                                    "function": {"name": name, "arguments": args_str},
                                }
                            ]
                        },
                        "finish_reason": None,
                    }
                ]
            }
        )
    deltas.append(
        {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]}
    )
    return deltas


def _sse_text_response(text: str) -> list[dict[str, Any]]:
    return [
        {
            "choices": [
                {"index": 0, "delta": {"content": text}, "finish_reason": None}
            ]
        },
        {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
    ]


@contextmanager
def _start_llm_stub_server(
    handler_fn: Callable[[int, dict[str, Any]], list[dict[str, Any]]],
) -> Iterator[int]:
    """Spin up a real loopback HTTP server mocking an external OpenAI-compatible LLM."""
    counter = {"n": 0}
    lock = threading.Lock()
    port = _free_port()

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            with lock:
                round_idx = counter["n"]
                counter["n"] += 1
            chunks = handler_fn(round_idx, body)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            for ch in chunks:
                self.wfile.write(f"data: {json.dumps(ch)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", port), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield port
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


@contextmanager
def _start_agent_uvicorn(
    workspace_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    llm_port: int | None = None,
) -> Iterator[str]:
    """Run the real `backend.agent.main:app` on a loopback uvicorn port."""
    monkeypatch.setattr(agent_main, "WORKSPACE_ROOT", str(workspace_root))
    monkeypatch.setattr(agent_main, "AGENT_TOKEN", AGENT_TOK)
    monkeypatch.setattr(agent_main, "ENABLE_TOOLS", True)
    monkeypatch.setattr(agent_main, "NODE_ID", "hr-node")
    if llm_port is not None:
        monkeypatch.setattr(agent_main, "ENGINE_URL", f"http://127.0.0.1:{llm_port}")

    port = _free_port()
    cfg = uvicorn.Config(
        agent_main.app,
        host="127.0.0.1",
        port=port,
        log_level="error",
        access_log=False,
        lifespan="off",
    )
    server = uvicorn.Server(cfg)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    url = f"http://127.0.0.1:{port}"
    deadline = time.time() + 15.0
    ready = False
    while time.time() < deadline:
        if not thread.is_alive():
            break
        if server.started:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                    ready = True
                    break
            except OSError:
                pass
        time.sleep(0.05)
    if not ready:
        server.should_exit = True
        thread.join(timeout=3)
        raise RuntimeError(f"Test agent uvicorn failed to start on {url}")
    try:
        yield url
    finally:
        server.should_exit = True
        thread.join(timeout=5)


@contextmanager
def _build_router_client(
    tmp_path: Path,
    *,
    llm_port: int,
    agent_url: str = "http://127.0.0.1:9",
) -> Iterator[tuple[TestClient, ChatStore, ClusterState]]:
    agent_main.ENGINE_URL = f"http://127.0.0.1:{llm_port}"
    cfg = SplitchConfig(
        aliases=[
            AliasConfig(
                alias="fast", primary_node="hr-node", primary_model="hr-model"
            )
        ],
        agent_token=AGENT_TOK,
    )
    cluster = ClusterState(cfg)
    cluster.agent_token = AGENT_TOK
    cluster.nodes["hr-node"] = NodeStatus(
        node_id="hr-node",
        display_name="HR Node",
        agent_url=agent_url,
        engine_url=f"http://127.0.0.1:{llm_port}",
        online=True,
        telemetry=NodeTelemetry(
            node_id="hr-node",
            platform="linux",
            timestamp=time.time(),
            online=True,
            engine_healthy=True,
            engine_url=f"http://127.0.0.1:{llm_port}",
            tools_enabled=True,
            workspace_root=str(tmp_path),
            models=[
                LoadedModel(
                    id="hr-model",
                    status="loaded",
                    capabilities=["chat", "tools"],
                )
            ],
        ),
    )
    data_dir = tmp_path / ".router_data"
    skills_dir = tmp_path / ".router_skills"
    data_dir.mkdir(parents=True, exist_ok=True)
    skills_dir.mkdir(parents=True, exist_ok=True)

    @asynccontextmanager
    async def _lifespan(_app: FastAPI):
        saved_node = cluster.nodes["hr-node"].model_copy(deep=True)
        await cluster.start()
        cluster.nodes["hr-node"] = saved_node
        try:
            yield
        finally:
            await cluster.stop()

    app = FastAPI(lifespan=_lifespan)
    app.include_router(build_chat_router(cluster, data_dir, skills_dir))
    store = ChatStore(data_dir / "chats.db")
    with TestClient(app) as tc:
        yield tc, store, cluster


# ---------------------------------------------------------------------------
# HR-1: Resilient Multi-Pass edit_file
# ---------------------------------------------------------------------------


def test_hr1_exact_match_and_line_range(tmp_path: Path) -> None:
    src = "alpha = 1\nbeta = 2\nalpha = 1\ngamma = 3\n"
    ok, new_text, mode, msg = _apply_resilient_edit(
        src, "alpha = 1", "alpha = 99", start_line=3, end_line=4
    )
    assert ok is True
    assert mode == "exact"
    assert new_text == "alpha = 1\nbeta = 2\nalpha = 99\ngamma = 3\n"
    assert msg

    f = tmp_path / "sample.py"
    f.write_text(src, encoding="utf-8")
    res = exec_fs_tool(
        ToolExecRequest(
            tool="edit_file",
            arguments={
                "path": "sample.py",
                "target": "alpha = 1",
                "replacement": "alpha = 42",
                "start_line": 1,
                "end_line": 2,
            },
        ),
        str(tmp_path),
    )
    assert res.ok is True
    assert f.read_text(encoding="utf-8") == "alpha = 42\nbeta = 2\nalpha = 1\ngamma = 3\n"


def test_hr1_ambiguous_match_and_replace_all() -> None:
    src = "x = 1\ny = 2\nx = 1\n"
    ok, unchanged, _mode, msg = _apply_resilient_edit(
        src, "x = 1", "x = 2", replace_all=False
    )
    assert ok is False
    assert unchanged == src
    assert "Ambiguous" in msg

    ok_all, updated, mode_all, _msg_all = _apply_resilient_edit(
        src, "x = 1", "x = 2", replace_all=True
    )
    assert ok_all is True
    assert mode_all == "exact"
    assert updated == "x = 2\ny = 2\nx = 2\n"


def test_hr1_rstrip_crlf_preservation_and_ambiguity() -> None:
    src = "def foo():   \r\n    return 1\t\r\n\r\ndef bar():\r\n    return 2\r\n"
    target = "def foo():\n    return 1"
    replacement = "def foo():\n    return 99"
    ok, new_text, mode, _msg = _apply_resilient_edit(src, target, replacement)
    assert ok is True
    assert mode == "rstrip"
    assert "\r\n" in new_text
    assert "return 99\r\n" in new_text
    assert "def bar():\r\n    return 2\r\n" in new_text

    dup = "def f():  \r\n    return 1\r\ndef f():\t\r\n    return 1\r\n"
    ok_dup, _same, _mode_dup, msg_dup = _apply_resilient_edit(
        dup, "def f():\n    return 1", "def f():\n    return 2"
    )
    assert ok_dup is False
    assert "Ambiguous" in msg_dup

    ok_dup_all, new_dup, _m, _msg2 = _apply_resilient_edit(
        dup,
        "def f():\n    return 1",
        "def f():\n    return 2",
        replace_all=True,
    )
    assert ok_dup_all is True
    assert new_dup.count("return 2") == 2


def test_hr1_indent_flex_reindent_and_ambiguity() -> None:
    src = (
        "class Demo:\n"
        "    def run(self):\n"
        "        value = compute_alpha()\n"
        "        return value + 1\n"
    )
    target = "value = compute_alpha()\nreturn value + 1"
    replacement = "value = compute_beta()\nreturn value + 2"
    ok, new_text, mode, _msg = _apply_resilient_edit(src, target, replacement)
    assert ok is True
    assert mode == "indent_flex"
    assert (
        "        value = compute_beta()\n"
        "        return value + 2\n"
    ) in new_text

    dup = (
        "def a():\n"
        "    step_one_call()\n"
        "    step_two_call()\n"
        "def b():\n"
        "        step_one_call()\n"
        "        step_two_call()\n"
    )
    ok_amb, _same, _mode_amb, msg_amb = _apply_resilient_edit(
        dup,
        "step_one_call()\nstep_two_call()",
        "step_three_call()",
    )
    assert ok_amb is False
    assert "Ambiguous" in msg_amb

    ok_all, updated, _m_all, _msg_all = _apply_resilient_edit(
        dup,
        "step_one_call()\nstep_two_call()",
        "step_three_call()",
        replace_all=True,
    )
    assert ok_all is True
    assert updated.count("step_three_call()") == 2


def test_hr1_miss_diagnostic_includes_nearest_lines() -> None:
    src = (
        "import os\n"
        "def process_items(items):\n"
        "    total = 0\n"
        "    for item in items:\n"
        "        total += item.price\n"
        "    return total\n"
        "def unrelated():\n"
        "    return None"
    )
    target = "def process_items(items):\n    total = 1\n    for item in items:\n        total += item.cost"
    ok, unchanged, _mode, msg = _apply_resilient_edit(src, target, "pass")
    assert ok is False
    assert unchanged == src
    # Diagnostic should include numbered nearest lines (e.g. L2 or 2:)
    assert re.search(r"(?:L\d+|\b\d+:)", msg) is not None
    assert "process_items" in msg


# ---------------------------------------------------------------------------
# HR-2: Deterministic Tool-Argument JSON Repair
# ---------------------------------------------------------------------------


def test_hr2_empty_and_valid_inputs() -> None:
    for empty in (None, "", "   \n\t "):
        res = parse_and_repair_tool_args(empty)
        assert isinstance(res, ToolArgParseResult)
        assert res.ok is True
        assert res.args == {}
        assert res.repaired is False
        assert res.error is None

    res_dict = parse_and_repair_tool_args({"path": "a.py"})
    assert res_dict.ok is True
    assert res_dict.args == {"path": "a.py"}
    assert res_dict.repaired is False

    res_str = parse_and_repair_tool_args('{"path": "a.py", "n": 2}')
    assert res_str.ok is True
    assert res_str.args == {"path": "a.py", "n": 2}
    assert res_str.repaired is False


def test_hr2_repairs_fences_commas_control_chars_truncation_and_pydict() -> None:
    r_fence = parse_and_repair_tool_args('```json\n{"path": "x.py"}\n```')
    assert r_fence.ok is True and r_fence.repaired is True
    assert r_fence.args == {"path": "x.py"}

    r_comma = parse_and_repair_tool_args('{"items": [1, 2,], "ok": true,}')
    assert r_comma.ok is True and r_comma.repaired is True
    assert r_comma.args == {"items": [1, 2], "ok": True}

    r_ctrl = parse_and_repair_tool_args('{"content": "line1\nline2\tindented\r"}')
    assert r_ctrl.ok is True and r_ctrl.repaired is True
    assert r_ctrl.args["content"] == "line1\nline2\tindented\r"

    r_trunc = parse_and_repair_tool_args('{"path": "a.py", "content": "hello')
    assert r_trunc.ok is True and r_trunc.repaired is True
    assert r_trunc.args["path"] == "a.py"
    assert r_trunc.args["content"] == "hello"

    r_py = parse_and_repair_tool_args("{'flag': True, 'none_val': None, 'off': False}")
    assert r_py.ok is True and r_py.repaired is True
    assert r_py.args == {"flag": True, "none_val": None, "off": False}


def test_hr2_schema_type_coercion() -> None:
    schema = {
        "function": {
            "parameters": {
                "properties": {
                    "start_line": {"type": "integer"},
                    "temperature": {"type": "number"},
                    "replace_all": {"type": "boolean"},
                    "dry_run": {"type": "boolean"},
                }
            }
        }
    }
    res = parse_and_repair_tool_args(
        '{"start_line": "42", "temperature": "3.5", "replace_all": "true", "dry_run": "false"}',
        tool_schema=schema,
    )
    assert res.ok is True
    assert res.args["start_line"] == 42 and type(res.args["start_line"]) is int
    assert res.args["temperature"] == 3.5 and isinstance(res.args["temperature"], float)
    assert res.args["replace_all"] is True
    assert res.args["dry_run"] is False


def test_hr2_unrepairable_and_non_dict_errors() -> None:
    schema = {
        "function": {
            "parameters": {
                "properties": {
                    "path": {"type": "string"},
                    "start_line": {"type": "integer"},
                }
            }
        }
    }
    for bad in ("[1, 2]", '"{broken', "{not valid json at all :::"):
        res = parse_and_repair_tool_args(bad, tool_schema=schema)
        assert res.ok is False
        assert res.error and len(res.error) > 0
        assert "path" in res.error
        assert "start_line" in res.error


def test_hr2_stream_chat_events_rejects_unrepairable_args(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _llm(round_idx: int, _body: dict[str, Any]) -> list[dict[str, Any]]:
        if round_idx == 0:
            return _sse_tool_call_response([("tc1", "read_file", "{broken_json")])
        return _sse_text_response("Recovered after bad tool args.")

    with (
        _start_agent_uvicorn(tmp_path, monkeypatch) as agent_url,
        _start_llm_stub_server(_llm) as llm_port,
        _build_router_client(tmp_path, llm_port=llm_port, agent_url=agent_url)
        as (tc, _store, _cluster),
    ):
        conv = tc.post("/api/chat/conversations", json={"title": "HR2"}).json()
        resp = tc.post(
            f"/api/chat/conversations/{conv['id']}/send",
            json={"content": "Read broken"},
        )
        assert resp.status_code == 200
        events = _parse_sse_events(resp.text)
        tr_events = [d for ev, d in events if ev == "tool_result"]
        assert len(tr_events) == 1
        assert tr_events[0]["ok"] is False
        assert "Missing 'path'" not in str(tr_events[0].get("output", ""))


# ---------------------------------------------------------------------------
# HR-3: Parallel Read-Only Tool Fan-Out
# ---------------------------------------------------------------------------


def test_hr3_parallel_readonly_constant_and_order_preservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from backend.router.chat_stream_runner import PARALLEL_READONLY_TOOLS

    assert PARALLEL_READONLY_TOOLS == frozenset(
        {
            "list_dir",
            "read_file",
            "grep_search",
            "memory_search",
            "vault_search",
            "vault_read",
            "web_search",
            "list_agents",
        }
    )

    for name in ("a.txt", "b.txt", "c.txt"):
        (tmp_path / name).write_text(f"CONTENT_{name}\n", encoding="utf-8")

    def _llm(round_idx: int, _body: dict[str, Any]) -> list[dict[str, Any]]:
        if round_idx == 0:
            return _sse_tool_call_response(
                [
                    ("tc_a", "read_file", json.dumps({"path": "a.txt"})),
                    ("tc_b", "read_file", json.dumps({"path": "b.txt"})),
                    ("tc_c", "read_file", json.dumps({"path": "c.txt"})),
                ]
            )
        return _sse_text_response("Done reading.")

    with (
        _start_agent_uvicorn(tmp_path, monkeypatch) as agent_url,
        _start_llm_stub_server(_llm) as llm_port,
        _build_router_client(tmp_path, llm_port=llm_port, agent_url=agent_url)
        as (tc, store, _cluster),
    ):
        conv = tc.post(
            "/api/chat/conversations",
            json={"title": "HR3 Parallel", "auto_approve": True},
        ).json()
        resp = tc.post(
            f"/api/chat/conversations/{conv['id']}/send",
            json={"content": "Read all three"},
        )
        assert resp.status_code == 200
        events = _parse_sse_events(resp.text)
        tr_events = [d for ev, d in events if ev == "tool_result"]
        assert [d.get("id") for d in tr_events] == ["tc_a", "tc_b", "tc_c"]
        assert "CONTENT_a.txt" in tr_events[0]["output"]
        assert "CONTENT_b.txt" in tr_events[1]["output"]
        assert "CONTENT_c.txt" in tr_events[2]["output"]

        msgs = [m for m in store.list_messages(conv["id"]) if m.role == "tool"]
        assert [m.tool_call_id for m in msgs] == ["tc_a", "tc_b", "tc_c"]


def test_hr3_mixed_sequence_keeps_edit_as_barrier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target_file = tmp_path / "barrier.txt"
    target_file.write_text("OLD_STATE\n", encoding="utf-8")

    def _llm(round_idx: int, _body: dict[str, Any]) -> list[dict[str, Any]]:
        if round_idx == 0:
            return _sse_tool_call_response(
                [
                    ("tc_r1", "read_file", json.dumps({"path": "barrier.txt"})),
                    (
                        "tc_e",
                        "edit_file",
                        json.dumps(
                            {
                                "path": "barrier.txt",
                                "target": "OLD_STATE",
                                "replacement": "NEW_STATE",
                            }
                        ),
                    ),
                    ("tc_r2", "read_file", json.dumps({"path": "barrier.txt"})),
                ]
            )
        return _sse_text_response("Barrier verified.")

    with (
        _start_agent_uvicorn(tmp_path, monkeypatch) as agent_url,
        _start_llm_stub_server(_llm) as llm_port,
        _build_router_client(tmp_path, llm_port=llm_port, agent_url=agent_url)
        as (tc, _store, _cluster),
    ):
        conv = tc.post(
            "/api/chat/conversations",
            json={"title": "HR3 Barrier", "auto_approve": True},
        ).json()
        resp = tc.post(
            f"/api/chat/conversations/{conv['id']}/send",
            json={"content": "Read edit read"},
        )
        assert resp.status_code == 200
        tr_events = [d for ev, d in _parse_sse_events(resp.text) if ev == "tool_result"]
        assert [d.get("id") for d in tr_events] == ["tc_r1", "tc_e", "tc_r2"]
        assert "OLD_STATE" in tr_events[0]["output"]
        assert tr_events[1]["ok"] is True
        assert "NEW_STATE" in tr_events[2]["output"]


def test_hr3_tainted_web_search_remains_approval_gated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "secret_note.txt").write_text("local data\n", encoding="utf-8")

    def _llm(round_idx: int, _body: dict[str, Any]) -> list[dict[str, Any]]:
        if round_idx == 0:
            return _sse_tool_call_response(
                [
                    ("tc_r", "read_file", json.dumps({"path": "secret_note.txt"})),
                    ("tc_ws", "web_search", json.dumps({"query": "splitch test"})),
                ]
            )
        return _sse_text_response("Done.")

    with (
        _start_agent_uvicorn(tmp_path, monkeypatch) as agent_url,
        _start_llm_stub_server(_llm) as llm_port,
        _build_router_client(tmp_path, llm_port=llm_port, agent_url=agent_url)
        as (tc, _store, _cluster),
    ):
        conv = tc.post(
            "/api/chat/conversations",
            json={
                "title": "HR3 Taint",
                "web_search_enabled": True,
                "auto_approve": False,
            },
        ).json()
        # Run stream in a thread with a short timeout; expect approval_required SSE
        events_seen: list[tuple[str, dict[str, Any]]] = []
        done = threading.Event()

        def _run() -> None:
            with tc.stream(
                "POST",
                f"/api/chat/conversations/{conv['id']}/send",
                json={"content": "Read note then search"},
            ) as resp:
                cur_ev = ""
                for line in resp.iter_lines():
                    if line.startswith("event:"):
                        cur_ev = line[len("event:") :].strip()
                    elif line.startswith("data:"):
                        payload = line[len("data:") :].strip()
                        if payload and payload != "[DONE]":
                            ev_data = json.loads(payload)
                            events_seen.append((cur_ev, ev_data))
                            if cur_ev == "approval_required":
                                # Deny so the stream finishes cleanly
                                tc.post(
                                    f"/api/chat/approvals/{ev_data['approval_id']}",
                                    json={"approved": False},
                                )
                        cur_ev = ""
            done.set()

        t = threading.Thread(target=_run, daemon=True)
        t.start()
        assert done.wait(timeout=10), "Stream hung waiting on approval gate"
        assert any(ev == "approval_required" for ev, _ in events_seen)


# ---------------------------------------------------------------------------
# HR-4: Mid-Loop Rolling Tool-Output Decay
# ---------------------------------------------------------------------------


def test_hr4_below_threshold_untouched() -> None:
    msgs = [
        {"role": "assistant", "tool_calls": [{"id": "1"}]},
        {"role": "tool", "tool_call_id": "1", "content": "short output"},
    ]
    out, count = decay_stale_tool_outputs(msgs, trigger_total_chars=24_000)
    assert count == 0
    assert out == msgs


def test_hr4_decays_stale_rounds_archives_and_does_not_mutate() -> None:
    big_lines = [f"line-{i}: payload data for testing decay" for i in range(120)]
    big_text = "\n".join(big_lines)
    assert len(big_text) > 1500

    recent_text = "R" * 1800
    messages = [
        {"role": "user", "content": "start"},
        {"role": "assistant", "tool_calls": [{"id": "old1"}]},
        {"role": "tool", "tool_call_id": "old1", "content": big_text},
        {"role": "assistant", "tool_calls": [{"id": "rec1"}]},
        {"role": "tool", "tool_call_id": "rec1", "content": recent_text},
        {"role": "assistant", "tool_calls": [{"id": "rec2"}]},
        {"role": "tool", "tool_call_id": "rec2", "content": recent_text},
    ]
    snapshot = copy.deepcopy(messages)

    decayed, count = decay_stale_tool_outputs(
        messages,
        keep_recent_rounds=2,
        trigger_total_chars=5_000,
        per_msg_threshold=1_500,
    )
    assert count == 1
    # Input never mutated in place
    assert messages == snapshot

    old_decayed = decayed[2]["content"]
    assert len(old_decayed) < len(big_text)
    for first_line in big_lines[:3]:
        assert first_line in old_decayed
    for last_line in big_lines[-2:]:
        assert last_line in old_decayed
    m = re.search(r"raw_id=([a-f0-9]+)", old_decayed)
    assert m is not None, f"Missing raw_id in decayed output: {old_decayed}"
    assert "[decayed:" in old_decayed
    assert default_raw_output_store.get(m.group(1)) == big_text

    # Recent 2 rounds remain intact
    assert decayed[4]["content"] == recent_text
    assert decayed[6]["content"] == recent_text


# ---------------------------------------------------------------------------
# HR-5: Per-Turn Ephemeral Git Checkpoints & Undo Turn
# ---------------------------------------------------------------------------


def test_hr5_checkpoint_create_non_destructive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    head = _init_git_repo(tmp_path)
    (tmp_path / "README.md").write_text("# Dirty pre-turn\n", encoding="utf-8")
    (tmp_path / "preexisting.txt").write_text("keep me\n", encoding="utf-8")

    monkeypatch.setattr(agent_main, "WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setattr(agent_main, "AGENT_TOKEN", AGENT_TOK)
    monkeypatch.setattr(agent_main, "ENABLE_TOOLS", True)
    tc = TestClient(agent_main.app)

    r = tc.post(
        "/workspace/git/checkpoint/create",
        headers=AGENT_HEADERS,
        json=GitCheckpointCreateRequest(subpath="").model_dump(),
    )
    assert r.status_code == 200
    data = GitCheckpointCreateResponse.model_validate(r.json())
    assert data.ok is True
    assert data.is_git_repo is True
    assert data.head_sha == head
    assert data.stash_sha != ""
    assert "preexisting.txt" in data.existing_untracked

    # Working tree and git stash list untouched
    assert (tmp_path / "README.md").read_text(encoding="utf-8") == "# Dirty pre-turn\n"
    assert (tmp_path / "preexisting.txt").read_text(encoding="utf-8") == "keep me\n"
    stash_list = subprocess.run(
        ["git", "stash", "list"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert stash_list.strip() == ""


def test_hr5_checkpoint_restore_preserves_preexisting_and_backs_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_git_repo(tmp_path)
    tracked = tmp_path / "README.md"
    tracked.write_text("# Pre-turn dirty\n", encoding="utf-8")
    pre_untracked = tmp_path / "pre.txt"
    pre_untracked.write_text("preexisting\n", encoding="utf-8")

    monkeypatch.setattr(agent_main, "WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setattr(agent_main, "AGENT_TOKEN", AGENT_TOK)
    monkeypatch.setattr(agent_main, "ENABLE_TOOLS", True)
    tc = TestClient(agent_main.app)

    cr = GitCheckpointCreateResponse.model_validate(
        tc.post("/workspace/git/checkpoint/create", headers=AGENT_HEADERS, json={}).json()
    )

    # Simulate turn mutations
    tracked.write_text("# Turn edited\n", encoding="utf-8")
    turn_created = tmp_path / "turn_new.txt"
    turn_created.write_text("created during turn\n", encoding="utf-8")

    rr = tc.post(
        "/workspace/git/checkpoint/restore",
        headers=AGENT_HEADERS,
        json=GitCheckpointRestoreRequest(
            head_sha=cr.head_sha,
            stash_sha=cr.stash_sha,
            touched_files=["README.md", "turn_new.txt"],
            existing_untracked=cr.existing_untracked,
        ).model_dump(),
    )
    assert rr.status_code == 200
    res = GitCheckpointRestoreResponse.model_validate(rr.json())
    assert res.ok is True
    assert res.backup_stash_sha != ""
    assert tracked.read_text(encoding="utf-8") == "# Pre-turn dirty\n"
    assert not turn_created.exists()
    assert pre_untracked.read_text(encoding="utf-8") == "preexisting\n"


def test_hr5_checkpoint_restore_head_moved_409(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_git_repo(tmp_path)
    monkeypatch.setattr(agent_main, "WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setattr(agent_main, "AGENT_TOKEN", AGENT_TOK)
    monkeypatch.setattr(agent_main, "ENABLE_TOOLS", True)
    tc = TestClient(agent_main.app)

    cr = GitCheckpointCreateResponse.model_validate(
        tc.post("/workspace/git/checkpoint/create", headers=AGENT_HEADERS, json={}).json()
    )

    # Advance HEAD
    (tmp_path / "next.txt").write_text("next\n", encoding="utf-8")
    subprocess.run(["git", "add", "next.txt"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-m", "advance"], cwd=tmp_path, check=True, capture_output=True)

    rr = tc.post(
        "/workspace/git/checkpoint/restore",
        headers=AGENT_HEADERS,
        json=GitCheckpointRestoreRequest(
            head_sha=cr.head_sha,
            stash_sha=cr.stash_sha,
            touched_files=["next.txt"],
            existing_untracked=cr.existing_untracked,
            force=False,
        ).model_dump(),
    )
    assert rr.status_code == 409


def test_hr5_checkpoint_restore_blocks_traversal_and_git_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_git_repo(tmp_path)
    monkeypatch.setattr(agent_main, "WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setattr(agent_main, "AGENT_TOKEN", AGENT_TOK)
    monkeypatch.setattr(agent_main, "ENABLE_TOOLS", True)
    tc = TestClient(agent_main.app)

    cr = GitCheckpointCreateResponse.model_validate(
        tc.post("/workspace/git/checkpoint/create", headers=AGENT_HEADERS, json={}).json()
    )

    for bad_path in ("../outside.txt", ".git/config"):
        rr = tc.post(
            "/workspace/git/checkpoint/restore",
            headers=AGENT_HEADERS,
            json=GitCheckpointRestoreRequest(
                head_sha=cr.head_sha,
                stash_sha=cr.stash_sha,
                touched_files=[bad_path],
                existing_untracked=cr.existing_untracked,
            ).model_dump(),
        )
        assert rr.status_code == 403, f"Expected 403 for {bad_path}, got {rr.status_code}"


def test_hr5_router_undo_turn_end_to_end_and_double_undo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_git_repo(tmp_path)
    tracked = tmp_path / "README.md"
    tracked.write_text("# Original\n", encoding="utf-8")

    def _llm(round_idx: int, _body: dict[str, Any]) -> list[dict[str, Any]]:
        if round_idx == 0:
            return _sse_tool_call_response(
                [
                    (
                        "tc_e",
                        "edit_file",
                        json.dumps(
                            {
                                "path": "README.md",
                                "target": "# Original",
                                "replacement": "# Modified",
                            }
                        ),
                    ),
                    (
                        "tc_w",
                        "write_file",
                        json.dumps({"path": "created.txt", "content": "temp\n"}),
                    ),
                ]
            )
        return _sse_text_response("Made edits.")

    with (
        _start_agent_uvicorn(tmp_path, monkeypatch) as agent_url,
        _start_llm_stub_server(_llm) as llm_port,
        _build_router_client(tmp_path, llm_port=llm_port, agent_url=agent_url)
        as (tc, store, _cluster),
    ):
        conv = tc.post(
            "/api/chat/conversations",
            json={"title": "HR5 Undo", "auto_approve": True},
        ).json()
        resp = tc.post(
            f"/api/chat/conversations/{conv['id']}/send",
            json={"content": "Modify files"},
        )
        assert resp.status_code == 200
        assert tracked.read_text(encoding="utf-8") == "# Modified\n"
        assert (tmp_path / "created.txt").exists()

        # Find final assistant message carrying turn_checkpoint
        asst_msgs = [
            m
            for m in store.list_messages(conv["id"])
            if m.role == "assistant" and m.meta.get("turn_checkpoint")
        ]
        assert len(asst_msgs) >= 1
        target_msg = asst_msgs[-1]

        u1 = tc.post(
            f"/api/chat/conversations/{conv['id']}/messages/{target_msg.id}/undo-turn"
        )
        assert u1.status_code == 200
        assert tracked.read_text(encoding="utf-8") == "# Original\n"
        assert not (tmp_path / "created.txt").exists()

        refreshed = next(
            m for m in store.list_messages(conv["id"]) if m.id == target_msg.id
        )
        assert refreshed.meta["turn_checkpoint"]["undone"] is True

        # Double undo rejected cleanly
        u2 = tc.post(
            f"/api/chat/conversations/{conv['id']}/messages/{target_msg.id}/undo-turn"
        )
        assert u2.status_code in (400, 409)


# ---------------------------------------------------------------------------
# HR-6: State-Triggered Post-Task Walkthroughs
# ---------------------------------------------------------------------------


def test_hr6_walkthrough_is_valid_artifact_kind() -> None:
    now = time.time()
    rec = ArtifactRecord(
        id="art1",
        conversation_id="conv1",
        slug="walkthrough.md",
        title="Walkthrough",
        kind="walkthrough",
        content="# Done\n",
        created_at=now,
        updated_at=now,
    )
    assert rec.kind == "walkthrough"


def test_hr6_update_steps_walkthrough_recommended_gated_by_mutations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Case A: No mutations -> walkthrough_recommended absent or False
    def _llm_no_mut(round_idx: int, _body: dict[str, Any]) -> list[dict[str, Any]]:
        if round_idx == 0:
            return _sse_tool_call_response(
                [
                    (
                        "tc_s1",
                        "update_steps",
                        json.dumps(
                            {
                                "steps": [
                                    {"title": "Analyze", "status": "done"},
                                    {"title": "Optional", "status": "skipped"},
                                ]
                            }
                        ),
                    )
                ]
            )
        return _sse_text_response("Done without edits.")

    with (
        _start_agent_uvicorn(tmp_path, monkeypatch) as agent_url,
        _start_llm_stub_server(_llm_no_mut) as llm_port,
        _build_router_client(tmp_path, llm_port=llm_port, agent_url=agent_url)
        as (tc, _store, _cluster),
    ):
        conv = tc.post(
            "/api/chat/conversations",
            json={"title": "HR6 NoMut", "auto_approve": True},
        ).json()
        resp = tc.post(
            f"/api/chat/conversations/{conv['id']}/send",
            json={"content": "Finish steps only"},
        )
        assert resp.status_code == 200
        tr = [d for ev, d in _parse_sse_events(resp.text) if ev == "tool_result"]
        assert len(tr) == 1
        payload_no_mut = json.loads(tr[0]["output"])
        assert not payload_no_mut.get("walkthrough_recommended")

    # Case B: Mutated file -> walkthrough_recommended True
    def _llm_with_mut(round_idx: int, _body: dict[str, Any]) -> list[dict[str, Any]]:
        if round_idx == 0:
            return _sse_tool_call_response(
                [
                    (
                        "tc_w",
                        "write_file",
                        json.dumps({"path": "impl.py", "content": "x = 1\n"}),
                    )
                ]
            )
        if round_idx == 1:
            return _sse_tool_call_response(
                [
                    (
                        "tc_s2",
                        "update_steps",
                        json.dumps(
                            {
                                "steps": [
                                    {"title": "Implement", "status": "done"},
                                    {"title": "Cleanup", "status": "skipped"},
                                ]
                            }
                        ),
                    )
                ]
            )
        return _sse_text_response("All done.")

    with (
        _start_agent_uvicorn(tmp_path, monkeypatch) as agent_url,
        _start_llm_stub_server(_llm_with_mut) as llm_port,
        _build_router_client(tmp_path, llm_port=llm_port, agent_url=agent_url)
        as (tc, _store, _cluster),
    ):
        conv = tc.post(
            "/api/chat/conversations",
            json={"title": "HR6 WithMut", "auto_approve": True},
        ).json()
        resp = tc.post(
            f"/api/chat/conversations/{conv['id']}/send",
            json={"content": "Write and complete"},
        )
        assert resp.status_code == 200
        tr = [d for ev, d in _parse_sse_events(resp.text) if ev == "tool_result"]
        step_res = [d for d in tr if d.get("id") == "tc_s2"]
        assert len(step_res) == 1
        payload_mut = json.loads(step_res[0]["output"])
        assert payload_mut.get("walkthrough_recommended") is True


def test_hr6_write_artifact_walkthrough_appends_verification_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _llm(round_idx: int, _body: dict[str, Any]) -> list[dict[str, Any]]:
        if round_idx == 0:
            return _sse_tool_call_response(
                [
                    (
                        "tc_w",
                        "write_file",
                        json.dumps({"path": "calc.py", "content": "def add(a, b):\n    return a + b\n"}),
                    )
                ]
            )
        if round_idx == 1:
            return _sse_tool_call_response(
                [
                    (
                        "tc_a",
                        "write_artifact",
                        json.dumps(
                            {
                                "slug": "walkthrough.md",
                                "title": "Task Walkthrough",
                                "kind": "walkthrough",
                                "content": "# Summary\nAdded `add()` helper.\n",
                            }
                        ),
                    )
                ]
            )
        return _sse_text_response("Walkthrough published.")

    with (
        _start_agent_uvicorn(tmp_path, monkeypatch) as agent_url,
        _start_llm_stub_server(_llm) as llm_port,
        _build_router_client(tmp_path, llm_port=llm_port, agent_url=agent_url)
        as (tc, store, _cluster),
    ):
        conv = tc.post(
            "/api/chat/conversations",
            json={"title": "HR6 Receipt", "auto_approve": True},
        ).json()
        resp = tc.post(
            f"/api/chat/conversations/{conv['id']}/send",
            json={"content": "Implement and write walkthrough"},
        )
        assert resp.status_code == 200
        arts = store.list_artifacts(conv["id"])
        assert len(arts) == 1
        art = arts[0]
        assert art.kind == "walkthrough"
        assert "## Harness Verification Receipt" in art.content
        assert "calc.py" in art.content
