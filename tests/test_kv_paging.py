"""Independent verification tests for Splitch v0.27.0 Tiered KV-Prefix Paging."""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import subprocess
import sys
import threading
import time
from contextlib import asynccontextmanager, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.agent import kv_routes
from backend.agent import main as agent_main
from backend.agent.strata_routes import evict_primary_engine_models
from backend.router.chat_api import ChatStore, build_chat_router
from backend.router.config import SplitchConfig
from backend.router.kv_api import build_kv_router
from backend.router.telemetry import ClusterState
from backend.shared.models import (
    AliasConfig,
    EngineRuntimeConfig,
    LoadedModel,
    NodeStatus,
    NodeTelemetry,
)


class _FakeLlamaServer:
    """Real loopback HTTP server simulating llama-server slot save/restore, unload, and chat."""

    def __init__(self, cache_dir: Path, *, sparse_save_bytes: int = 0) -> None:
        self.cache_dir = cache_dir
        self.sparse_save_bytes = sparse_save_bytes
        self.calls: list[dict[str, Any]] = []
        self.slot_save_status = 200
        self.slot_restore_status = 200
        self.loaded_models = ["Qwen3-8B"]

        parent = self

        class _Handler(BaseHTTPRequestHandler):
            def _read_json(self) -> dict[str, Any]:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length > 0 else b""
                if not raw:
                    return {}
                return json.loads(raw.decode("utf-8"))

            def _send_json(self, code: int, payload: Any) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                parsed = urlparse(self.path)
                if parsed.path == "/health":
                    self._send_json(200, {"status": "ok"})
                    return
                if parsed.path in ("/v1/models", "/models"):
                    self._send_json(
                        200,
                        {
                            "data": [
                                {"id": m, "status": {"value": "loaded"}}
                                for m in parent.loaded_models
                            ]
                        },
                    )
                    return
                self._send_json(404, {"detail": "not found"})

            def do_POST(self) -> None:
                parsed = urlparse(self.path)
                qs = parse_qs(parsed.query)
                body = self._read_json()

                if parsed.path.startswith("/slots/"):
                    slot_id = int(parsed.path.rsplit("/", 1)[-1])
                    action = (qs.get("action") or [""])[0]
                    filename = str(body.get("filename") or "")
                    model = str(body.get("model") or (qs.get("model") or [""])[0])
                    parent.calls.append(
                        {
                            "endpoint": parsed.path,
                            "action": action,
                            "slot_id": slot_id,
                            "filename": filename,
                            "model": model,
                        }
                    )
                    if action == "save":
                        if parent.slot_save_status >= 400:
                            self._send_json(parent.slot_save_status, {"error": "save failed"})
                            return
                        parent.cache_dir.mkdir(parents=True, exist_ok=True)
                        target = parent.cache_dir / filename
                        if parent.sparse_save_bytes > 0:
                            with open(target, "wb") as fh:
                                fh.truncate(parent.sparse_save_bytes)
                        else:
                            target.write_bytes(b"KVPREFIX-" + filename.encode("utf-8") + b"-DATA" * 16)
                        self._send_json(
                            200,
                            {
                                "id_slot": slot_id,
                                "filename": filename,
                                "n_saved": 2048,
                                "timings": {"save_ms": 12.5},
                            },
                        )
                        return

                    if action == "restore":
                        if parent.slot_restore_status >= 400:
                            self._send_json(parent.slot_restore_status, {"error": "restore failed"})
                            return
                        target = parent.cache_dir / filename
                        if not target.is_file():
                            self._send_json(404, {"error": "missing file"})
                            return
                        self._send_json(
                            200,
                            {
                                "id_slot": slot_id,
                                "filename": filename,
                                "n_restored": 2048,
                                "timings": {"restore_ms": 4.2},
                            },
                        )
                        return

                    self._send_json(400, {"error": f"unknown action {action}"})
                    return

                if parsed.path == "/models/unload":
                    parent.calls.append({"endpoint": "/models/unload", "body": body})
                    self._send_json(200, {"success": True})
                    return

                if parsed.path == "/v1/chat/completions":
                    parent.calls.append({"endpoint": "/v1/chat/completions", "body": body})
                    chunks = [
                        {
                            "id": "chatcmpl-kv-1",
                            "object": "chat.completion.chunk",
                            "choices": [{"index": 0, "delta": {"content": "Hello from KV"}, "finish_reason": None}],
                        },
                        {
                            "id": "chatcmpl-kv-1",
                            "object": "chat.completion.chunk",
                            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                            "usage": {"prompt_tokens": 3000, "completion_tokens": 3, "total_tokens": 3003},
                        },
                    ]
                    payload = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
                    raw = payload.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return

                self._send_json(404, {"detail": f"unhandled {parsed.path}"})

            def log_message(self, format: str, *args: object) -> None:
                return

        self._srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._thread.start()
        host, port = self._srv.server_address
        self.url = f"http://{host}:{port}"

    def close(self) -> None:
        self._srv.shutdown()
        self._srv.server_close()
        self._thread.join(timeout=2.0)


