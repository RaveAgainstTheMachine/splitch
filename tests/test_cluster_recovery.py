"""Heterogeneous cluster chaos, VRAM admission, failover, hysteresis & recovery tests."""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
import time
from collections.abc import AsyncIterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import httpx
import pytest

from backend.router import app as router_mod
from backend.router.config import GuardConfig
from backend.router.policy import resolve_route
from backend.shared.models import (
    AliasConfig,
    ControlState,
    LoadedModel,
    NodeStatus,
    NodeTelemetry,
)


class _LoopbackNodeServer:
    """Real loopback HTTP server emulating a Splitch node agent + engine proxy."""

    def __init__(
        self,
        *,
        node_id: str,
        role: str,
        platform: str,
        gpu_name: str,
        vram_total_mb: float,
        vram_free_mb: float,
        models: list[LoadedModel],
        ram_total_mb: float = 32768.0,
    ) -> None:
        self.node_id = node_id
        self.role = role
        self.platform = platform
        self.gpu_name = gpu_name
        self.vram_total_mb = vram_total_mb
        self.vram_free_mb = vram_free_mb
        self.ram_total_mb = ram_total_mb
        self.models = list(models)
        self.non_llm_vram_mb: float = 0.0
        self.gpu_util_percent: float = 5.0
        self.engine_healthy: bool = True

        self.lock = threading.Lock()
        self.fail_status: int | None = None
        self.stream_first_chunk_sent: threading.Event | None = None
        self.stream_release_gate: threading.Event | None = None
        self.calls: list[dict[str, Any]] = []

        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.base_url: str = ""

    def telemetry_payload(self) -> dict[str, Any]:
        with self.lock:
            t = NodeTelemetry(
                node_id=self.node_id,
                role=self.role,  # type: ignore[arg-type]
                platform=self.platform,
                timestamp=time.time(),
                online=True,
                ram_total_mb=self.ram_total_mb,
                ram_available_mb=self.ram_total_mb * 0.75,
                gpu_name=self.gpu_name,
                vram_total_mb=self.vram_total_mb,
                vram_used_mb=max(0.0, self.vram_total_mb - self.vram_free_mb),
                vram_free_mb=self.vram_free_mb,
                gpu_util_percent=self.gpu_util_percent,
                non_llm_vram_mb=self.non_llm_vram_mb,
                storage_mounted=True,
                engine="llama-server",
                engine_healthy=self.engine_healthy,
                engine_url=self.base_url,
                models=list(self.models),
            )
        return t.model_dump(mode="json")

    def start(self) -> str:
        node = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                return

            def _send_json(self, status: int, payload: dict[str, Any]) -> None:
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(raw)
                self.wfile.flush()

            def do_GET(self) -> None:
                if self.path.split("?", 1)[0] == "/metrics":
                    self._send_json(200, node.telemetry_payload())
                    return
                self._send_json(404, {"error": "not_found"})

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                raw_body = self.rfile.read(length) if length > 0 else b""
                body = json.loads(raw_body.decode("utf-8")) if raw_body else {}
                path = self.path.split("?", 1)[0]

                if path in ("/models/unload", "/kv/save"):
                    self._send_json(200, {"ok": True})
                    return

                if path in ("/engine/proxy/v1/chat/completions", "/v1/chat/completions"):
                    model = str(body.get("model") or "")
                    is_stream = bool(body.get("stream", False))
                    with node.lock:
                        node.calls.append({"path": path, "model": model, "stream": is_stream})
                        fail_code = node.fail_status
                        started_ev = node.stream_first_chunk_sent
                        release_ev = node.stream_release_gate

                    if fail_code is not None:
                        self._send_json(fail_code, {"error": f"{node.node_id} unavailable"})
                        return

                    if not is_stream:
                        self._send_json(
                            200,
                            {
                                "id": f"chatcmpl-{node.node_id}",
                                "object": "chat.completion",
                                "created": int(time.time()),
                                "model": model,
                                "choices": [
                                    {
                                        "index": 0,
                                        "finish_reason": "stop",
                                        "message": {
                                            "role": "assistant",
                                            "content": f"ok from {node.node_id}:{model}",
                                        },
                                    }
                                ],
                                "usage": {"prompt_tokens": 6, "completion_tokens": 4},
                            },
                        )
                        return

                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "close")
                    self.end_headers()

                    chunk1 = {
                        "id": f"chatcmpl-{node.node_id}",
                        "object": "chat.completion.chunk",
                        "model": model,
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"role": "assistant", "content": f"chunk1-{node.node_id} "},
                                "finish_reason": None,
                            }
                        ],
                    }
                    self.wfile.write(f"data: {json.dumps(chunk1)}\n\n".encode())
                    self.wfile.flush()

                    if started_ev is not None:
                        started_ev.set()
                    if release_ev is not None:
                        release_ev.wait(timeout=10.0)

                    chunk2 = {
                        "id": f"chatcmpl-{node.node_id}",
                        "object": "chat.completion.chunk",
                        "model": model,
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"content": f"chunk2-{model}"},
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": {"prompt_tokens": 6, "completion_tokens": 2},
                    }
                    self.wfile.write(f"data: {json.dumps(chunk2)}\n\n".encode())
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                    return

                self._send_json(404, {"error": f"unknown path {path}"})

        class _ReuseThreadingHTTPServer(ThreadingHTTPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._server = _ReuseThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        host, port = self._server.server_address[:2]
        self.base_url = f"http://{host}:{port}"
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )
        self._thread.start()
        return self.base_url

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None


