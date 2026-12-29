"""Independent verification tests for concurrent Apple Silicon `mlx-lm` sidecar, proxy, and routing."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import stat
import sys
import threading
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.agent.mlx_routes import build_mlx_agent_router
from backend.agent.telemetry_poller import _probe_mlx_sidecar
from backend.router.config import GuardConfig, NodeConfig, SplitchConfig
from backend.router.policy import resolve_route
from backend.router.telemetry import ClusterState
from backend.shared.models import (
    AliasConfig,
    ControlState,
    LoadedModel,
    NodeStatus,
    NodeTelemetry,
)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _make_mlx_snapshot(storage: Path, org_repo: str, *, with_config: bool = True, with_weights: bool = True) -> Path:
    d = storage / "mlx" / org_repo.replace("/", "--")
    d.mkdir(parents=True, exist_ok=True)
    if with_config:
        (d / "config.json").write_text(
            json.dumps({"model_type": "qwen3", "quantization": {"bits": 4}}),
            encoding="utf-8",
        )
    if with_weights:
        (d / "model.safetensors").write_bytes(b"safetensors-stub-bytes")
    return d


async def test_probe_mlx_sidecar_idle_discovery_skip_and_live_merge(tmp_path: Path) -> None:
    _make_mlx_snapshot(tmp_path, "mlx-community/Qwen3-8B-4bit")
    _make_mlx_snapshot(tmp_path, "mlx-community/Qwen3-14B-4bit")
    # Incomplete snapshots must be ignored
    _make_mlx_snapshot(tmp_path, "mlx-community/Missing-Config", with_config=False, with_weights=True)
    _make_mlx_snapshot(tmp_path, "mlx-community/Missing-Weights", with_config=True, with_weights=False)

    unused_port = _free_port()
    idle_url = f"http://127.0.0.1:{unused_port}"

    async with httpx.AsyncClient() as client:
        # 1. Idle sidecar + mlx_installed=True surfaces valid on-disk snapshots as unloaded with downloaded_at
        healthy, active, models = await _probe_mlx_sidecar(
            client,
            mlx_url=idle_url,
            engine_url="http://127.0.0.1:8081",
            engine_kind="llama-server",
            storage_path=str(tmp_path),
            mlx_installed=True,
        )
        assert healthy is False
        assert active == ""
        by_id = {m.id: m for m in models}
        assert set(by_id) == {
            "mlx-community/Qwen3-8B-4bit",
            "mlx-community/Qwen3-14B-4bit",
        }
        assert all(m.status == "unloaded" for m in models)
        assert all(m.downloaded_at is not None and m.downloaded_at > 0 for m in models)

        # 2. mlx_installed=False does not surface on-disk MLX snapshots
        healthy_no_inst, active_no_inst, models_no_inst = await _probe_mlx_sidecar(
            client,
            mlx_url=idle_url,
            engine_url="http://127.0.0.1:8081",
            engine_kind="llama-server",
            storage_path=str(tmp_path),
            mlx_installed=False,
        )
        assert (healthy_no_inst, active_no_inst, models_no_inst) == (False, "", [])

        # 3. Skip when mlx_url == engine_url or engine_kind == "mlx-lm"
        assert await _probe_mlx_sidecar(
            client,
            mlx_url="http://127.0.0.1:8081",
            engine_url="http://127.0.0.1:8081",
            engine_kind="llama-server",
            storage_path=str(tmp_path),
            mlx_installed=True,
        ) == (False, "", [])
        assert await _probe_mlx_sidecar(
            client,
            mlx_url=idle_url,
            engine_url="http://127.0.0.1:8081",
            engine_kind="mlx-lm",
            storage_path=str(tmp_path),
            mlx_installed=True,
        ) == (False, "", [])

        # 4. Live loopback server merge preserves live loaded state + on-disk metadata + unloaded siblings
        class _LiveMlxHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path == "/v1/models":
                    payload = {
                        "data": [
                            {
                                "id": "mlx-community/Qwen3-8B-4bit",
                                "status": {"value": "loaded"},
                            }
                        ]
                    }
                    raw = json.dumps(payload).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                self.send_response(404)
                self.end_headers()

            def log_message(self, format: str, *args: object) -> None:
                return

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _LiveMlxHandler)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            live_url = f"http://{srv.server_address[0]}:{srv.server_address[1]}"
            healthy_live, active_live, merged = await _probe_mlx_sidecar(
                client,
                mlx_url=live_url,
                engine_url="http://127.0.0.1:8081",
                engine_kind="llama-server",
                storage_path=str(tmp_path),
                mlx_installed=True,
            )
            assert healthy_live is True
            assert active_live == "mlx-community/Qwen3-8B-4bit"
            merged_by_id = {m.id: m for m in merged}
            assert set(merged_by_id) == {
                "mlx-community/Qwen3-8B-4bit",
                "mlx-community/Qwen3-14B-4bit",
            }
            loaded_entry = merged_by_id["mlx-community/Qwen3-8B-4bit"]
            assert loaded_entry.status == "loaded"
            assert loaded_entry.downloaded_at is not None and loaded_entry.downloaded_at > 0
            assert merged_by_id["mlx-community/Qwen3-14B-4bit"].status == "unloaded"
        finally:
            srv.shutdown()
            srv.server_close()
            th.join(timeout=2.0)


def _make_fake_agent_main(storage_path: Path, mlx_port: int) -> SimpleNamespace:
    async def _poll_once() -> None:
        return None

    state = SimpleNamespace(
        client=None,
        mlx_start_lock=asyncio.Lock(),
        mlx_proc=None,
        mlx_log_tail=deque(maxlen=80),
        _seen_loaded_models=set(),
        _model_load_stats={},
        poll_once=_poll_once,
    )
    return SimpleNamespace(
        MLX_PORT=mlx_port,
        MLX_URL=f"http://127.0.0.1:{mlx_port}",
        STORAGE_PATH=str(storage_path),
        state=state,
    )


def test_mlx_proxy_allowlist_and_streaming_sse(tmp_path: Path) -> None:
    seen_requests: list[tuple[str, str, bytes]] = []

    class _MlxLoopbackHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen_requests.append(("GET", self.path, b""))
            if self.path == "/health":
                body = b'{"status":"ok"}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path.startswith("/v1/models"):
                body = json.dumps({"data": [{"id": "mlx-community/Qwen3-8B-4bit"}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            req_body = self.rfile.read(length) if length else b""
            seen_requests.append(("POST", self.path, req_body))
            if self.path == "/v1/chat/completions":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                c1 = json.dumps({"choices": [{"delta": {"content": "hello "}}]})
                c2 = json.dumps({"choices": [{"delta": {"content": "mlx"}, "finish_reason": "stop"}]})
                self.wfile.write(f"data: {c1}\n\n".encode())
                self.wfile.flush()
                self.wfile.write(f"data: {c2}\n\ndata: [DONE]\n\n".encode())
                self.wfile.flush()
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _MlxLoopbackHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        port = int(srv.server_address[1])
        fake_main = _make_fake_agent_main(tmp_path, port)
        app = FastAPI()
        app.include_router(build_mlx_agent_router(lambda: fake_main))

        with TestClient(app) as client:
            # Non-allowlisted paths must fail closed with 403
            for bad in ("etc/passwd", "metrics", "v1/admin/tokens", "models/delete"):
                r_bad = client.get(f"/mlx/proxy/{bad}")
                assert r_bad.status_code == 403, f"expected 403 for {bad}"

            # Allowlisted GET with query string propagation
            r_models = client.get("/mlx/proxy/v1/models?include=unloaded")
            assert r_models.status_code == 200
            assert r_models.json()["data"][0]["id"] == "mlx-community/Qwen3-8B-4bit"
            assert ("GET", "/v1/models?include=unloaded", b"") in seen_requests

            # Allowlisted POST streaming SSE
            with client.stream(
                "POST",
                "/mlx/proxy/v1/chat/completions",
                json={"model": "mlx-community/Qwen3-8B-4bit", "messages": [{"role": "user", "content": "hi"}], "stream": True},
            ) as resp:
                assert resp.status_code == 200
                assert "text/event-stream" in (resp.headers.get("content-type") or "")
                streamed_text = b"".join(resp.iter_bytes()).decode("utf-8")
            assert '"content": "hello "' in streamed_text
            assert '"content": "mlx"' in streamed_text
            assert "data: [DONE]" in streamed_text
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)


def test_mlx_lifecycle_routes_with_real_subprocess(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Test /mlx/start, /mlx/load, /mlx/unload, /mlx/stop against a real temporary child process."""
    port = _free_port()
    fake_main = _make_fake_agent_main(tmp_path, port)
    app = FastAPI()
    app.include_router(build_mlx_agent_router(lambda: fake_main))

    # 1. Missing SPLITCH_MLX_PYTHON returns 400 on /mlx/start
    missing_py = tmp_path / "does-not-exist-python"
    monkeypatch.setenv("SPLITCH_MLX_PYTHON", str(missing_py))
    with TestClient(app) as client:
        r_missing = client.post("/mlx/start")
        assert r_missing.status_code == 400

    # 2. Real subprocess launcher script that listens on --port for /health, /models/load, /models/unload
    server_script = tmp_path / "stub_mlx_proc.py"
    server_script.write_text(
        (
            "import json, sys\n"
            "from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer\n"
            "port = int(sys.argv[sys.argv.index('--port') + 1])\n"
            "loaded = {'model': ''}\n"
            "class H(BaseHTTPRequestHandler):\n"
            "    def do_GET(self):\n"
            "        if self.path == '/health':\n"
            "            self.send_response(200)\n"
            "            self.end_headers()\n"
            "            self.wfile.write(b'{\"ok\":true}')\n"
            "            return\n"
            "        self.send_response(404); self.end_headers()\n"
            "    def do_POST(self):\n"
            "        n = int(self.headers.get('Content-Length') or 0)\n"
            "        body = json.loads(self.rfile.read(n).decode() or '{}') if n else {}\n"
            "        if self.path == '/models/load':\n"
            "            loaded['model'] = body.get('model', '')\n"
            "            self.send_response(200); self.end_headers()\n"
            "            self.wfile.write(json.dumps({'ok': True, 'model': loaded['model']}).encode())\n"
            "            return\n"
            "        if self.path == '/models/unload':\n"
            "            loaded['model'] = ''\n"
            "            self.send_response(200); self.end_headers()\n"
            "            self.wfile.write(b'{\"ok\":true}')\n"
            "            return\n"
            "        self.send_response(404); self.end_headers()\n"
            "    def log_message(self, *a): return\n"
            "print('stub mlx sidecar booted', flush=True)\n"
            "ThreadingHTTPServer(('127.0.0.1', port), H).serve_forever()\n"
        ),
        encoding="utf-8",
    )
    if sys.platform == "win32":
        wrapper_py = tmp_path / "mlx_python_wrapper.cmd"
        wrapper_py.write_text(
            f'@echo off\r\n"{sys.executable}" "{server_script}" %*\r\n',
            encoding="utf-8",
        )
    else:
        wrapper_py = tmp_path / "mlx_python_wrapper.sh"
        wrapper_py.write_text(
            f"#!/bin/sh\nexec {sys.executable} {server_script} \"$@\"\n",
            encoding="utf-8",
        )
        os.chmod(wrapper_py, os.stat(wrapper_py).st_mode | stat.S_IXUSR)
    monkeypatch.setenv("SPLITCH_MLX_PYTHON", str(wrapper_py))

    with TestClient(app) as client:
        try:
            r_start = client.post("/mlx/start")
            assert r_start.status_code == 200
            assert r_start.json()["ok"] is True
            assert r_start.json()["port"] == port
            assert fake_main.state.mlx_proc is not None
            assert fake_main.state.mlx_proc.returncode is None

            r_bad_load = client.post("/mlx/load", json={"model": "   "})
            assert r_bad_load.status_code == 400

            r_load = client.post("/mlx/load", json={"model": "mlx-community/Qwen3-8B-4bit"})
            assert r_load.status_code == 200
            load_body = r_load.json()
            assert load_body["ok"] is True
            assert load_body["engine"] == "mlx-lm"
            assert load_body["load_kind"] == "cold"

            r_unload = client.post("/mlx/unload", json={"model": "mlx-community/Qwen3-8B-4bit"})
            assert r_unload.status_code == 200
            assert r_unload.json()["ok"] is True

            r_stop = client.post("/mlx/stop")
            assert r_stop.status_code == 200
            assert r_stop.json()["stopped"] is True
            assert fake_main.state.mlx_proc is None
        finally:
            if fake_main.state.mlx_proc is not None and fake_main.state.mlx_proc.returncode is None:
                fake_main.state.mlx_proc.kill()