@contextmanager
def _agent_bridge_server(agent_client: TestClient):
    """Real loopback HTTP/1.1 server forwarding GET/POST/DELETE to `agent_client`."""

    class _Handler(BaseHTTPRequestHandler):
        def _dispatch(self, method: str) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            raw_body = self.rfile.read(length) if length > 0 else b""
            hdrs = {
                k: v
                for k, v in self.headers.items()
                if k.lower() not in ("host", "content-length", "connection")
            }
            resp = agent_client.request(method, self.path, content=raw_body or None, headers=hdrs)
            body = resp.content
            self.send_response(resp.status_code)
            self.send_header("Content-Type", resp.headers.get("content-type", "application/json"))
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            self._dispatch("GET")

        def do_POST(self) -> None:
            self._dispatch("POST")

        def do_DELETE(self) -> None:
            self._dispatch("DELETE")

        def log_message(self, format: str, *args: object) -> None:
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        host, port = srv.server_address
        yield f"http://{host}:{port}"
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)


@contextmanager
def _configured_agent_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    llama_url: str,
    *,
    token: str = "kv-agent-secret",
    engine: str = "llama-server",
    engine_healthy: bool = True,
    models: list[LoadedModel] | None = None,
):
    cache_dir = tmp_path / ".splitch_kv_cache"
    monkeypatch.setattr(agent_main, "STORAGE_PATH", str(tmp_path))
    monkeypatch.setattr(agent_main, "ENGINE_URL", llama_url)
    monkeypatch.setattr(agent_main, "AGENT_TOKEN", token)
    monkeypatch.setattr(agent_main, "ROUTER_PUBLIC_KEY", None)
    monkeypatch.delenv("SPLITCH_KV_CACHE_DIR", raising=False)
    monkeypatch.delenv("SPLITCH_KV_BUDGET_BYTES", raising=False)

    st = agent_main.state
    orig = (
        st.client,
        st.snapshot.engine,
        st.snapshot.engine_healthy,
        list(st.snapshot.models),
        st.kv_hits,
        st.kv_saves,
        st.kv_restores,
        st.kv_last_save_ms,
        st.kv_last_restore_ms,
    )
    st.snapshot.engine = engine
    st.snapshot.engine_healthy = engine_healthy
    st.snapshot.models = models if models is not None else [LoadedModel(id="Qwen3-8B", status="loaded")]
    st.kv_hits = 0
    st.kv_saves = 0
    st.kv_restores = 0
    st.kv_last_save_ms = None
    st.kv_last_restore_ms = None
    st.client = httpx.AsyncClient(timeout=httpx.Timeout(5.0, connect=2.0))
    try:
        yield cache_dir
    finally:
        if st.client is not None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                asyncio.run(st.client.aclose())
            else:
                loop.create_task(st.client.aclose())
        (
            st.client,
            st.snapshot.engine,
            st.snapshot.engine_healthy,
            st.snapshot.models,
            st.kv_hits,
            st.kv_saves,
            st.kv_restores,
            st.kv_last_save_ms,
            st.kv_last_restore_ms,
        ) = orig


def _closed_loopback_url() -> str:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    host, port = srv.server_address
    srv.server_close()
    return f"http://{host}:{port}"


# ── 1. Agent KV Routes: status, save, restore, delete, clear ─────────────────