def _make_gpu_rig_server() -> _LoopbackNodeServer:
    return _LoopbackNodeServer(
        node_id="gpu-rig",
        role="gpu",
        platform="linux",
        gpu_name="NVIDIA RTX 4090",
        vram_total_mb=24576.0,
        vram_free_mb=12000.0,
        models=[
            LoadedModel(id="qwen3-27b", status="loaded"),
            LoadedModel(id="llama-70b", status="unloaded"),
            LoadedModel(id="cold-a:12b", status="unloaded"),
            LoadedModel(id="cold-b:12b", status="unloaded"),
        ],
    )


def _make_mac_mini_server() -> _LoopbackNodeServer:
    return _LoopbackNodeServer(
        node_id="mac-mini",
        role="unified",
        platform="darwin",
        gpu_name="Apple M2 Pro",
        vram_total_mb=16384.0,
        vram_free_mb=12288.0,
        ram_total_mb=16384.0,
        models=[
            LoadedModel(id="qwen3-9b", status="loaded"),
        ],
    )


def _node_status_from_server(
    srv: _LoopbackNodeServer,
    *,
    display_name: str,
    yield_on_gaming: bool,
) -> NodeStatus:
    telemetry = NodeTelemetry.model_validate(srv.telemetry_payload())
    return NodeStatus(
        node_id=srv.node_id,
        display_name=display_name,
        role=srv.role,  # type: ignore[arg-type]
        yield_on_gaming=yield_on_gaming,
        agent_url=srv.base_url,
        engine_url=srv.base_url,
        online=True,
        ever_online=True,
        telemetry=telemetry,
    )


