"""Adversarial concurrency & failover tests for GpuSlotLease admission in proxy & Anthropic API."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import httpx
import pytest

from backend.router import app as router_mod
from backend.router.config import GuardConfig
from backend.shared.models import (
    AliasConfig,
    ControlState,
    LoadedModel,
    NodeStatus,
    NodeTelemetry,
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
async def test_concurrent_openai_chat_leases_prevent_primary_oversubscription(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    req1_in_flight = asyncio.Event()
    req1_release = asyncio.Event()
    primary_calls: list[str] = []
    fallback_calls: list[str] = []

    async def primary_handler(
        _method: str, _path: str, body: dict[str, Any], writer: StreamWriter
    ) -> None:
        model = str(body.get("model"))
        primary_calls.append(model)
        if model == "model-a:10b":
            req1_in_flight.set()
            await asyncio.wait_for(req1_release.wait(), timeout=5.0)
        await _write_json(
            writer,
            200,
            {
                "id": "chatcmpl-primary",
                "choices": [
                    {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "primary-ok"}}
                ],
                "usage": {"prompt_tokens": 5, "completion_tokens": 3},
            },
        )

    async def fallback_handler(
        _method: str, _path: str, body: dict[str, Any], writer: StreamWriter
    ) -> None:
        fallback_calls.append(str(body.get("model")))
        await _write_json(
            writer,
            200,
            {
                "id": "chatcmpl-fallback",
                "choices": [
                    {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "fallback-ok"}}
                ],
                "usage": {"prompt_tokens": 5, "completion_tokens": 3},
            },
        )

    srv_primary, primary_url = await _start_loopback_http(primary_handler)
    srv_fallback, fallback_url = await _start_loopback_http(fallback_handler)
    try:
        async with _cluster_harness(monkeypatch, primary_url, fallback_url) as client:
            cluster = router_mod.cluster
            task1 = asyncio.create_task(
                client.post(
                    "/v1/chat/completions",
                    json={"model": "model-a:10b", "messages": [{"role": "user", "content": "one"}]},
                )
            )
            await asyncio.wait_for(req1_in_flight.wait(), timeout=5.0)

            assert cluster.nodes["primary"].in_flight == 1
            assert ("primary", "model-a:10b") in cluster.reserved_vram_mb

            resp2 = await client.post(
                "/v1/chat/completions",
                json={"model": "model-b:10b", "messages": [{"role": "user", "content": "two"}]},
            )
            assert resp2.status_code == 200
            assert resp2.headers.get("x-splitch-node") == "fallback"
            assert resp2.headers.get("x-splitch-fallback") == "primary_vram_low"

            req1_release.set()
            resp1 = await task1
            assert resp1.status_code == 200
            assert resp1.headers.get("x-splitch-node") == "primary"

            assert primary_calls == ["model-a:10b"]
            assert fallback_calls == ["model-b:10b"]
            assert cluster.active_model_slots == {}
            assert cluster.reserved_vram_mb == {}
            assert cluster.nodes["primary"].in_flight == 0
            assert cluster.nodes["fallback"].in_flight == 0
    finally:
        srv_primary.close()
        srv_fallback.close()
        await srv_primary.wait_closed()
        await srv_fallback.wait_closed()


@pytest.mark.asyncio
async def test_concurrent_anthropic_messages_non_stream_and_stream_admission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    req1_in_flight = asyncio.Event()
    req1_release = asyncio.Event()
    stream1_in_flight = asyncio.Event()
    stream1_release = asyncio.Event()
    primary_calls: list[tuple[str, bool]] = []
    fallback_calls: list[tuple[str, bool]] = []

    async def primary_handler(
        _method: str, _path: str, body: dict[str, Any], writer: StreamWriter
    ) -> None:
        model = str(body.get("model"))
        is_stream = bool(body.get("stream", False))
        primary_calls.append((model, is_stream))
        if not is_stream:
            req1_in_flight.set()
            await asyncio.wait_for(req1_release.wait(), timeout=5.0)
            await _write_json(
                writer,
                200,
                {
                    "id": "chatcmpl-anth-p",
                    "choices": [
                        {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "anth-primary"}}
                    ],
                    "usage": {"prompt_tokens": 8, "completion_tokens": 4},
                },
            )
            return

        writer.write(
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: text/event-stream\r\n"
            b"Connection: close\r\n\r\n"
        )
        writer.write(
            f"data: {json.dumps({'choices': [{'delta': {'content': 'part1'}, 'finish_reason': None}]})}\n\n".encode()
        )
        await writer.drain()
        stream1_in_flight.set()
        await asyncio.wait_for(stream1_release.wait(), timeout=5.0)
        writer.write(
            f"data: {json.dumps({'choices': [{'delta': {'content': 'part2'}, 'finish_reason': 'stop'}], 'usage': {'prompt_tokens': 8, 'completion_tokens': 2}})}\n\n".encode()
        )
        writer.write(b"data: [DONE]\n\n")
        await writer.drain()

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
                        {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "anth-fallback"}}
                    ],
                    "usage": {"prompt_tokens": 8, "completion_tokens": 4},
                },
            )
            return

        writer.write(
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: text/event-stream\r\n"
            b"Connection: close\r\n\r\n"
        )
        writer.write(
            f"data: {json.dumps({'choices': [{'delta': {'content': 'fb-stream'}, 'finish_reason': 'stop'}], 'usage': {'prompt_tokens': 6, 'completion_tokens': 2}})}\n\n".encode()
        )
        writer.write(b"data: [DONE]\n\n")
        await writer.drain()

    srv_primary, primary_url = await _start_loopback_http(primary_handler)
    srv_fallback, fallback_url = await _start_loopback_http(fallback_handler)
    try:
        async with _cluster_harness(monkeypatch, primary_url, fallback_url) as client:
            cluster = router_mod.cluster

            # 1. Non-streaming concurrent /v1/messages admission
            t_ns1 = asyncio.create_task(
                client.post(
                    "/v1/messages",
                    json={
                        "model": "model-a:10b",
                        "max_tokens": 64,
                        "messages": [{"role": "user", "content": "ns-1"}],
                    },
                )
            )
            await asyncio.wait_for(req1_in_flight.wait(), timeout=5.0)
            r_ns2 = await client.post(
                "/v1/messages",
                json={
                    "model": "model-b:10b",
                    "max_tokens": 64,
                    "messages": [{"role": "user", "content": "ns-2"}],
                },
            )
            assert r_ns2.status_code == 200
            assert r_ns2.headers.get("x-splitch-node") == "fallback"
            assert r_ns2.headers.get("x-splitch-fallback") == "primary_vram_low"

            req1_release.set()
            r_ns1 = await t_ns1
            assert r_ns1.status_code == 200
            assert r_ns1.headers.get("x-splitch-node") == "primary"
            assert cluster.active_model_slots == {}
            assert cluster.reserved_vram_mb == {}
            assert cluster.nodes["primary"].in_flight == 0
            assert cluster.nodes["fallback"].in_flight == 0

            # 2. Streaming concurrent /v1/messages admission
            t_s1 = asyncio.create_task(
                client.post(
                    "/v1/messages",
                    json={
                        "model": "model-a:10b",
                        "max_tokens": 64,
                        "stream": True,
                        "messages": [{"role": "user", "content": "s-1"}],
                    },
                )
            )
            await asyncio.wait_for(stream1_in_flight.wait(), timeout=5.0)
            assert cluster.nodes["primary"].in_flight == 1
            assert ("primary", "model-a:10b") in cluster.reserved_vram_mb

            r_s2 = await client.post(
                "/v1/messages",
                json={
                    "model": "model-b:10b",
                    "max_tokens": 64,
                    "stream": True,
                    "messages": [{"role": "user", "content": "s-2"}],
                },
            )
            assert r_s2.status_code == 200
            assert r_s2.headers.get("x-splitch-node") == "fallback"
            assert r_s2.headers.get("x-splitch-fallback") == "primary_vram_low"
            assert "event: message_stop" in r_s2.text

            stream1_release.set()
            r_s1 = await t_s1
            assert r_s1.status_code == 200
            assert r_s1.headers.get("x-splitch-node") == "primary"
            assert "event: message_stop" in r_s1.text

            assert primary_calls == [("model-a:10b", False), ("model-a:10b", True)]
            assert fallback_calls == [("model-b:10b", False), ("model-b:10b", True)]
            assert cluster.active_model_slots == {}
            assert cluster.reserved_vram_mb == {}
            assert cluster.nodes["primary"].in_flight == 0
            assert cluster.nodes["fallback"].in_flight == 0
    finally:
        srv_primary.close()
        srv_fallback.close()
        await srv_primary.wait_closed()
        await srv_fallback.wait_closed()


@pytest.mark.asyncio
async def test_openai_streaming_503_failover_releases_primary_and_acquires_then_releases_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fb_streaming_open = asyncio.Event()
    fb_release = asyncio.Event()

    async def primary_503(
        _method: str, _path: str, _body: dict[str, Any], writer: StreamWriter
    ) -> None:
        await _write_json(writer, 503, {"error": "overloaded"})

    async def fallback_stream(
        _method: str, _path: str, _body: dict[str, Any], writer: StreamWriter
    ) -> None:
        writer.write(
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: text/event-stream\r\n"
            b"Connection: close\r\n\r\n"
        )
        writer.write(
            f"data: {json.dumps({'choices': [{'delta': {'content': 'hello '}, 'finish_reason': None}]})}\n\n".encode()
        )
        await writer.drain()
        fb_streaming_open.set()
        await asyncio.wait_for(fb_release.wait(), timeout=5.0)
        writer.write(
            f"data: {json.dumps({'choices': [{'delta': {'content': 'world'}, 'finish_reason': 'stop'}], 'usage': {'prompt_tokens': 4, 'completion_tokens': 2}})}\n\n".encode()
        )
        writer.write(b"data: [DONE]\n\n")
        await writer.drain()

    srv_primary, primary_url = await _start_loopback_http(primary_503)
    srv_fallback, fallback_url = await _start_loopback_http(fallback_stream)
    try:
        async with _cluster_harness(monkeypatch, primary_url, fallback_url) as client:
            cluster = router_mod.cluster
            req_task = asyncio.create_task(
                client.post(
                    "/v1/chat/completions",
                    json={
                        "model": "model-a:10b",
                        "stream": True,
                        "messages": [{"role": "user", "content": "failover"}],
                    },
                )
            )
            await asyncio.wait_for(fb_streaming_open.wait(), timeout=5.0)

            # Primary lease must already be released; fallback lease must be active mid-stream
            assert cluster.nodes["primary"].in_flight == 0
            assert ("primary", "model-a:10b") not in cluster.active_model_slots
            assert ("primary", "model-a:10b") not in cluster.reserved_vram_mb
            assert cluster.nodes["fallback"].in_flight == 1
            assert cluster.active_model_slots == {("fallback", "model-a:10b"): 1}
            assert ("fallback", "model-a:10b") in cluster.reserved_vram_mb

            fb_release.set()
            resp = await req_task
            assert resp.status_code == 200
            assert resp.headers.get("x-splitch-node") == "fallback"
            assert resp.headers.get("x-splitch-fallback") == "primary_upstream_error"
            assert "data: [DONE]" in resp.text

            assert cluster.active_model_slots == {}
            assert cluster.reserved_vram_mb == {}
            assert cluster.nodes["primary"].in_flight == 0
            assert cluster.nodes["fallback"].in_flight == 0
    finally:
        srv_primary.close()
        srv_fallback.close()
        await srv_primary.wait_closed()
        await srv_fallback.wait_closed()