@pytest.mark.asyncio
async def test_agent_kv_routes_lifecycle_and_counters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_dir = tmp_path / "custom_kv_dir"
    llama = _FakeLlamaServer(cache_dir)
    try:
        with _configured_agent_state(tmp_path, monkeypatch, llama.url, token="kv-tok"):
            monkeypatch.setenv("SPLITCH_KV_CACHE_DIR", str(cache_dir))
            headers = {"Authorization": "Bearer kv-tok"}
            transport = httpx.ASGITransport(app=agent_main.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                # Unauthenticated rejected
                assert (await client.get("/kv/status")).status_code == 401

                # Initial status empty
                r0 = await client.get("/kv/status", headers=headers)
                assert r0.status_code == 200, r0.text
                s0 = r0.json()
                assert s0["node_id"] == agent_main.NODE_ID
                assert s0["enabled"] is True
                assert s0["cache_dir"] == str(cache_dir)
                assert s0["total_files"] == 0
                assert s0["total_bytes"] == 0
                assert s0["hits"] == 0
                assert s0["saves"] == 0
                assert s0["restores"] == 0

                # Save slot 0
                r_save = await client.post(
                    "/kv/save",
                    json={"key": "conv_chat1", "model": "Qwen3-8B", "slot_id": 0},
                    headers=headers,
                )
                assert r_save.status_code == 200, r_save.text
                b_save = r_save.json()
                assert b_save["ok"] is True
                assert b_save["action"] == "save"
                assert b_save["key"] == "conv_chat1"
                assert b_save["filename"] == "conv_chat1.kv"
                assert b_save["n_tokens"] == 2048
                assert b_save["elapsed_ms"] == 12.5
                assert b_save["size_bytes"] > 0
                assert (cache_dir / "conv_chat1.kv").is_file()
                assert (cache_dir / "kv_index.json").is_file()

                # Status reflects save
                r1 = await client.get("/kv/status", headers=headers)
                assert r1.status_code == 200
                s1 = r1.json()
                assert s1["saves"] == 1
                assert s1["last_save_ms"] == 12.5
                assert s1["total_files"] == 1
                assert len(s1["entries"]) == 1
                assert s1["entries"][0]["key"] == "conv_chat1"
                assert s1["entries"][0]["model"] == "Qwen3-8B"

                # Restore matching model succeeds
                r_rest = await client.post(
                    "/kv/restore",
                    json={"key": "conv_chat1", "model": "Qwen3-8B", "slot_id": 0},
                    headers=headers,
                )
                assert r_rest.status_code == 200
                b_rest = r_rest.json()
                assert b_rest["ok"] is True
                assert b_rest["action"] == "restore"
                assert b_rest["n_tokens"] == 2048
                assert b_rest["elapsed_ms"] == 4.2

                # Status reflects hit & restore
                r2 = await client.get("/kv/status", headers=headers)
                s2 = r2.json()
                assert s2["restores"] == 1
                assert s2["hits"] == 1
                assert s2["last_restore_ms"] == 4.2

                # Missing entry restore returns ok=False cleanly without touching llama-server
                before_calls = len(llama.calls)
                r_miss = await client.post(
                    "/kv/restore",
                    json={"key": "does_not_exist", "model": "Qwen3-8B", "slot_id": 0},
                    headers=headers,
                )
                assert r_miss.status_code == 200
                assert r_miss.json()["ok"] is False
                assert "not found" in r_miss.json()["detail"].lower()
                assert len(llama.calls) == before_calls

                # Delete entry
                r_del = await client.delete("/kv/entries/conv_chat1", headers=headers)
                assert r_del.status_code == 200
                assert r_del.json()["ok"] is True
                assert r_del.json()["action"] == "delete"
                assert not (cache_dir / "conv_chat1.kv").exists()

                # Deleting non-existent entry yields 404
                r_del2 = await client.delete("/kv/entries/conv_chat1", headers=headers)
                assert r_del2.status_code == 404

                # Save 2 entries then clear all
                await client.post("/kv/save", json={"key": "k_one", "model": "Qwen3-8B"}, headers=headers)
                await client.post("/kv/save", json={"key": "k_two", "model": "Qwen3-8B"}, headers=headers)
                r_clear = await client.post("/kv/clear", headers=headers)
                assert r_clear.status_code == 200
                assert r_clear.json()["ok"] is True
                assert r_clear.json()["action"] == "clear"
                assert r_clear.json()["size_bytes"] > 0

                s3 = (await client.get("/kv/status", headers=headers)).json()
                assert s3["total_files"] == 0
                assert s3["total_bytes"] == 0

                # Unhealthy engine refuses save cleanly
                agent_main.state.snapshot.engine_healthy = False
                r_unhealthy = await client.post(
                    "/kv/save", json={"key": "k_down", "model": "Qwen3-8B"}, headers=headers
                )
                assert r_unhealthy.status_code == 200
                assert r_unhealthy.json()["ok"] is False
                assert "not healthy" in r_unhealthy.json()["detail"].lower()
    finally:
        llama.close()


# ── 2. Key Path-Traversal & Format Rejection (400) ───────────────────────────


@pytest.mark.asyncio
async def test_kv_key_path_traversal_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    llama = _FakeLlamaServer(tmp_path / ".splitch_kv_cache")
    try:
        with _configured_agent_state(tmp_path, monkeypatch, llama.url, token="kv-tok"):
            headers = {"Authorization": "Bearer kv-tok"}
            transport = httpx.ASGITransport(app=agent_main.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                bad_body_keys = [
                    "../etc/passwd",
                    "..\\evil",
                    "a..b",
                    ".hidden",
                    "sub/dir",
                    "bad$key",
                    "has space",
                    "   ",
                ]
                for bad_key in bad_body_keys:
                    r_save = await client.post(
                        "/kv/save", json={"key": bad_key, "model": "Qwen3-8B"}, headers=headers
                    )
                    assert r_save.status_code == 400, f"save allowed bad key {bad_key!r}: {r_save.text}"

                    r_rest = await client.post(
                        "/kv/restore", json={"key": bad_key, "model": "Qwen3-8B"}, headers=headers
                    )
                    assert r_rest.status_code == 400, f"restore allowed bad key {bad_key!r}: {r_rest.text}"

                # Empty or >128-char keys rejected by Pydantic field bounds (422)
                for too_long_or_empty in ("", "x" * 129):
                    assert (
                        await client.post(
                            "/kv/save",
                            json={"key": too_long_or_empty, "model": "Qwen3-8B"},
                            headers=headers,
                        )
                    ).status_code == 422

                for bad_path_key in (".hidden", "a..b", "bad$key", "%2e%2e"):
                    r_del = await client.delete(f"/kv/entries/{bad_path_key}", headers=headers)
                    assert r_del.status_code == 400, f"delete allowed bad key {bad_path_key!r}: {r_del.text}"

                assert len(llama.calls) == 0
    finally:
        llama.close()


# ── 3. Model-Affinity / Mismatch Rejection on Restore ────────────────────────


@pytest.mark.asyncio
async def test_kv_model_mismatch_rejection_on_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_dir = tmp_path / ".splitch_kv_cache"
    llama = _FakeLlamaServer(cache_dir)
    try:
        with _configured_agent_state(tmp_path, monkeypatch, llama.url, token="kv-tok"):
            headers = {"Authorization": "Bearer kv-tok"}
            transport = httpx.ASGITransport(app=agent_main.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                r_save = await client.post(
                    "/kv/save",
                    json={"key": "conv_affinity", "model": "Qwen3-8B-Q4_K_M", "slot_id": 0},
                    headers=headers,
                )
                assert r_save.status_code == 200 and r_save.json()["ok"] is True

                llama.calls.clear()
                r_mismatch = await client.post(
                    "/kv/restore",
                    json={"key": "conv_affinity", "model": "Llama-3.1-8B-Instruct", "slot_id": 0},
                    headers=headers,
                )
                assert r_mismatch.status_code == 200
                body = r_mismatch.json()
                assert body["ok"] is False
                assert "Model mismatch" in body["detail"]
                assert "Qwen3-8B-Q4_K_M" in body["detail"]
                assert "Llama-3.1-8B-Instruct" in body["detail"]
                # Must NEVER forward mismatched KV snapshot to llama-server
                assert llama.calls == []
                assert agent_main.state.kv_restores == 0
                assert agent_main.state.kv_hits == 0

                # Matching model restores cleanly
                r_ok = await client.post(
                    "/kv/restore",
                    json={"key": "conv_affinity", "model": "Qwen3-8B-Q4_K_M", "slot_id": 0},
                    headers=headers,
                )
                assert r_ok.status_code == 200 and r_ok.json()["ok"] is True
                assert len(llama.calls) == 1
                assert llama.calls[0]["action"] == "restore"
                assert agent_main.state.kv_restores == 1
                assert agent_main.state.kv_hits == 1
    finally:
        llama.close()


# ── 4. Bounded LRU Disk Eviction Under Small SPLITCH_KV_BUDGET_BYTES ─────────


@pytest.mark.asyncio
async def test_kv_lru_eviction_under_small_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_dir = tmp_path / ".splitch_kv_cache"
    entry_size = 40 * 1024 * 1024  # 40 MiB sparse file (0 real disk blocks)
    budget_64m = 64 * 1024 * 1024
    llama = _FakeLlamaServer(cache_dir, sparse_save_bytes=entry_size)
    try:
        with _configured_agent_state(tmp_path, monkeypatch, llama.url, token="kv-tok"):
            # Values smaller than 64 MiB clamp to 64 MiB floor
            monkeypatch.setenv("SPLITCH_KV_BUDGET_BYTES", "1024")
            assert kv_routes.kv_budget_bytes() == budget_64m
            monkeypatch.setenv("SPLITCH_KV_BUDGET_BYTES", str(budget_64m))

            headers = {"Authorization": "Bearer kv-tok"}
            transport = httpx.ASGITransport(app=agent_main.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                r1 = await client.post(
                    "/kv/save", json={"key": "slot_old", "model": "Qwen3-8B"}, headers=headers
                )
                assert r1.status_code == 200 and r1.json()["ok"] is True
                assert (cache_dir / "slot_old.kv").is_file()

                await asyncio.sleep(0.02)
                # 40 MiB + 40 MiB = 80 MiB > 64 MiB -> slot_old evicted
                r2 = await client.post(
                    "/kv/save", json={"key": "slot_mid", "model": "Qwen3-8B"}, headers=headers
                )
                assert r2.status_code == 200 and r2.json()["ok"] is True
                assert not (cache_dir / "slot_old.kv").exists()
                assert (cache_dir / "slot_mid.kv").is_file()

                await asyncio.sleep(0.02)
                # 40 MiB + 40 MiB = 80 MiB > 64 MiB -> slot_mid evicted
                r3 = await client.post(
                    "/kv/save", json={"key": "slot_new", "model": "Qwen3-8B"}, headers=headers
                )
                assert r3.status_code == 200 and r3.json()["ok"] is True
                assert not (cache_dir / "slot_mid.kv").exists()
                assert (cache_dir / "slot_new.kv").is_file()

                st = (await client.get("/kv/status", headers=headers)).json()
                assert st["budget_bytes"] == budget_64m
                assert st["total_files"] == 1
                assert st["total_bytes"] == entry_size
                assert [e["key"] for e in st["entries"]] == ["slot_new"]
                idx = json.loads((cache_dir / "kv_index.json").read_text(encoding="utf-8"))
                assert list(idx.keys()) == ["slot_new"]
    finally:
        llama.close()


# ── 5. Router KV Endpoints (/api/kv/*) ───────────────────────────────────────


def test_router_kv_endpoints_and_error_handling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_dir = tmp_path / ".splitch_kv_cache"
    llama = _FakeLlamaServer(cache_dir)
    closed_url = _closed_loopback_url()
    try:
        with _configured_agent_state(tmp_path, monkeypatch, llama.url, token="kv-tok"):
            agent_tc = TestClient(agent_main.app)
            with _agent_bridge_server(agent_tc) as agent_url:
                cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
                cluster.agent_token = "kv-tok"
                cluster.nodes = {
                    "z-offline": NodeStatus(
                        node_id="z-offline",
                        display_name="Offline Node",
                        role="gpu",
                        agent_url=closed_url,
                        engine_url=closed_url,
                        online=False,
                    ),
                    "a-online": NodeStatus(
                        node_id="a-online",
                        display_name="Online Node",
                        role="gpu",
                        agent_url=agent_url,
                        engine_url=llama.url,
                        online=True,
                    ),
                    "m-down": NodeStatus(
                        node_id="m-down",
                        display_name="Unreachable Node",
                        role="cpu",
                        agent_url=closed_url,
                        engine_url=closed_url,
                        online=True,
                    ),
                }
                router_app = FastAPI()
                router_app.include_router(build_kv_router(cluster))
                rtc = TestClient(router_app)

                # GET /api/kv/status sorted by node_id
                r_st = rtc.get("/api/kv/status")
                assert r_st.status_code == 200, r_st.text
                statuses = r_st.json()
                assert [s["node_id"] for s in statuses] == sorted(
                    [agent_main.NODE_ID, "m-down", "z-offline"]
                )
                by_id = {s["node_id"]: s for s in statuses}
                assert by_id[agent_main.NODE_ID]["enabled"] is True
                assert by_id["m-down"]["enabled"] is False
                assert by_id["z-offline"]["enabled"] is False

                # Save via router
                r_save = rtc.post(
                    "/api/kv/nodes/a-online/save",
                    json={"key": "router_slot0", "model": "Qwen3-8B", "slot_id": 0},
                )
                assert r_save.status_code == 200, r_save.text
                assert r_save.json()["ok"] is True
                assert (cache_dir / "router_slot0.kv").is_file()

                # Restore via router
                r_rest = rtc.post(
                    "/api/kv/nodes/a-online/restore",
                    json={"key": "router_slot0", "model": "Qwen3-8B", "slot_id": 0},
                )
                assert r_rest.status_code == 200 and r_rest.json()["ok"] is True

                # Traversal key rejected (400 propagated from agent)
                r_bad = rtc.post(
                    "/api/kv/nodes/a-online/save",
                    json={"key": "../escape", "model": "Qwen3-8B"},
                )
                assert r_bad.status_code == 400

                # Delete entry via router
                r_del = rtc.delete("/api/kv/nodes/a-online/entries/router_slot0")
                assert r_del.status_code == 200 and r_del.json()["ok"] is True
                assert not (cache_dir / "router_slot0.kv").exists()

                # Delete missing -> 404 propagated
                assert rtc.delete("/api/kv/nodes/a-online/entries/router_slot0").status_code == 404

                # Save again and clear via router
                assert (
                    rtc.post(
                        "/api/kv/nodes/a-online/save",
                        json={"key": "router_clear_me", "model": "Qwen3-8B"},
                    ).status_code
                    == 200
                )
                r_clr = rtc.post("/api/kv/nodes/a-online/clear")
                assert r_clr.status_code == 200 and r_clr.json()["ok"] is True
                assert not (cache_dir / "router_clear_me.kv").exists()

                # Unknown node -> 404, offline node -> 503, unreachable node -> 502
                assert (
                    rtc.post(
                        "/api/kv/nodes/no-such-node/save",
                        json={"key": "k1", "model": "Qwen3-8B"},
                    ).status_code
                    == 404
                )
                assert (
                    rtc.post(
                        "/api/kv/nodes/z-offline/restore",
                        json={"key": "k1", "model": "Qwen3-8B"},
                    ).status_code
                    == 503
                )
                assert rtc.delete("/api/kv/nodes/z-offline/entries/k1").status_code == 503
                assert rtc.post("/api/kv/nodes/z-offline/clear").status_code == 503
                assert (
                    rtc.post(
                        "/api/kv/nodes/m-down/save",
                        json={"key": "k1", "model": "Qwen3-8B"},
                    ).status_code
                    == 502
                )
                assert rtc.post("/api/kv/nodes/m-down/clear").status_code == 502
    finally:
        llama.close()


# ── 6. Pre-Eviction Save Ordering Before /models/unload ──────────────────────


@pytest.mark.asyncio
async def test_pre_eviction_save_called_before_unload_in_strata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_dir = tmp_path / ".splitch_kv_cache"
    llama = _FakeLlamaServer(cache_dir)
    try:
        with _configured_agent_state(
            tmp_path,
            monkeypatch,
            llama.url,
            token="kv-tok",
            models=[LoadedModel(id="Qwen3/Coder:Q4", status="loaded")],
        ):
            await evict_primary_engine_models(agent_main)
            assert len(llama.calls) == 2
            assert llama.calls[0]["endpoint"] == "/slots/0"
            assert llama.calls[0]["action"] == "save"
            assert llama.calls[0]["filename"] == "evict_Qwen3_Coder_Q4_slot0.kv"
            assert llama.calls[0]["model"] == "Qwen3/Coder:Q4"
            assert llama.calls[1]["endpoint"] == "/models/unload"
            assert llama.calls[1]["body"] == {"model": "Qwen3/Coder:Q4"}
    finally:
        llama.close()


def test_pre_eviction_save_called_before_unload_in_telemetry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_dir = tmp_path / ".splitch_kv_cache"
    llama = _FakeLlamaServer(cache_dir)
    try:
        with _configured_agent_state(
            tmp_path,
            monkeypatch,
            llama.url,
            token="kv-tok",
            models=[LoadedModel(id="Qwen3-8B.gguf", status="loaded")],
        ):
            with TestClient(agent_main.app) as agent_tc:
                agent_main.state.snapshot.engine = "llama-server"
                agent_main.state.snapshot.engine_healthy = True
                agent_main.state.snapshot.models = [
                    LoadedModel(id="Qwen3-8B.gguf", status="loaded")
                ]
                with _agent_bridge_server(agent_tc) as agent_url:

                    async def _run() -> None:
                        cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
                        cluster.agent_token = "kv-tok"
                        cluster._poll_client = httpx.AsyncClient(
                            timeout=httpx.Timeout(5.0, connect=2.0)
                        )
                        try:
                            telemetry = NodeTelemetry(
                                node_id="gpu-1",
                                role="gpu",
                                platform="linux",
                                timestamp=time.time(),
                                engine="llama-server",
                                engine_healthy=True,
                                models=[LoadedModel(id="Qwen3-8B.gguf", status="loaded")],
                            )
                            node = NodeStatus(
                                node_id="gpu-1",
                                display_name="GPU 1",
                                role="gpu",
                                agent_url=agent_url,
                                engine_url=llama.url,
                                online=True,
                                in_flight=0,
                                telemetry=telemetry,
                            )
                            await cluster._auto_evict_loaded_models(node, telemetry)
                            assert telemetry.models[0].status == "unloaded"
                        finally:
                            await cluster._poll_client.aclose()

                    asyncio.run(_run())

            assert len(llama.calls) >= 2
            assert llama.calls[0]["endpoint"] == "/slots/0"
            assert llama.calls[0]["action"] == "save"
            assert llama.calls[0]["filename"] == "evict_Qwen3-8B.gguf_slot0.kv"
            assert llama.calls[0]["model"] == "Qwen3-8B.gguf"
            assert llama.calls[1]["endpoint"] == "/models/unload"
            assert llama.calls[1]["body"] == {"model": "Qwen3-8B.gguf"}
    finally:
        llama.close()


# ── 7. _strip_llama_managed_flags & _apply_engine_runtime_config ─────────────


def test_strip_llama_managed_flags_and_apply_runtime_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw_args = [
        "/usr/local/bin/llama-server",
        "--host",
        "0.0.0.0",
        "--port",
        "8081",
        "--slot-save-path",
        "/old/kv-dir",
        "--cache-ram",
        "4096",
        "-cram",
        "2048",
        "--slot-save-path=/another/dir",
        "--cache-ram=1024",
        "-cram=512",
        "--ctx-size",
        "8192",
        "-np=2",
        "--models-dir",
        "/models",
    ]
    stripped = agent_main._strip_llama_managed_flags(raw_args)
    assert stripped == [
        "/usr/local/bin/llama-server",
        "--host",
        "0.0.0.0",
        "--port",
        "8081",
        "--models-dir",
        "/models",
    ]

    # Verify _apply_engine_runtime_config writes --cache-ram and --slot-save-path
    systemd_dir = tmp_path / ".config" / "systemd" / "user"
    systemd_dir.mkdir(parents=True)
    unit_file = systemd_dir / "splitch-llama.service"
    unit_file.write_text(
        "[Service]\nExecStart=/usr/bin/llama-server --host 0.0.0.0 --port 8081 --slot-save-path /stale --cache-ram 512\n",
        encoding="utf-8",
    )
    storage_dir = tmp_path / "storage"
    storage_dir.mkdir()
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(agent_main, "STORAGE_PATH", str(storage_dir))
    monkeypatch.delenv("SPLITCH_KV_CACHE_DIR", raising=False)
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0))

    applied = agent_main._apply_engine_runtime_config(
        EngineRuntimeConfig(kv_paging_enabled=True, cache_ram_mib=4096)
    )
    override_file = systemd_dir / "splitch-llama.service.d" / "99-splitch-runtime.conf"
    assert override_file.is_file()
    override_txt = override_file.read_text(encoding="utf-8")
    expected_kv_dir = str(storage_dir / ".splitch_kv_cache")
    assert applied.slot_save_path == expected_kv_dir
    assert Path(expected_kv_dir).is_dir()
    assert "--cache-ram 4096" in override_txt
    assert f"--slot-save-path {shlex.quote(expected_kv_dir)}" in override_txt
    assert "/stale" not in override_txt

    # Disable KV paging -> --slot-save-path omitted, --cache-ram 0 preserved
    applied_off = agent_main._apply_engine_runtime_config(
        EngineRuntimeConfig(kv_paging_enabled=False, cache_ram_mib=0)
    )
    assert applied_off.kv_paging_enabled is False
    override_txt_off = override_file.read_text(encoding="utf-8")
    assert "--slot-save-path" not in override_txt_off
    assert "--cache-ram 0" in override_txt_off


# ── 8. Chat API KV Prompt Pinning & Pre-Eviction Restore Integration ───────────


def test_chat_api_pins_cache_prompt_id_slot_and_restores_evict_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_dir = tmp_path / ".splitch_kv_cache"
    llama = _FakeLlamaServer(cache_dir)
    try:
        with _configured_agent_state(tmp_path, monkeypatch, llama.url, token="kv-tok"):
            agent_tc = TestClient(agent_main.app)
            # Pre-seed an eviction snapshot for Qwen3-8B
            r_pre = agent_tc.post(
                "/kv/save",
                json={"key": "evict_Qwen3-8B_slot0", "model": "Qwen3-8B", "slot_id": 0},
                headers={"Authorization": "Bearer kv-tok"},
            )
            assert r_pre.status_code == 200 and r_pre.json()["ok"] is True
            llama.calls.clear()

            with _agent_bridge_server(agent_tc) as agent_url:
                cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
                cluster.agent_token = "kv-tok"
                cluster.nodes["gpu-1"] = NodeStatus(
                    node_id="gpu-1",
                    display_name="GPU 1",
                    role="gpu",
                    agent_url=agent_url,
                    engine_url=llama.url,
                    online=True,
                    telemetry=NodeTelemetry(
                        node_id="gpu-1",
                        role="gpu",
                        platform="linux",
                        timestamp=time.time(),
                        engine="llama-server",
                        engine_healthy=True,
                        models=[LoadedModel(id="Qwen3-8B", status="loaded")],
                        kv_cache_keys=["evict_Qwen3-8B_slot0"],
                    ),
                )
                cluster.aliases["fast"] = AliasConfig(
                    alias="fast",
                    task_kind="chat",
                    primary_node="gpu-1",
                    primary_model="Qwen3-8B",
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
                with TestClient(app) as rtc:
                    conv = rtc.post(
                        "/api/chat/conversations",
                        json={"title": "KV Chat", "model": "fast", "tools_enabled": False},
                    ).json()
                    resp = rtc.post(
                        f"/api/chat/conversations/{conv['id']}/send",
                        json={"content": "Resume from KV snapshot"},
                    )
                    assert resp.status_code == 200, resp.text
                    body_txt = resp.text

                # Verify restore happened, chat request pinned cache_prompt & id_slot, and meta reported kv_cache
                restore_calls = [c for c in llama.calls if c.get("action") == "restore"]
                chat_calls = [c for c in llama.calls if c.get("endpoint") == "/v1/chat/completions"]
                assert len(restore_calls) == 1
                assert restore_calls[0]["filename"] == "evict_Qwen3-8B_slot0.kv"
                assert len(chat_calls) == 1
                assert chat_calls[0]["body"]["cache_prompt"] is True
                assert chat_calls[0]["body"]["id_slot"] == 0
                assert '"kv_cache"' in body_txt
                assert '"evict_Qwen3-8B_slot0"' in body_txt

                # Also verify ChatStore persisted assistant kv_cache metadata
                store = ChatStore(tmp_path / "chats.db")
                msgs = store.list_messages(conv["id"])
                asst = [m for m in msgs if m.role == "assistant"]
                assert len(asst) == 1
                meta = asst[0].meta
                assert meta["kv_cache"]["restored"] is True
                assert meta["kv_cache"]["key"] == "evict_Qwen3-8B_slot0"
                assert os.path.isfile(cache_dir / "evict_Qwen3-8B_slot0.kv")
    finally:
        llama.close()