@contextlib.asynccontextmanager
async def _heterogeneous_cluster(
    monkeypatch: pytest.MonkeyPatch,
    gpu_srv: _LoopbackNodeServer,
    mac_srv: _LoopbackNodeServer,
    *,
    offline_threshold: int = 3,
    online_threshold: int = 2,
) -> AsyncIterator[httpx.AsyncClient]:
    monkeypatch.setattr(router_mod, "API_KEY", "")
    monkeypatch.setattr(router_mod, "API_KEY_HASH", "")

    cluster = router_mod.cluster
    old_nodes = dict(cluster.nodes)
    old_aliases = dict(cluster.aliases)
    old_control = cluster.control.model_copy(deep=True)
    old_guards = cluster.config.guards.model_copy(deep=True)
    old_offline_thresh = cluster.config.router.health_offline_threshold
    old_online_thresh = cluster.config.router.health_online_threshold
    old_proxy_client = cluster._proxy_client
    old_poll_client = cluster._poll_client
    old_slots = dict(cluster.active_model_slots)
    old_vram = dict(cluster.reserved_vram_mb)
    old_cb_metrics = dict(cluster.metric_circuit_breaks)
    old_gy_metrics = dict(cluster.metric_gaming_yields)
    old_fo_metrics = dict(cluster.metric_failovers)
    old_agent_token = cluster.agent_token
    old_priv_key = cluster.router_private_key

    cluster.nodes.clear()
    cluster.aliases.clear()
    cluster.active_model_slots.clear()
    cluster.reserved_vram_mb.clear()
    cluster.metric_circuit_breaks.clear()
    cluster.metric_gaming_yields.clear()
    cluster.metric_failovers.clear()
    cluster.agent_token = ""
    cluster.router_private_key = None
    cluster.control = ControlState()
    cluster.config.guards = GuardConfig(
        min_vram_free_mb=4096.0,
        non_llm_vram_threshold_mb=4096.0,
        yield_cooldown_s=60.0,
        auto_evict_on_yield=False,
    )
    cluster.config.router.health_offline_threshold = offline_threshold
    cluster.config.router.health_online_threshold = online_threshold

    cluster.nodes["gpu-rig"] = _node_status_from_server(
        gpu_srv, display_name="Linux GPU Rig", yield_on_gaming=True
    )
    cluster.nodes["mac-mini"] = _node_status_from_server(
        mac_srv, display_name="Mac Mini M2", yield_on_gaming=False
    )

    cluster.aliases["heavy"] = AliasConfig(
        alias="heavy",
        task_kind="chat",
        primary_node="gpu-rig",
        primary_model="qwen3-27b",
        fallback_node="mac-mini",
        fallback_model="qwen3-9b",
    )
    cluster.aliases["fast"] = AliasConfig(
        alias="fast",
        task_kind="chat",
        primary_node="mac-mini",
        primary_model="qwen3-9b",
        fallback_node="gpu-rig",
        fallback_model="qwen3-27b",
    )
    cluster.aliases["xl"] = AliasConfig(
        alias="xl",
        task_kind="chat",
        primary_node="gpu-rig",
        primary_model="llama-70b",
        fallback_node="mac-mini",
        fallback_model="qwen3-9b",
    )
    cluster.aliases["cold-a"] = AliasConfig(
        alias="cold-a",
        task_kind="chat",
        primary_node="gpu-rig",
        primary_model="cold-a:12b",
        fallback_node="mac-mini",
        fallback_model="qwen3-9b",
    )
    cluster.aliases["cold-b"] = AliasConfig(
        alias="cold-b",
        task_kind="chat",
        primary_node="gpu-rig",
        primary_model="cold-b:12b",
        fallback_node="mac-mini",
        fallback_model="qwen3-9b",
    )

    timeout = httpx.Timeout(connect=2.0, read=10.0, write=5.0, pool=5.0)
    cluster._proxy_client = httpx.AsyncClient(timeout=timeout)
    cluster._poll_client = httpx.AsyncClient(timeout=timeout)

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=router_mod.app),
            base_url="http://127.0.0.1:8080",
        ) as api_client:
            yield api_client
    finally:
        if cluster._proxy_client is not None:
            await cluster._proxy_client.aclose()
        if cluster._poll_client is not None:
            await cluster._poll_client.aclose()
        cluster._proxy_client = old_proxy_client
        cluster._poll_client = old_poll_client
        cluster.nodes.clear()
        cluster.nodes.update(old_nodes)
        cluster.aliases.clear()
        cluster.aliases.update(old_aliases)
        cluster.control = old_control
        cluster.config.guards = old_guards
        cluster.config.router.health_offline_threshold = old_offline_thresh
        cluster.config.router.health_online_threshold = old_online_thresh
        cluster.active_model_slots.clear()
        cluster.active_model_slots.update(old_slots)
        cluster.reserved_vram_mb.clear()
        cluster.reserved_vram_mb.update(old_vram)
        cluster.metric_circuit_breaks.clear()
        cluster.metric_circuit_breaks.update(old_cb_metrics)
        cluster.metric_gaming_yields.clear()
        cluster.metric_gaming_yields.update(old_gy_metrics)
        cluster.metric_failovers.clear()
        cluster.metric_failovers.update(old_fo_metrics)
        cluster.agent_token = old_agent_token
        cluster.router_private_key = old_priv_key


def _assert_zero_leaked_leases() -> None:
    cluster = router_mod.cluster
    assert cluster.active_model_slots == {}
    assert cluster.reserved_vram_mb == {}
    for node in cluster.nodes.values():
        assert node.in_flight == 0, f"Leaked in_flight={node.in_flight} on {node.node_id}"


# ── 1. Concurrent Multi-Node Streaming & VRAM Admission Control ──────────────


