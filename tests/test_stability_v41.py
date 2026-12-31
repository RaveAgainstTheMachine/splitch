"""Stability, failover, circuit breaker, WS eviction, and SSE token tests for Splitch v0.41.0."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from fastapi import WebSocket

from backend.router import app as router_mod
from backend.router.config import GuardConfig, SplitchConfig
from backend.router.policy import check_node_eligibility, resolve_route
from backend.router.proxy import _extract_sse_token_update, _extract_tokens_from_sse
from backend.router.telemetry import ClusterState
from backend.shared.models import (
    AliasConfig,
    ControlState,
    LoadedModel,
    NodeStatus,
    NodeTelemetry,
    TraceEntry,
)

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
    reason = "OK" if status == 200 else "Service Unavailable"
    header = (
        f"HTTP/1.1 {status} {reason}\r\n"
        f"Content-Type: application/json\r\n"
        f"Content-Length: {len(raw)}\r\n"
        f"Connection: close\r\n\r\n"
    ).encode("latin-1")
    writer.write(header + raw)
    await writer.drain()


def _gpu_node(node_id: str, base_url: str, *, vram_free_mb: float = 11264.0) -> NodeStatus:
    return NodeStatus(
        node_id=node_id,
        display_name=node_id,
        role="gpu",
        agent_url=base_url,
        engine_url=base_url,
        online=True,
        telemetry=NodeTelemetry(
            node_id=node_id,
            role="gpu",
            platform="linux",
            timestamp=time.time(),
            vram_total_mb=16384.0,
            vram_free_mb=vram_free_mb,
            storage_mounted=True,
            engine="llama-server",
            engine_healthy=True,
            models=[
                LoadedModel(id="model-a:10b", status="unloaded"),
                LoadedModel(id="model-b:10b", status="unloaded"),
            ],
        ),
    )


@contextlib.asynccontextmanager
async def _cluster_harness(
    monkeypatch: pytest.MonkeyPatch,
    primary_url: str,
    fallback_url: str,
) -> AsyncIterator[httpx.AsyncClient]:
    monkeypatch.setattr(router_mod, "API_KEY", "")
    monkeypatch.setattr(router_mod, "API_KEY_HASH", "")

    cluster = router_mod.cluster
    old_nodes = dict(cluster.nodes)
    old_aliases = dict(cluster.aliases)
    old_control = cluster.control.model_copy(deep=True)
    old_guards = cluster.config.guards.model_copy(deep=True)
    old_client = cluster._proxy_client
    old_slots = dict(cluster.active_model_slots)
    old_vram = dict(cluster.reserved_vram_mb)

    cluster.nodes.clear()
    cluster.aliases.clear()
    cluster.active_model_slots.clear()
    cluster.reserved_vram_mb.clear()
    cluster.control = ControlState()
    cluster.config.guards = GuardConfig(min_vram_free_mb=4096.0)
    cluster.nodes["primary"] = _gpu_node("primary", primary_url)
    cluster.nodes["fallback"] = _gpu_node("fallback", fallback_url)
    for model_name in ("model-a:10b", "model-b:10b"):
        cluster.aliases[model_name] = AliasConfig(
            alias=model_name,
            task_kind="chat",
            primary_node="primary",
            primary_model=model_name,
            fallback_node="fallback",
            fallback_model=model_name,
        )
    cluster._proxy_client = httpx.AsyncClient(
        timeout=httpx.Timeout(connect=5.0, read=30.0, write=10.0, pool=10.0)
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=router_mod.app),
            base_url="http://127.0.0.1:8080",
        ) as api_client:
            yield api_client
    finally:
        if cluster._proxy_client is not None:
            await cluster._proxy_client.aclose()
        cluster._proxy_client = old_client
        cluster.nodes.clear()
        cluster.nodes.update(old_nodes)
        cluster.aliases.clear()
        cluster.aliases.update(old_aliases)
        cluster.control = old_control
        cluster.config.guards = old_guards
        cluster.active_model_slots.clear()
        cluster.active_model_slots.update(old_slots)
        cluster.reserved_vram_mb.clear()
        cluster.reserved_vram_mb.update(old_vram)


@pytest.mark.asyncio
async def test_anthropic_non_stream_and_stream_503_failover(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    primary_calls: list[tuple[str, bool]] = []
    fallback_calls: list[tuple[str, bool]] = []
    fb_stream_open = asyncio.Event()
    fb_stream_release = asyncio.Event()

    async def primary_503(
        _method: str, _path: str, body: dict[str, Any], writer: StreamWriter
    ) -> None:
        primary_calls.append((str(body.get("model")), bool(body.get("stream", False))))
        await _write_json(writer, 503, {"error": "primary overloaded"})

    async def fallback_handler(
        _method: str, _path: str, body: dict[str, Any], writer: StreamWriter
    ) -> None:
        model = str(body.get("model"))
        is_stream = bool(body.get("stream", False))
        fallback_calls.append((model, is_stream))
        if not is_stream:
            await _write_json(
                writer,
                200,
                {
                    "id": "chatcmpl-anth-fb",
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "stop",
                            "message": {"role": "assistant", "content": "fallback-non-stream-ok"},
                        }
                    ],
                    "usage": {"prompt_tokens": 7, "completion_tokens": 5},
                },
            )
            return

        writer.write(
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: text/event-stream\r\n"
            b"Connection: close\r\n\r\n"
        )
        writer.write(
            f"data: {json.dumps({'choices': [{'delta': {'content': 'fb-hello '}, 'finish_reason': None}]})}\n\n".encode()
        )
        await writer.drain()
        fb_stream_open.set()
        await asyncio.wait_for(fb_stream_release.wait(), timeout=5.0)
        writer.write(
            f"data: {json.dumps({'choices': [{'delta': {'content': 'world'}, 'finish_reason': 'stop'}], 'usage': {'prompt_tokens': 7, 'completion_tokens': 4}})}\n\n".encode()
        )
        writer.write(b"data: [DONE]\n\n")
        await writer.drain()

    srv_primary, primary_url = await _start_loopback_http(primary_503)
    srv_fallback, fallback_url = await _start_loopback_http(fallback_handler)
    try:
        async with _cluster_harness(monkeypatch, primary_url, fallback_url) as client:
            cluster = router_mod.cluster

            # 1. Non-streaming 503 failover
            ns_resp = await client.post(
                "/v1/messages",
                json={
                    "model": "model-a:10b",
                    "max_tokens": 64,
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
            assert ns_resp.status_code == 200
            assert ns_resp.headers.get("x-splitch-node") == "fallback"
            assert ns_resp.headers.get("x-splitch-fallback") == "primary_upstream_error"
            ns_body = ns_resp.json()
            assert ns_body["type"] == "message"
            assert ns_body["role"] == "assistant"
            assert ns_body["content"] == [{"type": "text", "text": "fallback-non-stream-ok"}]
            assert ns_body["usage"]["output_tokens"] == 5

            assert cluster.active_model_slots == {}
            assert cluster.reserved_vram_mb == {}
            assert cluster.nodes["primary"].in_flight == 0
            assert cluster.nodes["fallback"].in_flight == 0
            assert cluster.nodes["primary"].consecutive_failures == 1

            # 2. Streaming 503 failover (verify mid-stream lease transfer & post-stream cleanup)
            s_task = asyncio.create_task(
                client.post(
                    "/v1/messages",
                    json={
                        "model": "model-a:10b",
                        "max_tokens": 64,
                        "stream": True,
                        "messages": [{"role": "user", "content": "hi stream"}],
                    },
                )
            )
            await asyncio.wait_for(fb_stream_open.wait(), timeout=5.0)
            assert cluster.nodes["primary"].in_flight == 0
            assert ("primary", "model-a:10b") not in cluster.active_model_slots
            assert ("primary", "model-a:10b") not in cluster.reserved_vram_mb
            assert cluster.nodes["fallback"].in_flight == 1
            assert cluster.active_model_slots == {("fallback", "model-a:10b"): 1}

            fb_stream_release.set()
            s_resp = await s_task
            assert s_resp.status_code == 200
            assert s_resp.headers.get("x-splitch-node") == "fallback"
            assert s_resp.headers.get("x-splitch-fallback") == "primary_upstream_error"
            assert "event: message_start" in s_resp.text
            assert "event: content_block_delta" in s_resp.text
            assert "fb-hello " in s_resp.text
            assert "world" in s_resp.text
            assert "event: message_stop" in s_resp.text

            assert primary_calls == [("model-a:10b", False), ("model-a:10b", True)]
            assert fallback_calls == [("model-a:10b", False), ("model-a:10b", True)]
            assert cluster.active_model_slots == {}
            assert cluster.reserved_vram_mb == {}
            assert cluster.nodes["primary"].in_flight == 0
            assert cluster.nodes["fallback"].in_flight == 0
            assert cluster.nodes["primary"].consecutive_failures == 2
            assert cluster.nodes["fallback"].consecutive_failures == 0
    finally:
        srv_primary.close()
        srv_fallback.close()
        await srv_primary.wait_closed()
        await srv_fallback.wait_closed()


def test_circuit_breaker_trips_skips_and_resets(tmp_path: Path) -> None:
    cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
    cluster.nodes["primary"] = _gpu_node("primary", "http://127.0.0.1:18001")
    cluster.nodes["fallback"] = _gpu_node("fallback", "http://127.0.0.1:18002")
    cluster.aliases["model-a:10b"] = AliasConfig(
        alias="model-a:10b",
        task_kind="chat",
        primary_node="primary",
        primary_model="model-a:10b",
        fallback_node="fallback",
        fallback_model="model-a:10b",
    )

    primary = cluster.nodes["primary"]
    guards = GuardConfig(min_vram_free_mb=4096.0)
    control = ControlState()

    assert cluster.record_node_failure(primary) is False
    assert cluster.record_node_failure(primary) is False
    assert check_node_eligibility(primary, "model-a:10b", control, guards) is None

    # 3rd failure trips circuit breaker
    assert cluster.record_node_failure(primary) is True
    assert primary.consecutive_failures == 3
    assert primary.circuit_open_until > time.time()
    assert check_node_eligibility(primary, "model-a:10b", control, guards) == "primary_circuit_open"

    decision, reasons = resolve_route(
        endpoint="/v1/chat/completions",
        requested_model="model-a:10b",
        body={},
        nodes=cluster.nodes,
        aliases=cluster.aliases,
        control=control,
        guards=guards,
    )
    assert decision is not None
    assert decision.node.node_id == "fallback"
    assert decision.fallback_reason == "primary_circuit_open"
    assert "primary:primary_circuit_open" in reasons

    # Success resets failure count and closes circuit
    cluster.record_node_success(primary)
    assert primary.consecutive_failures == 0
    assert primary.circuit_open_until == 0.0
    assert check_node_eligibility(primary, "model-a:10b", control, guards) is None

    recovered, _ = resolve_route(
        endpoint="/v1/chat/completions",
        requested_model="model-a:10b",
        body={},
        nodes=cluster.nodes,
        aliases=cluster.aliases,
        control=control,
        guards=guards,
    )
    assert recovered is not None
    assert recovered.node.node_id == "primary"


@pytest.mark.asyncio
async def test_broadcast_snapshot_evicts_stalled_ws_without_blocking_healthy_ws(
    tmp_path: Path,
) -> None:
    cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
    received: list[str] = []
    stall_gate = asyncio.Event()

    class _StalledWs:
        async def send_text(self, text: str) -> None:
            _ = text
            await stall_gate.wait()

    class _HealthyWs:
        async def send_text(self, text: str) -> None:
            received.append(text)

    stalled_ws = cast(WebSocket, _StalledWs())
    healthy_ws = cast(WebSocket, _HealthyWs())
    cluster.register_ws(stalled_ws)
    cluster.register_ws(healthy_ws)

    started = time.monotonic()
    await cluster.broadcast_snapshot(send_timeout_s=0.15)
    elapsed = time.monotonic() - started

    assert elapsed < 1.0
    assert len(received) == 1
    snapshot = json.loads(received[0])
    assert "version" in snapshot
    assert "nodes" in snapshot
    assert stalled_ws not in cluster._ws_clients
    assert healthy_ws in cluster._ws_clients


@pytest.mark.asyncio
async def test_schedule_broadcast_coalesces_rapid_traces(tmp_path: Path) -> None:
    cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
    received: list[str] = []

    class _HealthyWs:
        async def send_text(self, text: str) -> None:
            received.append(text)

    cluster.register_ws(cast(WebSocket, _HealthyWs()))

    await asyncio.gather(
        *(
            cluster.record_trace(
                TraceEntry(
                    id=f"trace-{idx}",
                    timestamp=time.time(),
                    endpoint="/v1/chat/completions",
                    requested_model="model-a:10b",
                    resolved_node="primary",
                    resolved_model="model-a:10b",
                    status_code=200,
                    duration_ms=10.0,
                )
            )
            for idx in range(5)
        )
    )

    if cluster._broadcast_task is not None:
        await asyncio.wait_for(cluster._broadcast_task, timeout=2.0)

    # 5 concurrent traces must coalesce into strictly fewer than 5 broadcasts
    # even on slow Windows NTFS CI disks.
    assert 1 <= len(received) < 5
    snapshot = json.loads(received[-1])
    assert len(snapshot["traces"]) == 5


def test_sse_exact_usage_replaces_approx_count() -> None:
    delta_chunks = [
        f"data: {json.dumps({'choices': [{'delta': {'content': 'one'}}]})}\n\n".encode(),
        f"data: {json.dumps({'choices': [{'delta': {'content': 'two'}}]})}\n\n".encode(),
        f"data: {json.dumps({'choices': [{'delta': {'content': 'three'}}]})}\n\n".encode(),
    ]
    approx_total = 0
    exact_total: int | None = None
    for chunk in delta_chunks:
        delta, exact = _extract_sse_token_update(chunk)
        assert delta == 1
        assert exact is None
        approx_total += delta

    usage_chunk = (
        f"data: {json.dumps({'choices': [], 'usage': {'prompt_tokens': 10, 'completion_tokens': 42}})}\n\n"
        "data: [DONE]\n\n"
    ).encode()
    delta_u, exact_u = _extract_sse_token_update(usage_chunk)
    assert delta_u == 0
    assert exact_u == 42

    if exact_u is not None:
        exact_total = exact_u
    final_tokens = exact_total if exact_total is not None else approx_total
    assert final_tokens == 42

    combined_chunk = (
        f"data: {json.dumps({'choices': [{'delta': {'content': 'tail'}}]})}\n\n"
        f"data: {json.dumps({'choices': [], 'usage': {'completion_tokens': 42}})}\n\n"
    ).encode()
    c_delta, c_exact = _extract_sse_token_update(combined_chunk)
    assert c_delta == 1
    assert c_exact == 42
    assert _extract_tokens_from_sse(combined_chunk) == 42
