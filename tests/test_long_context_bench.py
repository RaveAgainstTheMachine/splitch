"""Spec-first independent acceptance tests for Splitch v0.92.0:
Long-Context (8k-1M), KV Compression, 4-Tier Overflow & Empirical Benchmark Suite.

Zero internal mocks (`AGENTS.md §4` & `scripts/preflight.sh` Stage 3).
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import re
import sys
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, get_args
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from backend.agent import engine_config_routes, kv_routes
from backend.agent import main as agent_main
from backend.router import app as router_mod
from backend.router import kv_api
from backend.router.config import GuardConfig, SplitchConfig
from backend.router.policy import estimate_node_model_vram_mb, resolve_route
from backend.router.proxy import forward_inference
from backend.router.telemetry import ClusterState
from backend.router.trace_store import TraceStore
from backend.shared import models as shared_models
from backend.shared.mlx_server import MlxModelManager
from backend.shared.models import (
    AliasConfig,
    ControlState,
    EngineRuntimeConfig,
    KvSlotActionResponse,
    KvSlotRestoreRequest,
    LoadedModel,
    NodeStatus,
    NodeTelemetry,
)
from backend.shared.models import telemetry as telemetry_models


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _make_node(
    node_id: str,
    *,
    engine_url: str = "http://127.0.0.1:8081",
    agent_url: str = "http://127.0.0.1:8082",
    context_length: int = 32768,
    vram_total_mb: float = 24576.0,
    vram_free_mb: float = 20000.0,
    models: list[LoadedModel] | None = None,
) -> NodeStatus:
    model_list = models if models is not None else [
        LoadedModel(id="Qwen3-8B", status="loaded", size_bytes=5 * 1024**3)
    ]
    return NodeStatus(
        node_id=node_id,
        display_name=node_id,
        role="gpu",
        agent_url=agent_url,
        engine_url=engine_url,
        online=True,
        telemetry=NodeTelemetry(
            node_id=node_id,
            role="gpu",
            platform="linux",
            timestamp=time.time(),
            online=True,
            gpu_name="Test GPU 24GB",
            vram_total_mb=vram_total_mb,
            vram_used_mb=max(0.0, vram_total_mb - vram_free_mb),
            vram_free_mb=vram_free_mb,
            engine="llama-server",
            engine_healthy=True,
            engine_url=engine_url,
            engine_build="b5100",
            context_length=context_length,
            storage_mounted=True,
            models=model_list,
        ),
    )


def _parse_sse_events(raw_text: str) -> list[tuple[str, dict[str, Any]]]:
    """Parse SSE `event:` / `data:` blocks into `(event_name, json_payload)` pairs."""
    events: list[tuple[str, dict[str, Any]]] = []
    cur_event = "message"
    cur_data: list[str] = []
    for line in raw_text.splitlines():
        if line.startswith("event:"):
            cur_event = line.split(":", 1)[1].strip()
        elif line.startswith("data:"):
            cur_data.append(line.split(":", 1)[1].strip())
        elif line == "":
            if cur_data:
                joined = "\n".join(cur_data)
                if joined != "[DONE]":
                    try:
                        payload = json.loads(joined)
                    except ValueError:
                        payload = {"raw": joined}
                    events.append((cur_event, payload))
            cur_event = "message"
            cur_data = []
    if cur_data:
        joined = "\n".join(cur_data)
        if joined != "[DONE]":
            try:
                payload = json.loads(joined)
            except ValueError:
                payload = {"raw": joined}
            events.append((cur_event, payload))
    return events


@contextmanager
def _agent_bridge_server(agent_client: TestClient):
    """Real loopback HTTP/1.1 bridge forwarding requests to the real agent ASGI app."""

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


# =============================================================================
# 1. Shared Models (telemetry.py & re-exports from backend.shared.models)
# =============================================================================


def test_shared_models_long_context_and_bench_schemas() -> None:
    expected_exports = (
        "LlamaKvCacheType",
        "KvRecipeSpec",
        "KvBenchRequest",
        "KvNeedleCheck",
        "KvVramSample",
        "KvBenchRungResult",
        "KvBenchProfileSummary",
        "KvBenchReport",
    )
    for name in expected_exports:
        assert hasattr(telemetry_models, name), f"Missing {name} in backend.shared.models.telemetry"
        assert hasattr(shared_models, name), f"Missing re-export {name} in backend.shared.models"
        assert getattr(shared_models, name) is getattr(telemetry_models, name)

    kv_types = set(get_args(shared_models.LlamaKvCacheType))
    assert kv_types == {
        "f16",
        "bf16",
        "f8_e4m3",
        "q8_0",
        "q5_0",
        "q5_1",
        "q4_0",
        "q4_1",
        "iq4_nl",
    }

    # EngineRuntimeConfig defaults & validation
    cfg = EngineRuntimeConfig()
    assert cfg.cache_type_k == "q8_0"
    assert cfg.cache_type_v == "q8_0"
    assert cfg.fit_mode is True
    assert cfg.kv_offload == "vram"
    assert cfg.mlx_kv_bits == 0
    assert cfg.mlx_quantized_kv_start == 512

    for kv_t in kv_types:
        c = EngineRuntimeConfig(
            cache_type_k=kv_t,
            cache_type_v=kv_t,
            fit_mode=False,
            kv_offload="ram",
            mlx_kv_bits=4,
            mlx_quantized_kv_start=0,
        )
        assert c.cache_type_k == kv_t
        assert c.kv_offload == "ram"

    with pytest.raises(ValidationError):
        EngineRuntimeConfig(cache_type_k="q2_0")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        EngineRuntimeConfig(mlx_kv_bits=2)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        EngineRuntimeConfig(mlx_quantized_kv_start=-1)
    with pytest.raises(ValidationError):
        EngineRuntimeConfig(mlx_quantized_kv_start=65537)

    # KvSlotRestoreRequest & KvSlotActionResponse additions
    req_default = KvSlotRestoreRequest(key="conv_1")
    assert req_default.cold_disk is False
    req_cold = KvSlotRestoreRequest(key="conv_1", cold_disk=True)
    assert req_cold.cold_disk is True

    act_default = KvSlotActionResponse(ok=True, action="restore")
    assert act_default.cold_disk_applied is False
    act_cold = KvSlotActionResponse(ok=True, action="restore", cold_disk_applied=True)
    assert act_cold.cold_disk_applied is True

    # Benchmark models
    recipe = shared_models.KvRecipeSpec(
        label="q4_0-ram",
        cache_type_k="q4_0",
        cache_type_v="iq4_nl",
        kv_offload="ram",
        mlx_kv_bits=8,
    )
    assert recipe.cache_type_v == "iq4_nl"

    bench_req = shared_models.KvBenchRequest(node_id="gpu-1")
    assert bench_req.preset == "ceiling"
    assert bench_req.contexts == [8192, 32768, 65536]
    assert bench_req.cold_disk is True
    assert bench_req.allow_engine_reconfigure is False
    assert bench_req.keep_snapshots is False
    assert bench_req.needles_per_rung == 3
    with pytest.raises(ValidationError):
        shared_models.KvBenchRequest(node_id="gpu-1", needles_per_rung=0)
    with pytest.raises(ValidationError):
        shared_models.KvBenchRequest(node_id="gpu-1", needles_per_rung=6)

    needle = shared_models.KvNeedleCheck(depth_pct=50, expected="CODE-42", matched=True)
    vram_sample = shared_models.KvVramSample(t_ms=120.5, vram_used_mb=8192.0, gpu_util_pct=92.0, phase="prefill")
    assert vram_sample.phase == "prefill"

    for status in (
        "ok",
        "oom",
        "spill",
        "truncated",
        "recall_collapse",
        "skipped_ctx_limit",
        "error",
    ):
        rung = shared_models.KvBenchRungResult(
            node_id="gpu-1",
            engine="llama-server",
            model="Qwen3-8B",
            recipe_label="q8_0/q8_0",
            target_ctx=8192,
            status=status,
            needles=[needle],
            needles_passed=1,
            needles_total=1,
            negative_ctrl_passed=True,
        )
        assert rung.status == status

    profile = shared_models.KvBenchProfileSummary(
        node_id="gpu-1",
        engine="llama-server",
        model="Qwen3-8B",
        recipe_label="q8_0/q8_0",
        max_fit_ctx=65536,
        kv_mb_per_1k_tokens=48.5,
        recall_pct=100.0,
    )
    report = shared_models.KvBenchReport(
        id="bench-1",
        timestamp=time.time(),
        node_id="gpu-1",
        preset="ceiling",
        run_nonce="nonce-xyz",
        rungs=[rung],
        profiles=[profile],
        recommended_recipe="q8_0/q8_0",
        timeline=[{"t_ms": 10.0, "vram_used_mb": 4096.0}],
    )
    roundtrip = shared_models.KvBenchReport.model_validate_json(report.model_dump_json())
    assert roundtrip.id == "bench-1"
    assert roundtrip.run_nonce == "nonce-xyz"
    assert roundtrip.profiles[0].kv_mb_per_1k_tokens == 48.5


# =============================================================================
# 2. Engine Runtime Config & MLX
# =============================================================================


def test_strip_llama_managed_flags_strips_fit_and_kv_offload() -> None:
    raw = [
        "/usr/bin/llama-server",
        "--host",
        "127.0.0.1",
        "--port",
        "8081",
        "--fit",
        "on",
        "--fit=off",
        "-fit",
        "off",
        "--kv-offload",
        "-kvo",
        "--no-kv-offload",
        "-nkvo",
        "--cache-type-k",
        "q8_0",
        "--models-dir",
        "/models",
    ]
    cleaned = engine_config_routes.strip_llama_managed_flags(raw)
    assert cleaned == [
        "/usr/bin/llama-server",
        "--host",
        "127.0.0.1",
        "--port",
        "8081",
        "--models-dir",
        "/models",
    ]


def test_apply_engine_runtime_config_emits_kv_flags_and_enforces_flash_attn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "home"
    systemd_dir = fake_home / ".config" / "systemd" / "user"
    systemd_dir.mkdir(parents=True, exist_ok=True)
    unit_file = systemd_dir / "splitch-llama.service"
    unit_file.write_text(
        "[Service]\nExecStart=/usr/bin/llama-server --host 127.0.0.1 --port 8081 --fit on -nkvo\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    monkeypatch.setenv("SPLITCH_DATA_DIR", str(tmp_path / "splitch_data"))

    # Case A: quantized V cache (q4_0) with flash_attn=False must auto-enforce --flash-attn on
    cfg_quant = EngineRuntimeConfig(
        ctx_size=65536,
        cache_type_k="q8_0",
        cache_type_v="q4_0",
        flash_attn=False,
        fit_mode=False,
        kv_offload="ram",
        kv_paging_enabled=False,
        apply_restart=False,
    )
    engine_config_routes.apply_engine_runtime_config(cfg_quant, storage_path=str(tmp_path / "models"))
    override = systemd_dir / "splitch-llama.service.d" / "99-splitch-runtime.conf"
    assert override.is_file()
    content_a = override.read_text(encoding="utf-8")
    assert "--cache-type-k q8_0" in content_a
    assert "--cache-type-v q4_0" in content_a
    assert "--fit off" in content_a
    assert "--no-kv-offload" in content_a
    assert "--flash-attn on" in content_a

    # Case B: f16 V cache with flash_attn=False, fit_mode=True, kv_offload="vram"
    cfg_f16 = EngineRuntimeConfig(
        ctx_size=32768,
        cache_type_k="f16",
        cache_type_v="f16",
        flash_attn=False,
        fit_mode=True,
        kv_offload="vram",
        kv_paging_enabled=False,
        apply_restart=False,
    )
    engine_config_routes.apply_engine_runtime_config(cfg_f16, storage_path=str(tmp_path / "models"))
    content_b = override.read_text(encoding="utf-8")
    assert "--cache-type-k f16" in content_b
    assert "--cache-type-v f16" in content_b
    assert "--fit on" in content_b
    assert "--kv-offload" in content_b
    assert "--no-kv-offload" not in content_b
    assert "--flash-attn off" in content_b


def test_mlx_model_manager_accepts_quantized_kv_start(tmp_path: Path) -> None:
    mgr_default = MlxModelManager(tmp_path)
    assert mgr_default.quantized_kv_start == 512

    mgr_custom = MlxModelManager(tmp_path, kv_bits=4, quantized_kv_start=2048)
    assert mgr_custom.kv_bits == 4
    assert mgr_custom.quantized_kv_start == 2048


# =============================================================================
# 3. KV Routes & Router KV API
# =============================================================================


def test_kv_slot_io_timeout_scales_and_caps() -> None:
    t_zero = kv_routes._kv_slot_io_timeout_s(0)
    t_mid = kv_routes._kv_slot_io_timeout_s(4 * 1024**3)
    t_huge = kv_routes._kv_slot_io_timeout_s(100 * 1024**3)

    assert t_zero >= 60.0
    assert t_mid >= t_zero
    assert t_huge <= 300.0
    assert t_huge == pytest.approx(300.0, abs=1.0)


def test_advise_cold_disk_sync_behavior(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    kv_file = tmp_path / "sample.kv"
    kv_file.write_bytes(b"KVDATA" * 1024)
    missing = tmp_path / "does_not_exist.kv"

    assert kv_routes._advise_cold_disk_sync(missing) is False
    if hasattr(os, "posix_fadvise") and hasattr(os, "POSIX_FADV_DONTNEED"):
        assert kv_routes._advise_cold_disk_sync(kv_file) is True

    monkeypatch.delattr(os, "posix_fadvise", raising=False)
    assert kv_routes._advise_cold_disk_sync(kv_file) is False


def test_restore_slot_kv_applies_cold_disk_on_linux(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "models"
    cache_dir = storage / ".splitch_kv_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    kv_file = cache_dir / "cold_test.kv"
    kv_file.write_bytes(b"KVBLOB" * 2048)

    class _MinimalLlamaHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            _ = self.rfile.read(length) if length > 0 else b""
            body = json.dumps(
                {"id_slot": 0, "filename": "cold_test.kv", "n_restored": 4096, "timings": {"restore_ms": 15.0}}
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _MinimalLlamaHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    host, port = srv.server_address
    llama_url = f"http://{host}:{port}"

    monkeypatch.setattr(agent_main, "STORAGE_PATH", str(storage))
    monkeypatch.setattr(agent_main, "ENGINE_URL", llama_url)
    monkeypatch.setenv("SPLITCH_KV_CACHE_DIR", str(cache_dir))

    async def _run() -> tuple[KvSlotActionResponse, KvSlotActionResponse]:
        async with httpx.AsyncClient() as client:
            prev_client = agent_main.state.client
            prev_snap = agent_main.state.snapshot
            agent_main.state.client = client
            agent_main.state.snapshot = NodeTelemetry(
                node_id="gpu-1",
                role="gpu",
                platform="linux",
                timestamp=time.time(),
                engine="llama-server",
                engine_healthy=True,
                engine_url=llama_url,
            )
            try:
                res_warm = await kv_routes.restore_slot_kv(
                    agent_main, key="cold_test", model="Qwen3-8B", slot_id=0, cold_disk=False
                )
                res_cold = await kv_routes.restore_slot_kv(
                    agent_main, key="cold_test", model="Qwen3-8B", slot_id=0, cold_disk=True
                )
                return res_warm, res_cold
            finally:
                agent_main.state.client = prev_client
                agent_main.state.snapshot = prev_snap

    try:
        res_warm, res_cold = asyncio.run(_run())
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)

    assert res_warm.ok is True
    assert res_warm.cold_disk_applied is False
    assert res_cold.ok is True
    if hasattr(os, "posix_fadvise") and hasattr(os, "POSIX_FADV_DONTNEED"):
        assert res_cold.cold_disk_applied is True


def test_router_kv_api_default_budget_is_16gib() -> None:
    assert kv_api._DEFAULT_KV_BUDGET_BYTES == 16 * 1024 * 1024 * 1024


# =============================================================================
# 4. Context-Aware Routing & Overflow Failover
# =============================================================================


def test_estimate_node_model_vram_mb_accounts_for_prompt_tokens_and_profiles() -> None:
    node = _make_node("gpu-1", context_length=131072)
    base = estimate_node_model_vram_mb(node, "Qwen3-8B")
    with_ctx = estimate_node_model_vram_mb(node, "Qwen3-8B", est_prompt_tokens=65536)
    assert with_ctx > base

    profile_heavy = shared_models.KvBenchProfileSummary(
        node_id="gpu-1",
        engine="llama-server",
        model="Qwen3-8B",
        recipe_label="f16/f16",
        kv_mb_per_1k_tokens=100.0,
    )
    profile_light = shared_models.KvBenchProfileSummary(
        node_id="gpu-1",
        engine="llama-server",
        model="Qwen3-8B",
        recipe_label="q4_0/q4_0",
        kv_mb_per_1k_tokens=12.0,
    )
    est_heavy = estimate_node_model_vram_mb(
        node, "Qwen3-8B", est_prompt_tokens=10_000, bench_profiles=[profile_heavy]
    )
    est_light = estimate_node_model_vram_mb(
        node, "Qwen3-8B", est_prompt_tokens=10_000, bench_profiles=[profile_light]
    )
    assert est_heavy > est_light
    assert (est_heavy - base) == pytest.approx(1000.0, rel=0.15)


def test_resolve_route_skips_node_with_too_small_context_length() -> None:
    small_node = _make_node("small-ctx", context_length=8192)
    big_node = _make_node("big-ctx", context_length=131072)
    nodes = {"small-ctx": small_node, "big-ctx": big_node}
    aliases = {
        "chat": AliasConfig(
            alias="chat",
            primary_node="small-ctx",
            primary_model="Qwen3-8B",
            fallback_node="big-ctx",
            fallback_model="Qwen3-8B",
        )
    }
    # ~20k tokens (~80k chars) exceeds small-ctx (8192) but fits big-ctx (131072)
    long_prompt = "context_token " * 7000
    decision, reasons = resolve_route(
        endpoint="/v1/chat/completions",
        requested_model="chat",
        body={"messages": [{"role": "user", "content": long_prompt}]},
        nodes=nodes,
        aliases=aliases,
        control=ControlState(),
        guards=GuardConfig(),
    )
    assert decision is not None
    assert decision.node.node_id == "big-ctx"
    assert any("small-ctx_ctx_exceeds_limit" in r for r in reasons), f"Expected ctx limit skip reason, got: {reasons}"


class _OverflowUpstreamServer:
    """Real loopback HTTP server that either returns HTTP 400 context overflow or 200 OK."""

    def __init__(self, *, overflow_400: bool) -> None:
        self.overflow_400 = overflow_400
        self.calls: list[dict[str, Any]] = []
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length > 0 else b"{}"
                body = json.loads(raw.decode("utf-8"))
                parent.calls.append({"path": self.path, "stream": bool(body.get("stream"))})
                if parent.overflow_400:
                    err = json.dumps(
                        {
                            "error": {
                                "code": 400,
                                "type": "exceed_context_size_error",
                                "message": "request (12000 tokens) exceeds the available context size (8192 tokens): exceed_context_size",
                            }
                        }
                    ).encode("utf-8")
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err)))
                    self.end_headers()
                    self.wfile.write(err)
                    return

                if body.get("stream"):
                    chunks = [
                        {
                            "id": "chatcmpl-overflow-ok",
                            "object": "chat.completion.chunk",
                            "choices": [{"index": 0, "delta": {"content": "Recovered on big-ctx"}, "finish_reason": None}],
                        },
                        {
                            "id": "chatcmpl-overflow-ok",
                            "object": "chat.completion.chunk",
                            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                            "usage": {"prompt_tokens": 120, "completion_tokens": 4, "total_tokens": 124},
                        },
                    ]
                    payload = ("".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n").encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                else:
                    payload = json.dumps(
                        {
                            "id": "chatcmpl-overflow-ok",
                            "object": "chat.completion",
                            "choices": [{"index": 0, "message": {"role": "assistant", "content": "Recovered on big-ctx"}, "finish_reason": "stop"}],
                            "usage": {"prompt_tokens": 120, "completion_tokens": 4, "total_tokens": 124},
                        }
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)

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


@pytest.mark.parametrize("stream", [False, True])
def test_proxy_http_400_context_overflow_failover_preserves_circuit_breaker(stream: bool) -> None:
    small_srv = _OverflowUpstreamServer(overflow_400=True)
    big_srv = _OverflowUpstreamServer(overflow_400=False)

    async def _run() -> tuple[int, dict[str, str], str, int, float]:
        cfg = SplitchConfig()
        state = ClusterState(cfg)
        small_node = _make_node("small-node", engine_url=small_srv.url, agent_url="", context_length=8192)
        big_node = _make_node("big-node", engine_url=big_srv.url, agent_url="", context_length=131072)
        state.nodes = {"small-node": small_node, "big-node": big_node}
        state.aliases = {
            "chat": AliasConfig(
                alias="chat",
                primary_node="small-node",
                primary_model="Qwen3-8B",
                fallback_node="big-node",
                fallback_model="Qwen3-8B",
            )
        }
        state._proxy_client = httpx.AsyncClient(timeout=10.0)
        try:
            raw_body = json.dumps(
                {
                    "model": "chat",
                    "stream": stream,
                    "messages": [
                        {
                            "role": "user",
                            "content": "Short prompt that triggers server-side 400 ctx overflow",
                        }
                    ],
                }
            ).encode("utf-8")
            scope = {
                "type": "http",
                "method": "POST",
                "path": "/v1/chat/completions",
                "headers": [(b"content-type", b"application/json")],
                "query_string": b"",
            }
            sent = False

            async def _receive() -> dict[str, Any]:
                nonlocal sent
                if not sent:
                    sent = True
                    return {"type": "http.request", "body": raw_body, "more_body": False}
                return {"type": "http.request", "body": b"", "more_body": False}

            from starlette.requests import Request

            req = Request(scope, receive=_receive)
            resp = await forward_inference(req, state, "/v1/chat/completions")
            if hasattr(resp, "body_iterator"):
                chunks: list[bytes] = []
                async for ch in resp.body_iterator:
                    chunks.append(ch if isinstance(ch, bytes) else ch.encode("utf-8"))
                text = b"".join(chunks).decode("utf-8", errors="replace")
            else:
                text = resp.body.decode("utf-8", errors="replace")
            headers = {k.lower(): v for k, v in resp.headers.items()}
            return (
                resp.status_code,
                headers,
                text,
                small_node.consecutive_failures,
                small_node.circuit_open_until,
            )
        finally:
            from backend.shared.tasks import default_supervisor

            await default_supervisor.shutdown()
            await state.proxy_client.aclose()

    try:
        status, headers, text, small_failures, small_circuit = asyncio.run(_run())
    finally:
        small_srv.close()
        big_srv.close()

    assert status == 200
    assert headers.get("x-splitch-node") == "big-node"
    assert headers.get("x-splitch-fallback"), f"Expected X-Splitch-Fallback header, got: {headers}"
    assert "Recovered on big-ctx" in text
    assert small_failures == 0, "Context overflow 400 must NOT increment first node failure count"
    assert small_circuit == 0.0, "Context overflow 400 must NOT trip first node circuit breaker"


# =============================================================================
# 5. Benchmark Engine, Store & API
# =============================================================================


def test_build_niah_haystack_non_repeating_nonce_and_three_depths() -> None:
    from backend.shared.bench_kv import build_niah_haystack

    result = build_niah_haystack(target_tokens=4096, run_nonce="NONCE-998877", seed=12345, needles_per_rung=3)
    assert isinstance(result, tuple) and len(result) >= 2
    haystack_text, needles = result[0], result[1]
    assert isinstance(haystack_text, str)
    assert haystack_text.lstrip().startswith("NONCE-998877") or "NONCE-998877" in haystack_text[:256]

    # Non-repeating lines
    lines = [ln.strip() for ln in haystack_text.splitlines() if ln.strip()]
    assert len(lines) >= 20
    assert len(set(lines)) / len(lines) >= 0.90

    # 3 distinct needles at ~10%, ~50%, ~90% depths
    assert len(needles) == 3
    extracted: list[tuple[int, str]] = []
    for item in needles:
        if isinstance(item, dict):
            depth = int(item.get("depth_pct", item.get("depth", 0)))
            code = str(item.get("expected") or item.get("code") or item.get("value") or "")
        elif isinstance(item, tuple):
            depth, code = int(item[0]), str(item[1])
        else:
            depth = int(getattr(item, "depth_pct", getattr(item, "depth", 0)))
            code = str(getattr(item, "expected", getattr(item, "code", "")))
        assert code, f"Needle missing expected code: {item!r}"
        extracted.append((depth, code))

    codes = [c for _, c in extracted]
    assert len(set(codes)) == 3, "Needle codes must be distinct"
    depths = [d for d, _ in extracted]
    assert depths[0] == pytest.approx(10, abs=10)
    assert depths[1] == pytest.approx(50, abs=10)
    assert depths[2] == pytest.approx(90, abs=10)

    total_len = max(1, len(haystack_text))
    for expected_depth, code in extracted:
        pos = haystack_text.find(code)
        assert pos != -1, f"Needle code {code!r} not found in haystack"
        actual_pct = (pos / total_len) * 100.0
        assert actual_pct == pytest.approx(expected_depth, abs=18.0)


def test_trace_store_kv_bench_runs_and_profiles_persistence(tmp_path: Path) -> None:
    store = TraceStore(tmp_path / "traces.db")

    report = shared_models.KvBenchReport(
        id="kvbench-run-1",
        timestamp=time.time(),
        node_id="gpu-1",
        preset="ceiling",
        run_nonce="nonce-persist-1",
        splitch_version="0.92.0",
        engine_build="b5100",
        gpu_name="RTX 5090",
        rungs=[
            shared_models.KvBenchRungResult(
                node_id="gpu-1",
                engine="llama-server",
                model="Qwen3-8B",
                recipe_label="q8_0/q8_0",
                target_ctx=8192,
                exact_prompt_tokens=8100,
                status="ok",
                cold_ttft_ms=500.0,
                kv_restore_ms=40.0,
                warm_ttft_ms=10.0,
                total_resume_ms=50.0,
                speedup_x=10.0,
                needles_passed=3,
                needles_total=3,
                negative_ctrl_passed=True,
            )
        ],
        profiles=[],
        recommended_recipe="q8_0/q8_0",
    )
    prof_v1 = shared_models.KvBenchProfileSummary(
        node_id="gpu-1",
        engine="llama-server",
        model="Qwen3-8B",
        recipe_label="q8_0/q8_0",
        max_fit_ctx=32768,
        kv_mb_per_1k_tokens=45.0,
        recall_pct=100.0,
        updated_at=time.time() - 10.0,
    )
    prof_v2 = shared_models.KvBenchProfileSummary(
        node_id="gpu-1",
        engine="llama-server",
        model="Qwen3-8B",
        recipe_label="q8_0/q8_0",
        max_fit_ctx=65536,
        kv_mb_per_1k_tokens=42.5,
        recall_pct=100.0,
        updated_at=time.time(),
    )

    async def _run() -> tuple[list[Any], list[Any]]:
        await _maybe_await(store.save_kv_bench_run(report))
        await _maybe_await(store.upsert_bench_profile(prof_v1))
        await _maybe_await(store.upsert_bench_profile(prof_v2))
        runs = await _maybe_await(store.list_kv_bench_runs())
        profiles = await _maybe_await(store.list_bench_profiles())
        return runs, profiles

    runs, profiles = asyncio.run(_run())
    assert len(runs) == 1
    r0 = runs[0]
    r0_id = r0.id if hasattr(r0, "id") else r0["id"]
    assert r0_id == "kvbench-run-1"

    # Upsert must update existing (node_id, engine, model, recipe_label) without duplicating
    assert len(profiles) == 1
    p0 = profiles[0]
    p0_max_ctx = p0.max_fit_ctx if hasattr(p0, "max_fit_ctx") else p0["max_fit_ctx"]
    assert p0_max_ctx == 65536


def test_bench_kv_api_auth_csrf_unknown_node_and_cancel(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(router_mod, "API_KEY", "bench-secret-key")
    monkeypatch.setattr(router_mod, "API_KEY_HASH", "")
    auth_headers = {"Authorization": "Bearer bench-secret-key"}

    with TestClient(router_mod.app, base_url="http://127.0.0.1:8080") as client:
        # Unauthenticated rejected
        r_unauth = client.post("/api/bench/kv/stream", json={"node_id": "gpu-1"})
        assert r_unauth.status_code == 401

        # Cross-origin CSRF rejected on browser/cookie-auth (non-Bearer) mutation
        login_r = client.post("/api/auth/login", json={"api_key": "bench-secret-key"})
        assert login_r.status_code == 200
        r_csrf = client.post(
            "/api/bench/kv/stream",
            json={"node_id": "gpu-1"},
            headers={"Origin": "https://evil.example"},
        )
        assert r_csrf.status_code == 403
        client.cookies.clear()

        # Unknown node_id -> 404
        r_404 = client.post(
            "/api/bench/kv/stream",
            json={"node_id": "nonexistent-node-xyz"},
            headers=auth_headers,
        )
        assert r_404.status_code == 404

        # History & profiles return 200 lists
        r_hist = client.get("/api/bench/kv/history", headers=auth_headers)
        assert r_hist.status_code == 200
        assert isinstance(r_hist.json(), list)

        r_prof = client.get("/api/bench/kv/profiles", headers=auth_headers)
        assert r_prof.status_code == 200
        assert isinstance(r_prof.json(), list)

        # Cancel nonexistent run returns ok=False cleanly
        r_cancel = client.post("/api/bench/kv/cancel/does-not-exist", headers=auth_headers)
        assert r_cancel.status_code == 200
        assert r_cancel.json().get("ok") is False


class _BenchLlamaServer:
    """Real loopback external llama-server stub for end-to-end KV benchmark tests."""

    def __init__(
        self,
        cache_dir: Path,
        *,
        on_vram_change: Any = None,
        truncate_prompt_tokens: int | None = None,
        oom_min_chars: int | None = None,
    ) -> None:
        self.cache_dir = cache_dir
        self.on_vram_change = on_vram_change
        self.truncate_prompt_tokens = truncate_prompt_tokens
        self.oom_min_chars = oom_min_chars
        self.calls: list[dict[str, Any]] = []
        self.cold_prompts: list[str] = []
        self._last_haystack_lines: list[str] = []
        self._last_needle_lines: list[str] = []
        self.loaded_models = ["Qwen3-8B"]

        parent = self

        def _extract_needle_lines(text: str) -> list[str]:
            lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            parent._last_haystack_lines = lines
            needle_re = re.compile(
                r"(?:needle|passkey|secret|canary|marker|code|fact|token|key)\b|(?:\b[A-Z]{2,}-[A-Z0-9]{3,}\b)",
                re.IGNORECASE,
            )
            found = [ln for ln in lines if needle_re.search(ln)]
            return found

        def _answer_recall(messages: list[dict[str, Any]]) -> str:
            full_text = "\n".join(str(m.get("content") or "") for m in messages)
            if len(full_text) > 1500:
                extracted = _extract_needle_lines(full_text)
                if extracted:
                    parent._last_needle_lines = extracted

            last_q = str(messages[-1].get("content") or "") if messages else ""
            low_q = last_q.lower()

            # Detect negative control queries: look for quoted/identifier tokens in the question
            # that do NOT appear anywhere in the stored haystack.
            haystack_blob = "\n".join(parent._last_haystack_lines)
            ident_candidates = re.findall(r"\b[A-Z][A-Z0-9_-]{3,}\b", last_q)
            non_generic = [
                tok
                for tok in ident_candidates
                if tok not in {"NEEDLE", "CODE", "PASSKEY", "SECRET", "JSON", "NONE", "NULL", "NOT_FOUND", "UNKNOWN"}
            ]
            if non_generic and haystack_blob and all(tok not in haystack_blob for tok in non_generic):
                return "NOT_FOUND"
            if (
                any(phrase in low_q for phrase in ("not present", "absent", "nonexistent", "negative control", "fabricat"))
                and not parent._last_needle_lines
            ):
                return "NOT_FOUND"

            # Depth-targeted recall
            depth_match = re.search(r"\b(10|50|90)\s*%", last_q)
            if depth_match and parent._last_needle_lines:
                d_str = depth_match.group(1)
                for ln in parent._last_needle_lines:
                    if f"{d_str}%" in ln or f"depth {d_str}" in ln.lower():
                        return ln

            # Specific identifier match
            for tok in non_generic:
                for ln in parent._last_needle_lines:
                    if tok in ln:
                        return ln

            # General recall: return all needle lines
            if parent._last_needle_lines:
                return "\n".join(parent._last_needle_lines)
            return "OK"

        class _Handler(BaseHTTPRequestHandler):
            def _read_json(self) -> dict[str, Any]:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length > 0 else b""
                return json.loads(raw.decode("utf-8")) if raw else {}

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
                        {"data": [{"id": m, "status": {"value": "loaded"}} for m in parent.loaded_models]},
                    )
                    return
                self._send_json(404, {"detail": "not found"})

            def do_POST(self) -> None:
                parsed = urlparse(self.path)
                qs = parse_qs(parsed.query)
                body = self._read_json()

                if parsed.path == "/tokenize":
                    content = str(body.get("content") or "")
                    n_toks = max(1, len(content) // 4)
                    self._send_json(200, {"tokens": list(range(n_toks))})
                    return

                if parsed.path == "/models/unload":
                    parent.calls.append({"endpoint": "/models/unload", "body": body})
                    if parent.on_vram_change:
                        parent.on_vram_change(512.0)
                    self._send_json(200, {"success": True})
                    return

                if parsed.path.startswith("/slots/"):
                    slot_id = int(parsed.path.rsplit("/", 1)[-1])
                    action = (qs.get("action") or [""])[0]
                    filename = str(body.get("filename") or "")
                    parent.calls.append(
                        {"endpoint": parsed.path, "action": action, "slot_id": slot_id, "filename": filename}
                    )
                    if action == "save":
                        parent.cache_dir.mkdir(parents=True, exist_ok=True)
                        (parent.cache_dir / filename).write_bytes(b"KVSTATE-" * 4096)
                        self._send_json(
                            200,
                            {"id_slot": slot_id, "filename": filename, "n_saved": 2048, "timings": {"save_ms": 25.0}},
                        )
                        return
                    if action == "restore":
                        if not (parent.cache_dir / filename).is_file():
                            self._send_json(404, {"error": "missing kv file"})
                            return
                        if parent.on_vram_change:
                            parent.on_vram_change(8192.0)
                        self._send_json(
                            200,
                            {"id_slot": slot_id, "filename": filename, "n_restored": 2048, "timings": {"restore_ms": 18.0}},
                        )
                        return
                    self._send_json(400, {"error": "unknown action"})
                    return

                if parsed.path == "/v1/chat/completions":
                    messages = body.get("messages") or []
                    prompt_text = "\n".join(str(m.get("content") or "") for m in messages)
                    parent.calls.append({"endpoint": "/v1/chat/completions", "chars": len(prompt_text)})
                    if len(prompt_text) > 1500:
                        parent.cold_prompts.append(prompt_text)
                    if parent.on_vram_change:
                        parent.on_vram_change(9216.0)

                    if parent.oom_min_chars is not None and len(prompt_text) >= parent.oom_min_chars:
                        self._send_json(500, {"error": {"message": "CUDA out of memory (OOM) allocating KV cache"}})
                        return

                    reply = _answer_recall(messages)
                    est_prompt_tokens = (
                        parent.truncate_prompt_tokens
                        if parent.truncate_prompt_tokens is not None
                        else max(16, len(prompt_text) // 4)
                    )
                    # Add tiny deterministic delay on cold prefill so cold_ttft_ms > warm_ttft_ms
                    if len(prompt_text) > 1500 and not any(c.get("action") == "restore" for c in parent.calls):
                        time.sleep(0.06)

                    if body.get("stream"):
                        chunks = [
                            {
                                "id": "chatcmpl-bench",
                                "object": "chat.completion.chunk",
                                "choices": [{"index": 0, "delta": {"content": reply}, "finish_reason": None}],
                            },
                            {
                                "id": "chatcmpl-bench",
                                "object": "chat.completion.chunk",
                                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                                "usage": {
                                    "prompt_tokens": est_prompt_tokens,
                                    "completion_tokens": 12,
                                    "total_tokens": est_prompt_tokens + 12,
                                },
                                "timings": {
                                    "prompt_n": est_prompt_tokens,
                                    "prompt_ms": 120.0,
                                    "prompt_per_second": round(est_prompt_tokens / 0.12, 1),
                                    "predicted_n": 12,
                                    "predicted_ms": 100.0,
                                    "predicted_per_second": 120.0,
                                },
                            },
                        ]
                        raw = ("".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n").encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream")
                        self.send_header("Content-Length", str(len(raw)))
                        self.end_headers()
                        self.wfile.write(raw)
                    else:
                        self._send_json(
                            200,
                            {
                                "id": "chatcmpl-bench",
                                "object": "chat.completion",
                                "choices": [{"index": 0, "message": {"role": "assistant", "content": reply}, "finish_reason": "stop"}],
                                "usage": {
                                    "prompt_tokens": est_prompt_tokens,
                                    "completion_tokens": 12,
                                    "total_tokens": est_prompt_tokens + 12,
                                },
                                "timings": {
                                    "prompt_n": est_prompt_tokens,
                                    "prompt_ms": 120.0,
                                    "prompt_per_second": round(est_prompt_tokens / 0.12, 1),
                                    "predicted_n": 12,
                                    "predicted_ms": 100.0,
                                    "predicted_per_second": 120.0,
                                },
                            },
                        )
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
def _wired_bench_cluster(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    truncate_prompt_tokens: int | None = None,
    oom_min_chars: int | None = None,
    context_length: int = 65536,
):
    storage = tmp_path / "models"
    cache_dir = storage / ".splitch_kv_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)

    def _update_vram(vram_used_mb: float) -> None:
        snap = agent_main.state.snapshot
        snap.vram_used_mb = vram_used_mb
        snap.vram_free_mb = max(0.0, snap.vram_total_mb - vram_used_mb)

    llama = _BenchLlamaServer(
        cache_dir,
        on_vram_change=_update_vram,
        truncate_prompt_tokens=truncate_prompt_tokens,
        oom_min_chars=oom_min_chars,
    )

    monkeypatch.setattr(agent_main, "STORAGE_PATH", str(storage))
    monkeypatch.setattr(agent_main, "ENGINE_URL", llama.url)
    monkeypatch.setattr(agent_main, "AGENT_TOKEN", "")
    monkeypatch.setenv("SPLITCH_KV_CACHE_DIR", str(cache_dir))
    monkeypatch.setattr(router_mod, "API_KEY", "")
    monkeypatch.setattr(router_mod, "API_KEY_HASH", "")

    with (
        TestClient(router_mod.app, base_url="http://127.0.0.1:8080") as router_client,
        TestClient(agent_main.app) as agent_client,
    ):
            agent_main.state.snapshot = NodeTelemetry(
                node_id="bench-gpu",
                role="gpu",
                platform="linux",
                timestamp=time.time(),
                online=True,
                gpu_name="Test GPU 24GB",
                vram_total_mb=24576.0,
                vram_used_mb=9216.0,
                vram_free_mb=15360.0,
                engine="llama-server",
                engine_healthy=True,
                engine_url=llama.url,
                engine_build="b5100",
                context_length=context_length,
                storage_mounted=True,
                models=[LoadedModel(id="Qwen3-8B", status="loaded", size_bytes=5 * 1024**3)],
            )
            with _agent_bridge_server(agent_client) as agent_url:
                prev_nodes = dict(router_mod.cluster.nodes)
                router_mod.cluster.nodes["bench-gpu"] = _make_node(
                    "bench-gpu",
                    engine_url=llama.url,
                    agent_url=agent_url,
                    context_length=context_length,
                )
                try:
                    yield router_client, llama
                finally:
                    router_mod.cluster.nodes.clear()
                    router_mod.cluster.nodes.update(prev_nodes)
                    llama.close()


def test_bench_kv_end_to_end_sse_recall_eviction_and_math(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _wired_bench_cluster(tmp_path, monkeypatch) as (router_client, llama):
        resp = router_client.post(
            "/api/bench/kv/stream",
            json={
                "node_id": "bench-gpu",
                "models": ["Qwen3-8B"],
                "preset": "ceiling",
                "contexts": [2048],
                "cold_disk": True,
                "needles_per_rung": 3,
            },
        )
        assert resp.status_code == 200
        assert resp.headers.get("content-type", "").startswith("text/event-stream")

        events = _parse_sse_events(resp.text)
        done_events = [payload for ev, payload in events if ev == "done" or payload.get("type") == "done"]
        assert done_events, f"Expected terminal done event in SSE stream; got events: {[e[0] for e in events]}"

        raw_report = done_events[-1].get("report") if "report" in done_events[-1] else done_events[-1]
        report = shared_models.KvBenchReport.model_validate(raw_report)
        assert report.node_id == "bench-gpu"
        assert report.run_nonce
        assert len(report.rungs) == 1

        rung = report.rungs[0]
        assert rung.status == "ok"
        assert rung.needles_total == 3
        assert rung.needles_passed == 3
        assert rung.negative_ctrl_passed is True

        # run_nonce present at start of cold prefill prompt
        assert llama.cold_prompts, "Expected at least one cold prefill prompt"
        assert report.run_nonce in llama.cold_prompts[0][:256]

        # Unload called between slot save and slot restore
        actions = [
            c.get("action") or c.get("endpoint")
            for c in llama.calls
            if c.get("action") in ("save", "restore") or c.get("endpoint") == "/models/unload"
        ]
        assert "save" in actions and "/models/unload" in actions and "restore" in actions
        assert actions.index("save") < actions.index("/models/unload") < actions.index("restore")
        assert rung.vram_evicted_confirmed is True

        # Timing & speedup math
        assert rung.kv_restore_ms is not None and rung.warm_ttft_ms is not None
        assert rung.total_resume_ms == pytest.approx(rung.kv_restore_ms + rung.warm_ttft_ms, rel=0.05, abs=1.0)
        assert rung.cold_ttft_ms is not None and rung.cold_ttft_ms > 0
        assert rung.speedup_x == pytest.approx(rung.cold_ttft_ms / rung.total_resume_ms, rel=0.05, abs=0.05)

        # Persisted in history & profiles
        hist = router_client.get("/api/bench/kv/history").json()
        assert any(r.get("id") == report.id for r in hist)
        profs = router_client.get("/api/bench/kv/profiles").json()
        assert any(p.get("node_id") == "bench-gpu" and p.get("model") == "Qwen3-8B" for p in profs)


def test_bench_kv_end_to_end_flags_truncated_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Stub returns only 128 prompt_tokens for a 4096-token target rung -> must flag "truncated"
    with _wired_bench_cluster(tmp_path, monkeypatch, truncate_prompt_tokens=128) as (router_client, _llama):
        resp = router_client.post(
            "/api/bench/kv/stream",
            json={
                "node_id": "bench-gpu",
                "models": ["Qwen3-8B"],
                "preset": "ceiling",
                "contexts": [4096],
                "cold_disk": False,
                "needles_per_rung": 3,
            },
        )
        assert resp.status_code == 200
        events = _parse_sse_events(resp.text)
        done_events = [payload for ev, payload in events if ev == "done" or payload.get("type") == "done"]
        assert done_events
        raw_report = done_events[-1].get("report") if "report" in done_events[-1] else done_events[-1]
        report = shared_models.KvBenchReport.model_validate(raw_report)
        assert len(report.rungs) == 1
        assert report.rungs[0].status == "truncated"


def test_bench_kv_end_to_end_early_stops_on_oom(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Trigger OOM at >= 4000 chars (~1000+ tokens) on rung 2048 so 8192 and 16384 do NOT run
    with _wired_bench_cluster(tmp_path, monkeypatch, oom_min_chars=4000) as (router_client, _llama):
        resp = router_client.post(
            "/api/bench/kv/stream",
            json={
                "node_id": "bench-gpu",
                "models": ["Qwen3-8B"],
                "preset": "ceiling",
                "contexts": [2048, 8192, 16384],
                "cold_disk": False,
                "needles_per_rung": 3,
            },
        )
        assert resp.status_code == 200
        events = _parse_sse_events(resp.text)
        done_events = [payload for ev, payload in events if ev == "done" or payload.get("type") == "done"]
        assert done_events
        raw_report = done_events[-1].get("report") if "report" in done_events[-1] else done_events[-1]
        report = shared_models.KvBenchReport.model_validate(raw_report)
        assert any(r.status == "oom" and r.target_ctx == 2048 for r in report.rungs)
        # Higher rungs must not have been executed after OOM
        executed_ctxs = [r.target_ctx for r in report.rungs]
        assert 8192 not in executed_ctxs and 16384 not in executed_ctxs