@pytest.mark.asyncio
async def test_concurrent_multinode_streaming_and_zero_leaked_leases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gpu_srv = _make_gpu_rig_server()
    mac_srv = _make_mac_mini_server()
    gpu_srv.start()
    mac_srv.start()
    try:
        async with _heterogeneous_cluster(monkeypatch, gpu_srv, mac_srv) as client:
            async def _oai_stream(model: str) -> tuple[int, dict[str, str], str]:
                async with client.stream(
                    "POST",
                    "/v1/chat/completions",
                    json={
                        "model": model,
                        "stream": True,
                        "messages": [{"role": "user", "content": f"hi {model}"}],
                    },
                ) as resp:
                    body = (await resp.aread()).decode("utf-8")
                    return resp.status_code, dict(resp.headers), body

            async def _anth_stream(model: str) -> tuple[int, dict[str, str], str]:
                async with client.stream(
                    "POST",
                    "/v1/messages",
                    json={
                        "model": model,
                        "max_tokens": 64,
                        "stream": True,
                        "messages": [{"role": "user", "content": f"hi {model}"}],
                    },
                ) as resp:
                    body = (await resp.aread()).decode("utf-8")
                    return resp.status_code, dict(resp.headers), body

            results = await asyncio.gather(
                _oai_stream("heavy"),
                _oai_stream("heavy"),
                _oai_stream("fast"),
                _oai_stream("fast"),
                _anth_stream("claude-3-5-sonnet-20241022"),
                _anth_stream("claude-3-5-haiku-20241022"),
            )

            expected_nodes = [
                "gpu-rig",
                "gpu-rig",
                "mac-mini",
                "mac-mini",
                "gpu-rig",
                "mac-mini",
            ]
            for idx, ((status, headers, body), expected_node) in enumerate(
                zip(results, expected_nodes, strict=True)
            ):
                assert status == 200, f"stream {idx} failed with {status}: {body}"
                assert headers.get("x-splitch-node") == expected_node
                if idx < 4:
                    assert "data: [DONE]" in body
                    assert f"chunk1-{expected_node}" in body
                else:
                    assert "event: message_start" in body
                    assert "event: content_block_delta" in body
                    assert "event: message_stop" in body

            _assert_zero_leaked_leases()
    finally:
        gpu_srv.stop()
        mac_srv.stop()


@pytest.mark.asyncio
async def test_vram_admission_control_prevents_double_booking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gpu_srv = _make_gpu_rig_server()
    mac_srv = _make_mac_mini_server()
    gpu_srv.start()
    mac_srv.start()
    try:
        async with _heterogeneous_cluster(monkeypatch, gpu_srv, mac_srv) as _client:
            cluster = router_mod.cluster
            gpu_rig = cluster.nodes["gpu-rig"]

            # Cold 70B model exceeds 24 GB VRAM outright -> spills to mac-mini with vram_low
            xl_decision, xl_reasons = resolve_route(
                endpoint="/v1/chat/completions",
                requested_model="xl",
                body={"model": "xl", "messages": [{"role": "user", "content": "hi"}]},
                nodes=cluster.nodes,
                aliases=cluster.aliases,
                control=cluster.control,
                guards=cluster.config.guards,
                reserved_vram_mb=cluster.reserved_vram_mb,
                active_model_slots=cluster.active_model_slots,
            )
            assert xl_decision is not None
            assert xl_decision.node.node_id == "mac-mini"
            assert xl_decision.fallback_reason == "gpu-rig_vram_low"
            assert any("vram_low" in r for r in xl_reasons)

            # Without an active lease, cold-b:12b (~8.0 GB) fits in 12 GB free on gpu-rig
            idle_decision, _ = resolve_route(
                endpoint="/v1/chat/completions",
                requested_model="cold-b",
                body={"model": "cold-b", "messages": [{"role": "user", "content": "hi"}]},
                nodes=cluster.nodes,
                aliases=cluster.aliases,
                control=cluster.control,
                guards=cluster.config.guards,
                reserved_vram_mb=cluster.reserved_vram_mb,
                active_model_slots=cluster.active_model_slots,
            )
            assert idle_decision is not None
            assert idle_decision.node.node_id == "gpu-rig"

            # Hold a real GpuSlotLease reserving 8500 MB for cold-a:12b on gpu-rig
            # Remaining effective_free = 12000 - 8500 = 3500 < max(4096, est_vram_mb)
            lease = cluster.acquire_gpu_lease(gpu_rig, "cold-a:12b", est_vram_mb=8500.0)
            try:
                assert ("gpu-rig", "cold-a:12b") in cluster.reserved_vram_mb
                assert gpu_rig.in_flight == 1

                spill_decision, spill_reasons = resolve_route(
                    endpoint="/v1/chat/completions",
                    requested_model="cold-b",
                    body={"model": "cold-b", "messages": [{"role": "user", "content": "hi"}]},
                    nodes=cluster.nodes,
                    aliases=cluster.aliases,
                    control=cluster.control,
                    guards=cluster.config.guards,
                    reserved_vram_mb=cluster.reserved_vram_mb,
                    active_model_slots=cluster.active_model_slots,
                )
                assert spill_decision is not None
                assert spill_decision.node.node_id == "mac-mini"
                assert spill_decision.fallback_reason == "gpu-rig_vram_low"
                assert "gpu-rig:gpu-rig_vram_low" in spill_reasons
            finally:
                lease.release()

            _assert_zero_leaked_leases()

            # Once lease is released, cold-b is admitted on gpu-rig again
            recovered_decision, _ = resolve_route(
                endpoint="/v1/chat/completions",
                requested_model="cold-b",
                body={"model": "cold-b", "messages": [{"role": "user", "content": "hi"}]},
                nodes=cluster.nodes,
                aliases=cluster.aliases,
                control=cluster.control,
                guards=cluster.config.guards,
                reserved_vram_mb=cluster.reserved_vram_mb,
                active_model_slots=cluster.active_model_slots,
            )
            assert recovered_decision is not None
            assert recovered_decision.node.node_id == "gpu-rig"
    finally:
        gpu_srv.stop()
        mac_srv.stop()


