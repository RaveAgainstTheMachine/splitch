"""Independent spec-first API protocol conformance suite for Splitch v0.86.0.

Exercises the REAL `backend.router.app:app` -> REAL `backend.agent.main:app` (loopback
uvicorn with Ed25519 `req3:` authentication) -> REAL loopback `ThreadingHTTPServer`
engine stubs for `llama-server`, `strata-server`, and `mlx-lm`.

Zero internal mocks: runs against real router, real agent, and real loopback engine stubs.
`backend.*` functions or methods.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import socket
import threading
import time
from collections.abc import AsyncIterator, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import httpx
import pytest
import uvicorn
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from backend.agent import main as agent_mod
from backend.router import app as router_mod
from backend.router.config import GuardConfig
from backend.shared.bench import StreamingASGITransport
from backend.shared.models import (
    AliasConfig,
    ControlState,
    LoadedModel,
    NodeStatus,
    NodeTelemetry,
)

NODE_ID = "node-conformance"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _parse_sse_events(raw_text: str) -> list[tuple[str | None, str]]:
    """Parse SSE frames into `(event_name, data_str)` tuples."""
    events: list[tuple[str | None, str]] = []
    cur_event: str | None = None
    cur_data: list[str] = []
    for line in raw_text.splitlines():
        if not line.strip():
            if cur_data:
                events.append((cur_event, "\n".join(cur_data)))
                cur_event = None
                cur_data = []
            continue
        if line.startswith("event:"):
            cur_event = line[len("event:") :].strip()
        elif line.startswith("data:"):
            cur_data.append(line[len("data:") :].strip())
    if cur_data:
        events.append((cur_event, "\n".join(cur_data)))
    return events


class _StubEngineServer:
    """Real loopback ThreadingHTTPServer emulating an external inference engine."""

    def __init__(self, engine_name: str, default_models: list[str]) -> None:
        self.engine_name = engine_name
        self.default_models = list(default_models)
        self.requests: list[dict[str, Any]] = []
        self.next_error_status: int | None = None
        self.slow_stream_gate: threading.Event | None = None
        self.first_chunk_sent = threading.Event()
        self._lock = threading.Lock()
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._make_handler())
        self._server.daemon_threads = True
        host, port = self._server.server_address[:2]
        self.url = f"http://{host}:{port}"
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.05},
            name=f"stub-{engine_name}",
            daemon=True,
        )

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        if self.slow_stream_gate is not None:
            self.slow_stream_gate.set()
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=3.0)

    def reset(self) -> None:
        with self._lock:
            self.requests.clear()
            self.next_error_status = None
            self.slow_stream_gate = None
            self.first_chunk_sent.clear()

    def _record(self, method: str, path: str, body: Any, headers: dict[str, str]) -> None:
        with self._lock:
            self.requests.append(
                {
                    "engine": self.engine_name,
                    "method": method,
                    "path": path,
                    "body": body,
                    "headers": headers,
                }
            )

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        stub = self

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

            def _send_sse(self, frames: list[bytes], *, hold_after_first: bool = False) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                try:
                    for idx, frame in enumerate(frames):
                        self.wfile.write(frame)
                        self.wfile.flush()
                        if idx == 0 and hold_after_first:
                            stub.first_chunk_sent.set()
                            gate = stub.slow_stream_gate
                            if gate is not None:
                                gate.wait(timeout=3.0)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return

            def do_GET(self) -> None:
                stub._record("GET", self.path, None, dict(self.headers.items()))
                if self.path == "/health":
                    self._send_json(200, {"status": "ok", "engine": stub.engine_name})
                    return
                if self.path == "/v1/models":
                    self._send_json(
                        200,
                        {
                            "object": "list",
                            "data": [
                                {"id": m, "object": "model", "owned_by": stub.engine_name}
                                for m in stub.default_models
                            ],
                        },
                    )
                    return
                self._send_json(404, {"error": {"message": f"unknown GET {self.path}"}})

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(length) if length > 0 else b""
                try:
                    body: dict[str, Any] = json.loads(raw.decode("utf-8")) if raw else {}
                except ValueError:
                    body = {}
                stub._record("POST", self.path, body, dict(self.headers.items()))

                err_status = stub.next_error_status
                if err_status is not None:
                    self._send_json(
                        err_status,
                        {
                            "error": {
                                "message": f"simulated upstream {err_status} from {stub.engine_name}",
                                "type": "upstream_error",
                                "code": err_status,
                            }
                        },
                    )
                    return

                model = str(body.get("model") or stub.default_models[0])
                is_stream = bool(body.get("stream", False))

                if self.path == "/v1/chat/completions":
                    self._handle_chat_completions(body, model, is_stream)
                    return
                if self.path == "/v1/responses":
                    self._handle_responses(body, model, is_stream)
                    return
                if self.path == "/v1/completions":
                    prompt = str(body.get("prompt") or "")
                    self._send_json(
                        200,
                        {
                            "id": "cmpl-conformance",
                            "object": "text_completion",
                            "model": model,
                            "choices": [
                                {
                                    "index": 0,
                                    "text": f"completed:{prompt}",
                                    "finish_reason": "stop",
                                }
                            ],
                            "usage": {"prompt_tokens": 6, "completion_tokens": 4, "total_tokens": 10},
                        },
                    )
                    return
                if self.path == "/infill":
                    prefix = str(body.get("input_prefix") or "")
                    suffix = str(body.get("input_suffix") or "")
                    self._send_json(
                        200,
                        {
                            "content": f"infill({prefix}|{suffix})",
                            "model": model,
                            "stop": True,
                        },
                    )
                    return
                if self.path == "/v1/embeddings":
                    inp = body.get("input")
                    items = inp if isinstance(inp, list) else [inp]
                    self._send_json(
                        200,
                        {
                            "object": "list",
                            "model": model,
                            "data": [
                                {
                                    "object": "embedding",
                                    "index": i,
                                    "embedding": [0.125 * (i + 1), -0.25, 0.5, 0.75],
                                }
                                for i, _ in enumerate(items)
                            ],
                            "usage": {"prompt_tokens": 8, "total_tokens": 8},
                        },
                    )
                    return
                self._send_json(404, {"error": {"message": f"unknown POST {self.path}"}})

            def _handle_chat_completions(
                self, body: dict[str, Any], model: str, is_stream: bool
            ) -> None:
                messages = body.get("messages") or []
                tools = body.get("tools") or []
                resp_fmt = body.get("response_format")
                has_tool_result = any(
                    isinstance(m, dict) and m.get("role") == "tool" for m in messages
                )

                # Multi-round tool call simulation
                if tools and not has_tool_result:
                    fn_name = tools[0]["function"]["name"]
                    tool_call_id = "call_weather_001"
                    tool_args = json.dumps({"city": "Seattle"})
                    if is_stream:
                        chunk1 = {
                            "id": "chatcmpl-tool-stream",
                            "object": "chat.completion.chunk",
                            "model": model,
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {
                                        "role": "assistant",
                                        "tool_calls": [
                                            {
                                                "index": 0,
                                                "id": tool_call_id,
                                                "type": "function",
                                                "function": {"name": fn_name, "arguments": tool_args},
                                            }
                                        ],
                                    },
                                    "finish_reason": None,
                                }
                            ],
                        }
                        chunk2 = {
                            "id": "chatcmpl-tool-stream",
                            "object": "chat.completion.chunk",
                            "model": model,
                            "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                            "usage": {"prompt_tokens": 18, "completion_tokens": 9},
                        }
                        self._send_sse(
                            [
                                f"data: {json.dumps(chunk1)}\n\n".encode(),
                                f"data: {json.dumps(chunk2)}\n\n".encode(),
                                b"data: [DONE]\n\n",
                            ]
                        )
                        return

                    self._send_json(
                        200,
                        {
                            "id": "chatcmpl-tool-1",
                            "object": "chat.completion",
                            "model": model,
                            "choices": [
                                {
                                    "index": 0,
                                    "finish_reason": "tool_calls",
                                    "message": {
                                        "role": "assistant",
                                        "content": None,
                                        "tool_calls": [
                                            {
                                                "id": tool_call_id,
                                                "type": "function",
                                                "function": {"name": fn_name, "arguments": tool_args},
                                            }
                                        ],
                                    },
                                }
                            ],
                            "usage": {"prompt_tokens": 18, "completion_tokens": 9, "total_tokens": 27},
                        },
                    )
                    return

                if has_tool_result:
                    tool_msg = next(
                        m for m in reversed(messages) if isinstance(m, dict) and m.get("role") == "tool"
                    )
                    reply_text = f"tool-final:{tool_msg.get('tool_call_id')}:{tool_msg.get('content')}"
                elif isinstance(resp_fmt, dict) and resp_fmt.get("type") in (
                    "json_schema",
                    "json_object",
                ):
                    reply_text = json.dumps(
                        {"status": "ok", "format": resp_fmt.get("type"), "engine": stub.engine_name}
                    )
                else:
                    reply_text = f"ok-from-{stub.engine_name}:{model}"

                if is_stream:
                    mid = max(1, len(reply_text) // 2)
                    p1, p2 = reply_text[:mid], reply_text[mid:]
                    c1 = {
                        "id": f"chatcmpl-{stub.engine_name}-s",
                        "object": "chat.completion.chunk",
                        "model": model,
                        "choices": [{"index": 0, "delta": {"role": "assistant", "content": p1}, "finish_reason": None}],
                    }
                    c2 = {
                        "id": f"chatcmpl-{stub.engine_name}-s",
                        "object": "chat.completion.chunk",
                        "model": model,
                        "choices": [{"index": 0, "delta": {"content": p2}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 12, "completion_tokens": 6, "total_tokens": 18},
                    }
                    self._send_sse(
                        [
                            f"data: {json.dumps(c1)}\n\n".encode(),
                            f"data: {json.dumps(c2)}\n\n".encode(),
                            b"data: [DONE]\n\n",
                        ],
                        hold_after_first=stub.slow_stream_gate is not None,
                    )
                    return

                self._send_json(
                    200,
                    {
                        "id": f"chatcmpl-{stub.engine_name}",
                        "object": "chat.completion",
                        "model": model,
                        "choices": [
                            {
                                "index": 0,
                                "finish_reason": "stop",
                                "message": {"role": "assistant", "content": reply_text},
                            }
                        ],
                        "usage": {"prompt_tokens": 12, "completion_tokens": 6, "total_tokens": 18},
                    },
                )

            def _handle_responses(
                self, body: dict[str, Any], model: str, is_stream: bool
            ) -> None:
                if is_stream:
                    ev1 = {
                        "type": "response.output_text.delta",
                        "delta": "hello ",
                    }
                    ev2 = {
                        "type": "response.output_text.delta",
                        "delta": "responses",
                    }
                    ev3 = {
                        "type": "response.completed",
                        "response": {
                            "id": "resp-stream-1",
                            "model": model,
                            "status": "completed",
                            "usage": {"input_tokens": 10, "output_tokens": 5},
                        },
                    }
                    self._send_sse(
                        [
                            f"event: response.output_text.delta\ndata: {json.dumps(ev1)}\n\n".encode(),
                            f"event: response.output_text.delta\ndata: {json.dumps(ev2)}\n\n".encode(),
                            f"event: response.completed\ndata: {json.dumps(ev3)}\n\n".encode(),
                            b"data: [DONE]\n\n",
                        ]
                    )
                    return

                self._send_json(
                    200,
                    {
                        "id": "resp-conformance-1",
                        "object": "response",
                        "status": "completed",
                        "model": model,
                        "output": [
                            {
                                "type": "message",
                                "role": "assistant",
                                "content": [{"type": "output_text", "text": f"resp-ok:{model}"}],
                            }
                        ],
                        "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
                    },
                )

        return _Handler


@contextlib.contextmanager
def _running_agent_uvicorn(
    *,
    pub_key: Any,
    llama_url: str,
    strata_url: str,
    mlx_url: str,
) -> Iterator[str]:
    """Start the real `backend.agent.main:app` on a loopback uvicorn port with Ed25519 auth."""
    old_pub = agent_mod.ROUTER_PUBLIC_KEY
    old_tok = agent_mod.AGENT_TOKEN
    old_nid = agent_mod.NODE_ID
    old_eng = agent_mod.ENGINE_URL
    old_str = agent_mod.STRATA_URL
    old_mlx = agent_mod.MLX_URL

    agent_mod.ROUTER_PUBLIC_KEY = pub_key
    agent_mod.AGENT_TOKEN = ""
    agent_mod.NODE_ID = NODE_ID
    agent_mod.ENGINE_URL = llama_url
    agent_mod.STRATA_URL = strata_url
    agent_mod.MLX_URL = mlx_url

    port = _free_port()
    config = uvicorn.Config(
        agent_mod.app,
        host="127.0.0.1",
        port=port,
        log_level="error",
        lifespan="off",
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, name="agent-conformance-uvicorn", daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{port}"

    deadline = time.monotonic() + 5.0
    ready = False
    while time.monotonic() < deadline:
        try:
            r = httpx.get(f"{url}/health", timeout=0.5)
            if r.status_code == 200:
                ready = True
                break
        except httpx.HTTPError:
            time.sleep(0.05)
    if not ready:
        server.should_exit = True
        thread.join(timeout=3.0)
        raise RuntimeError(f"Agent uvicorn failed to start on {url}")

    try:
        yield url
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
        agent_mod.ROUTER_PUBLIC_KEY = old_pub
        agent_mod.AGENT_TOKEN = old_tok
        agent_mod.NODE_ID = old_nid
        agent_mod.ENGINE_URL = old_eng
        agent_mod.STRATA_URL = old_str
        agent_mod.MLX_URL = old_mlx


@pytest.fixture(scope="module")
def conformance_stack() -> Iterator[dict[str, Any]]:
    """Module-scoped real agent uvicorn + 3 real loopback engine stubs + Ed25519 keypair."""
    llama_stub = _StubEngineServer(
        "llama-server",
        ["llama-main", "llama-fast", "llama-heavy", "llama-vision", "llama-embed"],
    )
    strata_stub = _StubEngineServer("strata", ["strata-m1"])
    mlx_stub = _StubEngineServer("mlx-lm", ["mlx-m1"])
    llama_stub.start()
    strata_stub.start()
    mlx_stub.start()

    priv = Ed25519PrivateKey.generate()
    pub = priv.public_key()

    try:
        with _running_agent_uvicorn(
            pub_key=pub,
            llama_url=llama_stub.url,
            strata_url=strata_stub.url,
            mlx_url=mlx_stub.url,
        ) as agent_url:
            yield {
                "agent_url": agent_url,
                "priv": priv,
                "pub": pub,
                "llama": llama_stub,
                "strata": strata_stub,
                "mlx": mlx_stub,
            }
    finally:
        llama_stub.stop()
        strata_stub.stop()
        mlx_stub.stop()


@contextlib.asynccontextmanager
async def _router_harness(stack: dict[str, Any]) -> AsyncIterator[httpx.AsyncClient]:
    """Configure real `router_mod.cluster` against the real Ed25519-authenticated agent."""
    stack["llama"].reset()
    stack["strata"].reset()
    stack["mlx"].reset()

    old_api_key = router_mod.API_KEY
    old_api_hash = router_mod.API_KEY_HASH
    router_mod.API_KEY = ""
    router_mod.API_KEY_HASH = ""

    cluster = router_mod.cluster
    old_nodes = dict(cluster.nodes)
    old_aliases = dict(cluster.aliases)
    old_control = cluster.control.model_copy(deep=True)
    old_guards = cluster.config.guards.model_copy(deep=True)
    old_client = cluster._proxy_client
    old_priv = cluster.router_private_key
    old_tok = cluster.agent_token
    old_slots = dict(cluster.active_model_slots)
    old_vram = dict(cluster.reserved_vram_mb)

    cluster.nodes.clear()
    cluster.aliases.clear()
    cluster.active_model_slots.clear()
    cluster.reserved_vram_mb.clear()
    cluster.control = ControlState()
    cluster.config.guards = GuardConfig(min_vram_free_mb=1024.0)
    cluster.router_private_key = stack["priv"]
    cluster.agent_token = ""

    agent_url = stack["agent_url"]
    cluster.nodes[NODE_ID] = NodeStatus(
        node_id=NODE_ID,
        display_name="Conformance Node",
        role="gpu",
        agent_url=agent_url,
        engine_url=stack["llama"].url,
        online=True,
        telemetry=NodeTelemetry(
            node_id=NODE_ID,
            role="gpu",
            platform="linux",
            timestamp=time.time(),
            vram_total_mb=24576.0,
            vram_free_mb=20480.0,
            storage_mounted=True,
            engine="llama-server",
            engine_healthy=True,
            models=[
                LoadedModel(id="llama-main", status="loaded"),
                LoadedModel(id="llama-fast", status="loaded"),
                LoadedModel(id="llama-heavy", status="loaded"),
                LoadedModel(
                    id="llama-vision",
                    status="loaded",
                    capabilities=["vision"],
                    verified_capabilities=["vision"],
                    capability_source="verified",
                ),
                LoadedModel(id="llama-embed", status="loaded"),
            ],
            strata_installed=True,
            strata_healthy=True,
            strata_models=[LoadedModel(id="strata-m1", status="loaded")],
            mlx_installed=True,
            mlx_healthy=True,
            mlx_models=[LoadedModel(id="mlx-m1", status="loaded")],
        ),
    )

    cluster.aliases.update(
        {
            "auto": AliasConfig(
                alias="auto",
                task_kind="chat",
                primary_node=NODE_ID,
                primary_model="llama-main",
            ),
            "llama-alias": AliasConfig(
                alias="llama-alias",
                task_kind="chat",
                primary_node=NODE_ID,
                primary_model="llama-main",
            ),
            "fast": AliasConfig(
                alias="fast",
                task_kind="chat",
                primary_node=NODE_ID,
                primary_model="llama-fast",
            ),
            "heavy": AliasConfig(
                alias="heavy",
                task_kind="chat",
                primary_node=NODE_ID,
                primary_model="llama-heavy",
            ),
            "vision": AliasConfig(
                alias="vision",
                task_kind="vision",
                primary_node=NODE_ID,
                primary_model="llama-vision",
            ),
            "embed": AliasConfig(
                alias="embed",
                task_kind="embed",
                primary_node=NODE_ID,
                primary_model="llama-embed",
            ),
            "strata-alias": AliasConfig(
                alias="strata-alias",
                task_kind="chat",
                primary_node=NODE_ID,
                primary_model="strata-m1",
            ),
            "mlx-alias": AliasConfig(
                alias="mlx-alias",
                task_kind="chat",
                primary_node=NODE_ID,
                primary_model="mlx-m1",
            ),
        }
    )

    cluster._proxy_client = httpx.AsyncClient(
        timeout=httpx.Timeout(connect=5.0, read=15.0, write=10.0, pool=10.0)
    )
    try:
        async with httpx.AsyncClient(
            transport=StreamingASGITransport(app=router_mod.app),
            base_url="http://127.0.0.1:8080",
            timeout=httpx.Timeout(connect=5.0, read=15.0, write=10.0, pool=10.0),
        ) as api_client:
            yield api_client
    finally:
        if cluster._proxy_client is not None:
            await cluster._proxy_client.aclose()
        cluster._proxy_client = old_client
        cluster.router_private_key = old_priv
        cluster.agent_token = old_tok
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
        router_mod.API_KEY = old_api_key
        router_mod.API_KEY_HASH = old_api_hash


def _assert_zero_leases() -> None:
    cluster = router_mod.cluster
    assert cluster.active_model_slots == {}, f"Leaked active_model_slots: {cluster.active_model_slots}"
    assert cluster.reserved_vram_mb == {}, f"Leaked reserved_vram_mb: {cluster.reserved_vram_mb}"
    node = cluster.nodes.get(NODE_ID)
    if node is not None:
        assert node.in_flight == 0, f"Leaked in_flight count: {node.in_flight}"


# =============================================================================
# 1. Cross-Engine Matrix (llama-server, strata, mlx-lm) + Ed25519 req3: auth
# =============================================================================


@pytest.mark.asyncio
async def test_agent_enforces_ed25519_auth_on_proxy_routes(conformance_stack: dict[str, Any]) -> None:
    """Unsigned direct requests to agent proxy endpoints must be rejected with 401."""
    agent_url = conformance_stack["agent_url"]
    async with httpx.AsyncClient(timeout=5.0) as raw_client:
        for path in ("/engine/proxy/v1/models", "/strata/proxy/v1/models", "/mlx/proxy/v1/models"):
            r = await raw_client.get(f"{agent_url}{path}")
            assert r.status_code == 401, f"Expected 401 for unsigned {path}, got {r.status_code}"


@pytest.mark.asyncio
async def test_llama_v1_models_lists_aliases_and_loaded_models(
    conformance_stack: dict[str, Any],
) -> None:
    async with _router_harness(conformance_stack) as client:
        resp = await client.get("/v1/models")
        assert resp.status_code == 200
        body = resp.json()
        assert body["object"] == "list"
        ids = {item["id"] for item in body["data"]}
        for expected in (
            "auto",
            "heavy",
            "fast",
            "vision",
            "embed",
            f"{NODE_ID}/llama-main",
            f"{NODE_ID}/strata-m1",
            f"{NODE_ID}/mlx-m1",
        ):
            assert expected in ids, f"Missing {expected} from /v1/models: {sorted(ids)}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("engine_key", "model_alias", "expected_model"),
    [
        ("llama", "llama-alias", "llama-main"),
        ("strata", "strata-alias", "strata-m1"),
        ("mlx", "mlx-alias", "mlx-m1"),
    ],
)
async def test_cross_engine_matrix_chat_and_anthropic(
    conformance_stack: dict[str, Any],
    engine_key: str,
    model_alias: str,
    expected_model: str,
) -> None:
    """Verify non-stream & streaming SSE for both /v1/chat/completions and /v1/messages across llama, strata, mlx."""
    stub: _StubEngineServer = conformance_stack[engine_key]
    async with _router_harness(conformance_stack) as client:
        # 1. OpenAI non-streaming
        r_ns = await client.post(
            "/v1/chat/completions",
            json={"model": model_alias, "messages": [{"role": "user", "content": "hi"}]},
        )
        assert r_ns.status_code == 200, r_ns.text
        assert r_ns.headers.get("x-splitch-node") == NODE_ID
        assert r_ns.headers.get("x-splitch-model") == expected_model
        data_ns = r_ns.json()
        assert expected_model in data_ns["choices"][0]["message"]["content"]
        assert data_ns["usage"]["prompt_tokens"] > 0
        assert data_ns["usage"]["completion_tokens"] > 0
        _assert_zero_leases()

        # 2. OpenAI streaming SSE
        async with client.stream(
            "POST",
            "/v1/chat/completions",
            json={
                "model": model_alias,
                "stream": True,
                "messages": [{"role": "user", "content": "stream hi"}],
            },
        ) as r_st:
            assert r_st.status_code == 200
            assert "text/event-stream" in (r_st.headers.get("content-type") or "")
            assert r_st.headers.get("x-splitch-node") == NODE_ID
            assert r_st.headers.get("x-splitch-model") == expected_model
            raw_sse = (await r_st.aread()).decode("utf-8")

        events = _parse_sse_events(raw_sse)
        assert any(d == "[DONE]" for _, d in events), f"Missing [DONE] in SSE: {raw_sse}"
        delta_chunks = [json.loads(d) for _, d in events if d != "[DONE]"]
        assembled = "".join(
            (c.get("choices", [{}])[0].get("delta", {}).get("content") or "")
            for c in delta_chunks
        )
        assert expected_model in assembled
        _assert_zero_leases()

        # 3. Anthropic non-streaming
        r_anth = await client.post(
            "/v1/messages",
            json={
                "model": model_alias,
                "max_tokens": 128,
                "messages": [{"role": "user", "content": "hello anthropic"}],
            },
        )
        assert r_anth.status_code == 200, r_anth.text
        assert r_anth.headers.get("x-splitch-node") == NODE_ID
        assert r_anth.headers.get("x-splitch-model") == expected_model
        anth_json = r_anth.json()
        assert anth_json["type"] == "message"
        assert anth_json["role"] == "assistant"
        assert expected_model in anth_json["content"][0]["text"]
        _assert_zero_leases()

        # 4. Anthropic streaming SSE
        async with client.stream(
            "POST",
            "/v1/messages",
            json={
                "model": model_alias,
                "max_tokens": 128,
                "stream": True,
                "messages": [{"role": "user", "content": "stream anthropic"}],
            },
        ) as r_anth_st:
            assert r_anth_st.status_code == 200
            assert "text/event-stream" in (r_anth_st.headers.get("content-type") or "")
            anth_sse = (await r_anth_st.aread()).decode("utf-8")

        anth_ev_names = [ev for ev, _ in _parse_sse_events(anth_sse)]
        assert "message_start" in anth_ev_names
        assert "message_stop" in anth_ev_names
        _assert_zero_leases()

        # Verify traffic actually hit the target engine's loopback stub via agent proxy
        post_paths = [req["path"] for req in stub.requests if req["method"] == "POST"]
        assert post_paths.count("/v1/chat/completions") == 4


@pytest.mark.asyncio
async def test_llama_responses_completions_infill_and_embeddings(
    conformance_stack: dict[str, Any],
) -> None:
    stub: _StubEngineServer = conformance_stack["llama"]
    async with _router_harness(conformance_stack) as client:
        # /v1/responses non-streaming
        r_resp = await client.post(
            "/v1/responses",
            json={"model": "llama-alias", "input": "say hi"},
        )
        assert r_resp.status_code == 200, r_resp.text
        assert r_resp.headers.get("x-splitch-node") == NODE_ID
        assert r_resp.headers.get("x-splitch-model") == "llama-main"
        assert r_resp.json()["object"] == "response"
        _assert_zero_leases()

        # /v1/responses streaming SSE
        async with client.stream(
            "POST",
            "/v1/responses",
            json={"model": "llama-alias", "input": "stream responses", "stream": True},
        ) as r_resp_st:
            assert r_resp_st.status_code == 200
            assert "text/event-stream" in (r_resp_st.headers.get("content-type") or "")
            assert r_resp_st.headers.get("x-splitch-node") == NODE_ID
            assert r_resp_st.headers.get("x-splitch-model") == "llama-main"
            resp_sse = (await r_resp_st.aread()).decode("utf-8")

        resp_events = _parse_sse_events(resp_sse)
        deltas = [
            json.loads(d)["delta"]
            for _, d in resp_events
            if d != "[DONE]" and json.loads(d).get("type") == "response.output_text.delta"
        ]
        assert "".join(deltas) == "hello responses"
        _assert_zero_leases()

        # /v1/completions
        r_cmpl = await client.post(
            "/v1/completions",
            json={"model": "auto", "prompt": "def add(a, b):"},
        )
        assert r_cmpl.status_code == 200, r_cmpl.text
        assert r_cmpl.headers.get("x-splitch-node") == NODE_ID
        assert "completed:def add(a, b):" in r_cmpl.json()["choices"][0]["text"]
        _assert_zero_leases()

        # /infill
        r_fim = await client.post(
            "/infill",
            json={"model": "auto", "input_prefix": "x = ", "input_suffix": " + 1"},
        )
        assert r_fim.status_code == 200, r_fim.text
        assert r_fim.headers.get("x-splitch-node") == NODE_ID
        assert r_fim.json()["content"] == "infill(x = | + 1)"
        _assert_zero_leases()

        # /v1/embeddings
        r_emb = await client.post(
            "/v1/embeddings",
            json={"model": "embed", "input": ["alpha", "beta"]},
        )
        assert r_emb.status_code == 200, r_emb.text
        assert r_emb.headers.get("x-splitch-node") == NODE_ID
        emb_data = r_emb.json()
        assert emb_data["object"] == "list"
        assert len(emb_data["data"]) == 2
        assert isinstance(emb_data["data"][0]["embedding"], list)
        assert emb_data["usage"]["prompt_tokens"] > 0
        _assert_zero_leases()

        recorded_paths = {req["path"] for req in stub.requests}
        assert {"/v1/responses", "/v1/completions", "/infill", "/v1/embeddings"}.issubset(
            recorded_paths
        )


# =============================================================================
# 2. Anthropic Messages API Conformance (/v1/messages & /v1/messages/count_tokens)
# =============================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("claude_model", "expected_target"),
    [
        ("claude-3-5-haiku", "llama-fast"),
        ("claude-sonnet-4", "llama-heavy"),
    ],
)
async def test_anthropic_claude_model_mapping(
    conformance_stack: dict[str, Any],
    claude_model: str,
    expected_target: str,
) -> None:
    async with _router_harness(conformance_stack) as client:
        resp = await client.post(
            "/v1/messages",
            json={
                "model": claude_model,
                "max_tokens": 64,
                "messages": [{"role": "user", "content": "ping"}],
            },
        )
        assert resp.status_code == 200, resp.text
        assert resp.headers.get("x-splitch-model") == expected_target
        _assert_zero_leases()


@pytest.mark.asyncio
async def test_anthropic_messages_non_streaming_and_streaming_conformance(
    conformance_stack: dict[str, Any],
) -> None:
    async with _router_harness(conformance_stack) as client:
        # Non-streaming JSON conformance
        resp = await client.post(
            "/v1/messages",
            json={
                "model": "claude-3-5-haiku",
                "max_tokens": 128,
                "system": "Be concise.",
                "messages": [{"role": "user", "content": "hello"}],
            },
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["type"] == "message"
        assert body["role"] == "assistant"
        assert isinstance(body["content"], list) and body["content"][0]["type"] == "text"
        assert body["usage"]["input_tokens"] > 0
        assert body["usage"]["output_tokens"] > 0
        assert body["stop_reason"] == "end_turn"
        _assert_zero_leases()

        # Streaming SSE conformance
        async with client.stream(
            "POST",
            "/v1/messages",
            json={
                "model": "claude-3-5-haiku",
                "max_tokens": 128,
                "stream": True,
                "messages": [{"role": "user", "content": "stream hello"}],
            },
        ) as st:
            assert st.status_code == 200
            assert "text/event-stream" in (st.headers.get("content-type") or "")
            raw_sse = (await st.aread()).decode("utf-8")

        parsed = _parse_sse_events(raw_sse)
        event_names = [ev for ev, _ in parsed]
        for required in (
            "message_start",
            "content_block_start",
            "content_block_delta",
            "content_block_stop",
            "message_delta",
            "message_stop",
        ):
            assert required in event_names, f"Missing {required} in {event_names}"

        text_deltas = [
            json.loads(d)["delta"]["text"]
            for ev, d in parsed
            if ev == "content_block_delta" and json.loads(d).get("delta", {}).get("type") == "text_delta"
        ]
        assert "llama-fast" in "".join(text_deltas)
        _assert_zero_leases()


@pytest.mark.asyncio
async def test_anthropic_multi_round_tool_calling(conformance_stack: dict[str, Any]) -> None:
    stub: _StubEngineServer = conformance_stack["llama"]
    weather_schema = {
        "type": "object",
        "properties": {"city": {"type": "string"}},
        "required": ["city"],
    }
    tools = [
        {
            "name": "get_weather",
            "description": "Get weather for a city",
            "input_schema": weather_schema,
        }
    ]
    async with _router_harness(conformance_stack) as client:
        # Turn 1: model requests tool_use
        r1 = await client.post(
            "/v1/messages",
            json={
                "model": "claude-sonnet-4",
                "max_tokens": 128,
                "tools": tools,
                "messages": [{"role": "user", "content": "Weather in Seattle?"}],
            },
        )
        assert r1.status_code == 200, r1.text
        b1 = r1.json()
        assert b1["stop_reason"] == "tool_use"
        tool_blocks = [blk for blk in b1["content"] if blk.get("type") == "tool_use"]
        assert len(tool_blocks) == 1
        tb = tool_blocks[0]
        assert tb["name"] == "get_weather"
        assert tb["input"] == {"city": "Seattle"}
        tool_use_id = tb["id"]

        # Verify Anthropic input_schema was translated to OpenAI function.parameters
        upstream_req1 = stub.requests[-1]["body"]
        assert upstream_req1["tools"][0]["function"]["name"] == "get_weather"
        assert upstream_req1["tools"][0]["function"]["parameters"] == weather_schema

        # Turn 2: supply tool_result -> final end_turn answer
        r2 = await client.post(
            "/v1/messages",
            json={
                "model": "claude-sonnet-4",
                "max_tokens": 128,
                "tools": tools,
                "messages": [
                    {"role": "user", "content": "Weather in Seattle?"},
                    {"role": "assistant", "content": [tb]},
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": tool_use_id,
                                "content": "58F rainy",
                            }
                        ],
                    },
                ],
            },
        )
        assert r2.status_code == 200, r2.text
        b2 = r2.json()
        assert b2["stop_reason"] == "end_turn"
        text_out = "".join(blk.get("text", "") for blk in b2["content"] if blk.get("type") == "text")
        assert "58F rainy" in text_out
        assert tool_use_id in text_out

        # Verify upstream received role=tool with matching tool_call_id
        upstream_req2 = stub.requests[-1]["body"]
        tool_msgs = [m for m in upstream_req2["messages"] if m.get("role") == "tool"]
        assert len(tool_msgs) == 1
        assert tool_msgs[0]["tool_call_id"] == tool_use_id
        assert tool_msgs[0]["content"] == "58F rainy"
        _assert_zero_leases()


@pytest.mark.asyncio
async def test_anthropic_count_tokens(conformance_stack: dict[str, Any]) -> None:
    async with _router_harness(conformance_stack) as client:
        resp = await client.post(
            "/v1/messages/count_tokens",
            json={
                "model": "claude-sonnet-4",
                "system": "You are a helpful assistant.",
                "messages": [{"role": "user", "content": "Count the tokens in this sentence."}],
            },
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert isinstance(body.get("input_tokens"), int)
        assert body["input_tokens"] > 0


# =============================================================================
# 3. OpenAI Multi-Round Tool Calling, Structured JSON & Multimodal
# =============================================================================


@pytest.mark.asyncio
async def test_openai_multi_round_tool_calling(conformance_stack: dict[str, Any]) -> None:
    stub: _StubEngineServer = conformance_stack["llama"]
    oai_tools = [
        {
            "type": "function",
            "function": {
                "name": "get_weather",
                "description": "Lookup weather",
                "parameters": {
                    "type": "object",
                    "properties": {"city": {"type": "string"}},
                    "required": ["city"],
                },
            },
        }
    ]
    async with _router_harness(conformance_stack) as client:
        r1 = await client.post(
            "/v1/chat/completions",
            json={
                "model": "auto",
                "tools": oai_tools,
                "messages": [{"role": "user", "content": "Weather in Seattle?"}],
            },
        )
        assert r1.status_code == 200, r1.text
        msg1 = r1.json()["choices"][0]["message"]
        assert len(msg1["tool_calls"]) == 1
        tc = msg1["tool_calls"][0]
        assert tc["function"]["name"] == "get_weather"
        assert json.loads(tc["function"]["arguments"]) == {"city": "Seattle"}
        call_id = tc["id"]

        r2 = await client.post(
            "/v1/chat/completions",
            json={
                "model": "auto",
                "tools": oai_tools,
                "messages": [
                    {"role": "user", "content": "Weather in Seattle?"},
                    msg1,
                    {"role": "tool", "tool_call_id": call_id, "content": "61F cloudy"},
                ],
            },
        )
        assert r2.status_code == 200, r2.text
        content2 = r2.json()["choices"][0]["message"]["content"]
        assert call_id in content2
        assert "61F cloudy" in content2

        upstream_msgs = stub.requests[-1]["body"]["messages"]
        tool_msg = next(m for m in upstream_msgs if m.get("role") == "tool")
        assert tool_msg["tool_call_id"] == call_id
        assert tool_msg["content"] == "61F cloudy"
        _assert_zero_leases()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response_format",
    [
        {"type": "json_object"},
        {
            "type": "json_schema",
            "json_schema": {
                "name": "status_report",
                "strict": True,
                "schema": {
                    "type": "object",
                    "properties": {"status": {"type": "string"}},
                    "required": ["status"],
                },
            },
        },
    ],
)
async def test_openai_structured_json_response_format(
    conformance_stack: dict[str, Any],
    response_format: dict[str, Any],
) -> None:
    stub: _StubEngineServer = conformance_stack["llama"]
    async with _router_harness(conformance_stack) as client:
        resp = await client.post(
            "/v1/chat/completions",
            json={
                "model": "auto",
                "response_format": response_format,
                "messages": [{"role": "user", "content": "Return JSON"}],
            },
        )
        assert resp.status_code == 200, resp.text
        assert stub.requests[-1]["body"]["response_format"] == response_format
        parsed = json.loads(resp.json()["choices"][0]["message"]["content"])
        assert parsed["status"] == "ok"
        assert parsed["format"] == response_format["type"]
        _assert_zero_leases()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "image_part",
    [
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="}},
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="}},
        {"type": "input_image", "image_url": "data:image/png;base64,iVBORw0KGgo="},
    ],
)
async def test_openai_multimodal_routes_to_vision_and_forwards_intact(
    conformance_stack: dict[str, Any],
    image_part: dict[str, Any],
) -> None:
    stub: _StubEngineServer = conformance_stack["llama"]
    parts = [{"type": "text", "text": "Describe this image"}, image_part]
    async with _router_harness(conformance_stack) as client:
        resp = await client.post(
            "/v1/chat/completions",
            json={
                "model": "auto",
                "messages": [{"role": "user", "content": parts}],
            },
        )
        assert resp.status_code == 200, resp.text
        assert resp.headers.get("x-splitch-model") == "llama-vision"
        upstream_content = stub.requests[-1]["body"]["messages"][0]["content"]
        assert upstream_content == parts
        _assert_zero_leases()


# =============================================================================
# 4. Streaming Cancellation & Upstream Error Propagation (Zero Leaked Leases)
# =============================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["/v1/chat/completions", "/v1/messages"])
async def test_mid_stream_cancellation_releases_gpu_lease(
    conformance_stack: dict[str, Any],
    endpoint: str,
) -> None:
    stub: _StubEngineServer = conformance_stack["llama"]
    payload: dict[str, Any] = {
        "model": "auto",
        "stream": True,
        "messages": [{"role": "user", "content": "disconnect me"}],
    }
    if endpoint == "/v1/messages":
        payload["max_tokens"] = 64

    async with _router_harness(conformance_stack) as client:
        gate = threading.Event()
        stub.slow_stream_gate = gate
        try:
            async with client.stream("POST", endpoint, json=payload) as resp:
                assert resp.status_code == 200
                async for chunk in resp.aiter_bytes():
                    if chunk:
                        # Disconnect immediately after receiving the first SSE chunk
                        break
        finally:
            gate.set()

        # Poll briefly for async generator cleanup to complete
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if (
                router_mod.cluster.active_model_slots == {}
                and router_mod.cluster.reserved_vram_mb == {}
                and router_mod.cluster.nodes[NODE_ID].in_flight == 0
            ):
                break
            await asyncio.sleep(0.02)

        _assert_zero_leases()


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [400, 429, 500])
@pytest.mark.parametrize("endpoint", ["/v1/chat/completions", "/v1/messages"])
@pytest.mark.parametrize("stream", [False, True])
async def test_upstream_error_propagation_and_lease_release(
    conformance_stack: dict[str, Any],
    status_code: int,
    endpoint: str,
    stream: bool,
) -> None:
    stub: _StubEngineServer = conformance_stack["llama"]
    payload: dict[str, Any] = {
        "model": "auto",
        "stream": stream,
        "messages": [{"role": "user", "content": "trigger error"}],
    }
    if endpoint == "/v1/messages":
        payload["max_tokens"] = 64

    async with _router_harness(conformance_stack) as client:
        stub.next_error_status = status_code
        resp = await client.post(endpoint, json=payload)
        assert resp.status_code == status_code, (
            f"Expected upstream {status_code} on {endpoint} (stream={stream}), "
            f"got {resp.status_code}: {resp.text}"
        )
        _assert_zero_leases()