def test_policy_mlx_proxy_and_resolve_upstream_target(tmp_path: Path) -> None:
    mac = NodeStatus(
        node_id="mac",
        display_name="Mac Studio",
        role="unified",
        agent_url="http://127.0.0.1:19001",
        engine_url="http://127.0.0.1:18081",
        online=True,
        telemetry=NodeTelemetry(
            node_id="mac",
            role="unified",
            platform="darwin",
            timestamp=1700000000.0,
            engine="llama-server",
            engine_healthy=True,
            storage_mounted=True,
            mlx_installed=True,
            mlx_healthy=False,
            models=[LoadedModel(id="Qwen3-8B-Q4_K_M.gguf", status="loaded")],
            mlx_models=[
                LoadedModel(id="mlx-community/Qwen3-14B-4bit", status="unloaded"),
                # Duplicate ID also present in primary engine models must NOT use mlx proxy
                LoadedModel(id="Qwen3-8B-Q4_K_M.gguf", status="unloaded"),
            ],
        ),
    )
    nodes = {"mac": mac}

    # 1. Direct model lookup on mlx_models (not in models) sets use_mlx_proxy=True
    d_direct, reasons_direct = resolve_route(
        endpoint="/v1/chat/completions",
        requested_model="mlx-community/Qwen3-14B-4bit",
        body={"messages": [{"role": "user", "content": "hi"}]},
        nodes=nodes,
        aliases={},
        control=ControlState(),
        guards=GuardConfig(),
    )
    assert d_direct is not None, reasons_direct
    assert d_direct.node.node_id == "mac"
    assert d_direct.target_model == "mlx-community/Qwen3-14B-4bit"
    assert d_direct.use_mlx_proxy is True
    assert d_direct.use_strata_proxy is False

    # 2. Alias targeting an MLX model sets use_mlx_proxy=True
    aliases = {
        "heavy": AliasConfig(
            alias="heavy",
            task_kind="chat",
            primary_node="mac",
            primary_model="mlx-community/Qwen3-14B-4bit",
        )
    }
    d_alias, reasons_alias = resolve_route(
        endpoint="/v1/chat/completions",
        requested_model="heavy",
        body={"messages": [{"role": "user", "content": "hi"}]},
        nodes=nodes,
        aliases=aliases,
        control=ControlState(),
        guards=GuardConfig(),
    )
    assert d_alias is not None, reasons_alias
    assert d_alias.use_mlx_proxy is True

    # 3. Model present in telemetry.models stays on primary engine_url (use_mlx_proxy=False)
    d_primary, reasons_primary = resolve_route(
        endpoint="/v1/chat/completions",
        requested_model="Qwen3-8B-Q4_K_M.gguf",
        body={"messages": [{"role": "user", "content": "hi"}]},
        nodes=nodes,
        aliases={},
        control=ControlState(),
        guards=GuardConfig(),
    )
    assert d_primary is not None, reasons_primary
    assert d_primary.use_mlx_proxy is False

    # 3b. Explicit <node_id>/<model> prefix routes MLX models to /mlx/proxy
    d_prefixed, reasons_prefixed = resolve_route(
        endpoint="/v1/chat/completions",
        requested_model="mac/mlx-community/Qwen3-14B-4bit",
        body={"messages": [{"role": "user", "content": "hi"}]},
        nodes=nodes,
        aliases={},
        control=ControlState(),
        guards=GuardConfig(),
    )
    assert d_prefixed is not None, reasons_prefixed
    assert d_prefixed.target_model == "mlx-community/Qwen3-14B-4bit"
    assert d_prefixed.use_mlx_proxy is True

    # 4. ClusterState.resolve_upstream_target() routes MLX proxy decisions to /mlx/proxy{endpoint}
    cfg = SplitchConfig(
        nodes=[
            NodeConfig(
                id="mac",
                display_name="Mac Studio",
                role="unified",
                agent_url="http://127.0.0.1:19001",
                engine_url="http://127.0.0.1:18081",
            )
        ]
    )
    cluster = ClusterState(cfg, data_dir=tmp_path)
    mlx_url, mlx_auth = cluster.resolve_upstream_target(d_direct, "/v1/chat/completions")
    assert mlx_url == "http://127.0.0.1:19001/mlx/proxy/v1/chat/completions"
    assert isinstance(mlx_auth, type(cluster.agent_auth()))

    eng_url, eng_auth = cluster.resolve_upstream_target(d_primary, "/v1/chat/completions")
    assert eng_url == "http://127.0.0.1:19001/engine/proxy/v1/chat/completions"
    assert isinstance(eng_auth, type(cluster.agent_auth()))

    # Direct fallback applies only when agent_url is empty (standalone external engine)
    from dataclasses import replace

    ext_node = mac.model_copy(update={"agent_url": ""})
    d_ext = replace(d_primary, node=ext_node)
    ext_url, ext_auth = cluster.resolve_upstream_target(d_ext, "/v1/chat/completions")
    assert ext_url == "http://127.0.0.1:18081/v1/chat/completions"
    assert ext_auth is None