# ── 2. Mid-Load Gaming-Mode Yield & Pre-First-Chunk Failover ─────────────────


@pytest.mark.asyncio
async def test_mid_load_gaming_mode_yield_and_telemetry_auto_yield(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gpu_srv = _make_gpu_rig_server()
    mac_srv = _make_mac_mini_server()
    gpu_srv.start()
    mac_srv.start()
    try:
        async with _heterogeneous_cluster(monkeypatch, gpu_srv, mac_srv) as client:
            cluster = router_mod.cluster
            started_ev = threading.Event()
            release_ev = threading.Event()
            with gpu_srv.lock:
                gpu_srv.stream_first_chunk_sent = started_ev
                gpu_srv.stream_release_gate = release_ev

            async def _slow_gpu_stream() -> tuple[int, dict[str, str], str]:
                async with client.stream(
                    "POST",
                    "/v1/chat/completions",
                    json={
                        "model": "heavy",
                        "stream": True,
                        "messages": [{"role": "user", "content": "long running task"}],
                    },
                ) as resp:
                    body = (await resp.aread()).decode("utf-8")
                    return resp.status_code, dict(resp.headers), body

            in_flight_task = asyncio.create_task(_slow_gpu_stream())
            try:
                assert await asyncio.to_thread(started_ev.wait, 5.0), (
                    "Slow gpu-rig stream did not emit first chunk in time"
                )
                assert cluster.nodes["gpu-rig"].in_flight == 1

                # Flip manual Gaming Mode while gpu-rig stream is mid-flight
                cluster.control.gaming_mode = True

                # New heavy request must spill to mac-mini
                resp_heavy = await client.post(
                    "/v1/chat/completions",
                    json={
                        "model": "heavy",
                        "messages": [{"role": "user", "content": "route while gaming"}],
                    },
                )
                assert resp_heavy.status_code == 200
                assert resp_heavy.headers.get("x-splitch-node") == "mac-mini"
                assert resp_heavy.headers.get("x-splitch-fallback") == "gaming_mode"

                # New auto request (with tools -> selects heavy) must also spill to mac-mini
                resp_auto = await client.post(
                    "/v1/chat/completions",
                    json={
                        "model": "auto",
                        "tools": [{"type": "function", "function": {"name": "ping"}}],
                        "messages": [{"role": "user", "content": "auto while gaming"}],
                    },
                )
                assert resp_auto.status_code == 200
                assert resp_auto.headers.get("x-splitch-node") == "mac-mini"
                assert resp_auto.headers.get("x-splitch-fallback") == "gaming_mode"
            finally:
                release_ev.set()

            slow_status, slow_headers, slow_body = await in_flight_task
            assert slow_status == 200
            assert slow_headers.get("x-splitch-node") == "gpu-rig"
            assert "chunk1-gpu-rig" in slow_body
            assert "data: [DONE]" in slow_body
            _assert_zero_leaked_leases()

            # Now test telemetry-driven auto-yield via high non_llm_vram_mb on gpu-rig
            with gpu_srv.lock:
                gpu_srv.stream_first_chunk_sent = None
                gpu_srv.stream_release_gate = None
                gpu_srv.non_llm_vram_mb = 6144.0
            cluster.control.gaming_mode = False
            await cluster.poll_all_nodes()

            assert cluster.metric_gaming_yields.get("gpu-rig", 0) >= 1
            resp_tel = await client.post(
                "/v1/chat/completions",
                json={
                    "model": "heavy",
                    "messages": [{"role": "user", "content": "telemetry yield"}],
                },
            )
            assert resp_tel.status_code == 200
            assert resp_tel.headers.get("x-splitch-node") == "mac-mini"
            assert resp_tel.headers.get("x-splitch-fallback") == "gpu-rig_gpu_busy_app"
            _assert_zero_leaked_leases()
    finally:
        gpu_srv.stop()
        mac_srv.stop()


@pytest.mark.asyncio
async def test_pre_first_chunk_upstream_failure_failover(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gpu_srv = _make_gpu_rig_server()
    mac_srv = _make_mac_mini_server()
    gpu_srv.start()
    mac_srv.start()
    try:
        async with _heterogeneous_cluster(monkeypatch, gpu_srv, mac_srv) as client:
            # Part A: HTTP 503 before first chunk on gpu-rig -> transparent failover to mac-mini
            with gpu_srv.lock:
                gpu_srv.fail_status = 503

            async with client.stream(
                "POST",
                "/v1/chat/completions",
                json={
                    "model": "heavy",
                    "stream": True,
                    "messages": [{"role": "user", "content": "failover 503 oai"}],
                },
            ) as resp_oai:
                body_oai = (await resp_oai.aread()).decode("utf-8")
                assert resp_oai.status_code == 200
                assert resp_oai.headers.get("x-splitch-node") == "mac-mini"
                assert resp_oai.headers.get("x-splitch-fallback") == "gpu-rig_upstream_error"
                assert "chunk1-mac-mini" in body_oai
                assert "data: [DONE]" in body_oai

            async with client.stream(
                "POST",
                "/v1/messages",
                json={
                    "model": "claude-3-5-sonnet-20241022",
                    "max_tokens": 64,
                    "stream": True,
                    "messages": [{"role": "user", "content": "failover 503 anthropic"}],
                },
            ) as resp_anth:
                body_anth = (await resp_anth.aread()).decode("utf-8")
                assert resp_anth.status_code == 200
                assert resp_anth.headers.get("x-splitch-node") == "mac-mini"
                assert resp_anth.headers.get("x-splitch-fallback") == "gpu-rig_upstream_error"
                assert "event: message_start" in body_anth
                assert "event: message_stop" in body_anth

            _assert_zero_leaked_leases()

            # Part B: Real connection refused (socket closed) before first byte on gpu-rig
            router_mod.cluster.record_node_success(router_mod.cluster.nodes["gpu-rig"])
            gpu_srv.stop()

            async with client.stream(
                "POST",
                "/v1/chat/completions",
                json={
                    "model": "heavy",
                    "stream": True,
                    "messages": [{"role": "user", "content": "failover conn refused"}],
                },
            ) as resp_conn:
                body_conn = (await resp_conn.aread()).decode("utf-8")
                assert resp_conn.status_code == 200
                assert resp_conn.headers.get("x-splitch-node") == "mac-mini"
                assert resp_conn.headers.get("x-splitch-fallback") == "gpu-rig_upstream_error"
                assert "chunk1-mac-mini" in body_conn

            _assert_zero_leaked_leases()
    finally:
        gpu_srv.stop()
        mac_srv.stop()


# ── 3. Sudden Node Crash, Health Hysteresis & Circuit Breaker ────────────────


@pytest.mark.asyncio
async def test_node_crash_health_hysteresis_and_circuit_breaker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gpu_srv = _make_gpu_rig_server()
    mac_srv = _make_mac_mini_server()
    gpu_srv.start()
    mac_srv.start()
    try:
        async with _heterogeneous_cluster(
            monkeypatch, gpu_srv, mac_srv, offline_threshold=3, online_threshold=2
        ) as client:
            cluster = router_mod.cluster
            gpu_rig = cluster.nodes["gpu-rig"]
            mac_mini = cluster.nodes["mac-mini"]

            # Baseline healthy poll
            await cluster.poll_all_nodes()
            assert gpu_rig.online is True
            assert mac_mini.online is True

            # Crash mac-mini (real socket shutdown)
            mac_srv.stop()

            # Poll 1 & 2: hysteresis must keep mac-mini online
            await cluster.poll_all_nodes()
            assert mac_mini.online is True
            assert mac_mini.poll_failures == 1

            await cluster.poll_all_nodes()
            assert mac_mini.online is True
            assert mac_mini.poll_failures == 2

            # Poll 3: crosses health_offline_threshold=3 -> flips offline
            await cluster.poll_all_nodes()
            assert mac_mini.online is False
            assert mac_mini.poll_failures == 3

            # Trip circuit breaker on gpu-rig via repeated inference failures
            for _ in range(cluster.CIRCUIT_BREAKER_THRESHOLD):
                cluster.record_node_failure(gpu_rig)
            assert gpu_rig.circuit_open_until > time.time()
            assert cluster.metric_circuit_breaks.get("gpu-rig", 0) >= 1

            # resolve_route skips gpu-rig with circuit_open reason
            decision, skip_reasons = resolve_route(
                endpoint="/v1/chat/completions",
                requested_model="heavy",
                body={"model": "heavy", "messages": [{"role": "user", "content": "hi"}]},
                nodes=cluster.nodes,
                aliases=cluster.aliases,
                control=cluster.control,
                guards=cluster.config.guards,
            )
            assert decision is None
            assert "gpu-rig:gpu-rig_circuit_open" in skip_reasons
            assert "mac-mini:mac-mini_offline" in skip_reasons

            # Both nodes unavailable -> /v1/chat/completions & /v1/messages fail fast (502/503)
            t0 = time.perf_counter()
            r_oai = await client.post(
                "/v1/chat/completions",
                json={"model": "heavy", "messages": [{"role": "user", "content": "down"}]},
            )
            r_oai_stream = await client.post(
                "/v1/chat/completions",
                json={
                    "model": "heavy",
                    "stream": True,
                    "messages": [{"role": "user", "content": "down"}],
                },
            )
            r_anth = await client.post(
                "/v1/messages",
                json={
                    "model": "claude-3-5-sonnet-20241022",
                    "max_tokens": 32,
                    "messages": [{"role": "user", "content": "down"}],
                },
            )
            r_anth_stream = await client.post(
                "/v1/messages",
                json={
                    "model": "claude-3-5-sonnet-20241022",
                    "max_tokens": 32,
                    "stream": True,
                    "messages": [{"role": "user", "content": "down"}],
                },
            )
            elapsed = time.perf_counter() - t0
            assert elapsed < 3.0, f"Unavailable cluster hung for {elapsed:.2f}s"
            for resp in (r_oai, r_oai_stream, r_anth, r_anth_stream):
                assert resp.status_code in (502, 503)

            _assert_zero_leaked_leases()

            # Also verify fast 502 when gpu-rig's socket is dead (before circuit trips)
            cluster.record_node_success(gpu_rig)
            gpu_srv.stop()
            r_dead_oai = await client.post(
                "/v1/chat/completions",
                json={"model": "heavy", "messages": [{"role": "user", "content": "dead"}]},
            )
            r_dead_anth = await client.post(
                "/v1/messages",
                json={
                    "model": "claude-3-5-sonnet-20241022",
                    "max_tokens": 32,
                    "messages": [{"role": "user", "content": "dead"}],
                },
            )
            assert r_dead_oai.status_code in (502, 503)
            assert r_dead_anth.status_code in (502, 503)
            _assert_zero_leaked_leases()
    finally:
        gpu_srv.stop()
        mac_srv.stop()


# ── 4. Full Cluster Recovery & Residency Stabilization ───────────────────────


@pytest.mark.asyncio
async def test_full_cluster_recovery_and_residency_stabilization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gpu_srv = _make_gpu_rig_server()
    mac_srv = _make_mac_mini_server()
    mac_srv_restarted: _LoopbackNodeServer | None = None
    gpu_srv.start()
    mac_srv.start()
    try:
        async with _heterogeneous_cluster(
            monkeypatch, gpu_srv, mac_srv, offline_threshold=3, online_threshold=2
        ) as client:
            cluster = router_mod.cluster
            gpu_rig = cluster.nodes["gpu-rig"]
            mac_mini = cluster.nodes["mac-mini"]

            # Put cluster into degraded state: gpu-rig in gaming mode + telemetry yield,
            # mac-mini crashed and polled offline.
            cluster.control.gaming_mode = True
            with gpu_srv.lock:
                gpu_srv.non_llm_vram_mb = 6144.0
            mac_srv.stop()
            for _ in range(3):
                await cluster.poll_all_nodes()
            assert mac_mini.online is False

            # End Gaming Mode on gpu-rig and restart a fresh loopback server for mac-mini
            cluster.control.gaming_mode = False
            with gpu_srv.lock:
                gpu_srv.non_llm_vram_mb = 0.0
            gpu_rig.yield_until_ts = 0.0

            mac_srv_restarted = _make_mac_mini_server()
            new_mac_url = mac_srv_restarted.start()
            mac_mini.agent_url = new_mac_url
            mac_mini.engine_url = new_mac_url

            # Poll 1: mac-mini must stay offline until health_online_threshold=2 is met
            await cluster.poll_all_nodes()
            assert mac_mini.online is False
            assert mac_mini.poll_successes == 1

            # Poll 2: mac-mini recovers to online=True
            await cluster.poll_all_nodes()
            assert mac_mini.online is True
            assert mac_mini.poll_successes == 2

            # Simulate an expired circuit breaker on gpu-rig and verify inference success resets it
            for _ in range(cluster.CIRCUIT_BREAKER_THRESHOLD):
                cluster.record_node_failure(gpu_rig)
            gpu_rig.circuit_open_until = time.time() - 1.0  # cooldown elapsed

            # Non-streaming heavy -> returns to primary gpu-rig with no fallback header
            r_heavy = await client.post(
                "/v1/chat/completions",
                json={"model": "heavy", "messages": [{"role": "user", "content": "recovered"}]},
            )
            assert r_heavy.status_code == 200
            assert r_heavy.headers.get("x-splitch-node") == "gpu-rig"
            assert "x-splitch-fallback" not in r_heavy.headers
            assert gpu_rig.circuit_open_until == 0.0
            assert gpu_rig.consecutive_failures == 0

            # Streaming heavy -> primary gpu-rig, no fallback header
            async with client.stream(
                "POST",
                "/v1/chat/completions",
                json={
                    "model": "heavy",
                    "stream": True,
                    "messages": [{"role": "user", "content": "recovered stream"}],
                },
            ) as r_heavy_stream:
                body_hs = (await r_heavy_stream.aread()).decode("utf-8")
                assert r_heavy_stream.status_code == 200
                assert r_heavy_stream.headers.get("x-splitch-node") == "gpu-rig"
                assert "x-splitch-fallback" not in r_heavy_stream.headers
                assert "chunk1-gpu-rig" in body_hs
                assert "data: [DONE]" in body_hs

            # Fast (non-streaming & streaming) -> mac-mini serves fast again
            r_fast = await client.post(
                "/v1/chat/completions",
                json={"model": "fast", "messages": [{"role": "user", "content": "fast back"}]},
            )
            assert r_fast.status_code == 200
            assert r_fast.headers.get("x-splitch-node") == "mac-mini"
            assert "x-splitch-fallback" not in r_fast.headers

            async with client.stream(
                "POST",
                "/v1/messages",
                json={
                    "model": "claude-3-5-haiku-20241022",
                    "max_tokens": 64,
                    "stream": True,
                    "messages": [{"role": "user", "content": "fast anth stream"}],
                },
            ) as r_fast_anth:
                body_fa = (await r_fast_anth.aread()).decode("utf-8")
                assert r_fast_anth.status_code == 200
                assert r_fast_anth.headers.get("x-splitch-node") == "mac-mini"
                assert "x-splitch-fallback" not in r_fast_anth.headers
                assert "event: message_start" in body_fa
                assert "event: message_stop" in body_fa

            _assert_zero_leaked_leases()
    finally:
        gpu_srv.stop()
        mac_srv.stop()
        if mac_srv_restarted is not None:
            mac_srv_restarted.stop()
