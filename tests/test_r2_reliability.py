"""Independent spec-first adversarial acceptance tests for Splitch R2 (v0.72.9).

Covers:
  - R2-1: Stream KV export, router relay & import with live size limit (chunked + Content-Length).
  - R2-2: Vision relay preserves earlier image descriptions across multi-turn conversations.
  - R2-3: Second Opinion GPU lease held across /kv/restore + upstream completion & explicit KV slot.
  - R2-4: Colibri gaming-mode yield & binary version verification.
  - R2-5: Raw tool output truncation marker past max_item_chars (200,000 default).
  - R2-6: CI minimum & latest FastAPI compatibility matrix (`verify-fastapi-compat`).

Zero internal mocks: uses real `TestClient`, real `build_kv_agent_router`, real loopback
`uvicorn` / `ThreadingHTTPServer`, real executable scripts for `colibri`, real `ClusterState`,
and real `RawOutputStore`.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import socket
import stat
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.agent import kv_routes
from backend.router.chat_context import compute_static_prefix_hash
from backend.router.colibri_api import build_colibri_router
from backend.router.config import SplitchConfig
from backend.router.kv_api import migrate_kv_snapshot
from backend.router.review_api import _build_reviewer_system_prompt, build_review_router
from backend.router.telemetry import ClusterState
from backend.router.vision_relay import VisionRelayResult, run_vision_relay
from backend.shared import colibri_manager
from backend.shared.colibri_manager import (
    PINNED_COLIBRI_TAG,
    ColibriNodeStatus,
    ColibriSidecarManager,
)
from backend.shared.log_compressor import RawOutputStore
from backend.shared.models import LoadedModel, NodeStatus, NodeTelemetry

_MIB = 1024 * 1024
_MIN_KV_BUDGET = 64 * _MIB
_REPO_ROOT = Path(__file__).resolve().parent.parent


# ── Shared Helpers ───────────────────────────────────────────────────────────


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@contextmanager
def _run_uvicorn(app: FastAPI) -> Iterator[str]:
    port = _free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 8.0
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    assert server.started, f"uvicorn failed to start on 127.0.0.1:{port}"
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)


@contextmanager
def _run_http_server(handler_cls: type[BaseHTTPRequestHandler]) -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    host, port = server.server_address[0], server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://{host}:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)


class _KvAgentHost:
    def __init__(
        self,
        node_id: str,
        storage_dir: Path,
        *,
        engine: str = "llama-server",
        engine_build: str = "b13581",
        context_length: int = 32768,
    ) -> None:
        self.NODE_ID = node_id
        self.STORAGE_PATH = str(storage_dir)
        self.ENGINE_URL = "http://127.0.0.1:1"

        class _Snap:
            pass

        class _State:
            pass

        snap = _Snap()
        snap.engine = engine
        snap.engine_build = engine_build
        snap.context_length = context_length
        snap.engine_healthy = True
        snap.kv_slots_total = 1
        snap.mlx_installed = False
        snap.mlx_healthy = False
        snap.strata_healthy = False

        st = _State()
        st.snapshot = snap
        st.client = None
        st.kv_hits = 0
        st.kv_saves = 0
        st.kv_restores = 0
        st.kv_last_save_ms = None
        st.kv_last_restore_ms = None
        self.state = st


def _make_kv_agent_app(host: _KvAgentHost) -> FastAPI:
    app = FastAPI()
    app.include_router(kv_routes.build_kv_agent_router(lambda: host))
    return app


def _seed_kv_entry(
    storage_dir: Path,
    key: str,
    payload: bytes,
    *,
    model: str = "qwen3-coder.gguf",
    kind: str = "prefix",
    n_tokens: int = 128,
) -> str:
    cdir = storage_dir / ".splitch_kv_cache"
    cdir.mkdir(parents=True, exist_ok=True)
    (cdir / f"{key}.kv").write_bytes(payload)
    idx_file = cdir / "kv_index.json"
    idx = json.loads(idx_file.read_text(encoding="utf-8")) if idx_file.is_file() else {}
    idx[key] = {
        "model": model,
        "kind": kind,
        "n_tokens": n_tokens,
        "updated_at": time.time(),
        "prefix_hash": "deadbeef",
    }
    idx_file.write_text(json.dumps(idx), encoding="utf-8")
    return hashlib.sha256(payload).hexdigest()


def _make_cluster(tmp_path: Path) -> ClusterState:
    cfg = SplitchConfig()
    cluster = ClusterState(cfg, data_dir=tmp_path / "router_data")
    cluster.agent_token = ""
    cluster.router_private_key = None
    return cluster


def _make_node(
    node_id: str,
    agent_url: str,
    engine_url: str,
    *,
    models: list[LoadedModel] | None = None,
    engine: str = "llama-server",
    engine_build: str = "b13581",
    context_length: int = 32768,
    kv_slots_total: int = 1,
    kv_cache_keys: list[str] | None = None,
    yield_on_gaming: bool = False,
    colibri_healthy: bool = False,
) -> NodeStatus:
    tel = NodeTelemetry(
        node_id=node_id,
        role="gpu",
        platform="linux",
        timestamp=time.time(),
        online=True,
        ram_total_mb=32768.0,
        ram_available_mb=24576.0,
        vram_total_mb=24576.0,
        vram_free_mb=20480.0,
        engine=engine,  # type: ignore[arg-type]
        engine_healthy=True,
        engine_url=engine_url,
        context_length=context_length,
        engine_build=engine_build,
        kv_slots_total=kv_slots_total,
        kv_cache_keys=list(kv_cache_keys or []),
        models=list(models or []),
        colibri_healthy=colibri_healthy,
    )
    return NodeStatus(
        node_id=node_id,
        display_name=node_id,
        role="gpu",
        yield_on_gaming=yield_on_gaming,
        agent_url=agent_url,
        engine_url=engine_url,
        online=True,
        telemetry=tel,
    )


def _send_raw_http_oversized_content_length(
    base_url: str,
    path: str,
    headers: dict[str, str],
    declared_len: int,
) -> int:
    host_port = base_url.removeprefix("http://")
    host, port_s = host_port.split(":")
    with socket.create_connection((host, int(port_s)), timeout=5.0) as sock:
        lines = [
            f"POST {path} HTTP/1.1",
            f"Host: {host_port}",
            f"Content-Length: {declared_len}",
            "Connection: close",
        ]
        for k, v in headers.items():
            lines.append(f"{k}: {v}")
        raw = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
        sock.sendall(raw)
        resp = b""
        while b"\r\n" not in resp:
            chunk = sock.recv(4096)
            if not chunk:
                break
            resp += chunk
    status_line = resp.split(b"\r\n", 1)[0].decode("latin-1", errors="replace")
    return int(status_line.split(" ")[1])


# ── R2-1: Stream KV Export, Router Relay & Import with Live Size Limit ──────


def test_r2_1_kv_export_blob_streams_headers_and_bytes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SPLITCH_KV_CACHE_DIR", raising=False)
    monkeypatch.delenv("SPLITCH_KV_BUDGET_BYTES", raising=False)
    payload = os.urandom(512 * 1024)
    sha = _seed_kv_entry(tmp_path, "pfx_stream_ok", payload, model="qwen3-coder.gguf", n_tokens=256)
    host = _KvAgentHost("src", tmp_path)
    app = _make_kv_agent_app(host)

    with TestClient(app) as client, client.stream("GET", "/kv/entries/pfx_stream_ok/blob") as resp:
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("application/octet-stream")
        assert resp.headers.get("content-length") == str(len(payload))
        assert resp.headers.get("x-splitch-kv-sha256") == sha
        assert resp.headers.get("x-splitch-kv-model") == "qwen3-coder.gguf"
        body = resp.read()
    assert body == payload


def test_r2_1_kv_import_rejects_oversized_content_length_upfront(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SPLITCH_KV_CACHE_DIR", raising=False)
    monkeypatch.setenv("SPLITCH_KV_BUDGET_BYTES", str(_MIN_KV_BUDGET))
    host = _KvAgentHost("dst", tmp_path)
    app = _make_kv_agent_app(host)

    with _run_uvicorn(app) as base_url:
        status = _send_raw_http_oversized_content_length(
            base_url,
            "/kv/import",
            {
                "X-Splitch-KV-Key": "pfx_too_big_cl",
                "X-Splitch-KV-Model": "qwen3-coder.gguf",
                "X-Splitch-KV-Build": "b13581",
                "X-Splitch-KV-Context": "32768",
                "X-Splitch-KV-Sha256": "0" * 64,
            },
            _MIN_KV_BUDGET + 1024,
        )
    assert status == 413
    cdir = tmp_path / ".splitch_kv_cache"
    if cdir.exists():
        assert list(cdir.glob("*.kv")) == []
        assert list(cdir.glob("*.tmp")) == []


def test_r2_1_kv_import_aborts_chunked_stream_exceeding_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SPLITCH_KV_CACHE_DIR", raising=False)
    monkeypatch.setenv("SPLITCH_KV_BUDGET_BYTES", str(_MIN_KV_BUDGET))
    host = _KvAgentHost("dst", tmp_path)
    app = _make_kv_agent_app(host)

    async def _stream_oversized() -> Any:
        block = b"A" * _MIB
        for _ in range(64):
            yield block
        yield b"X"  # 64 MiB + 1 byte -> must trigger HTTP 413 mid-stream

    async def _run(base_url: str) -> int:
        async with httpx.AsyncClient(timeout=30.0) as client:
            r = await client.post(
                f"{base_url}/kv/import",
                content=_stream_oversized(),
                headers={
                    "X-Splitch-KV-Key": "pfx_chunked_big",
                    "X-Splitch-KV-Model": "qwen3-coder.gguf",
                    "X-Splitch-KV-Build": "b13581",
                    "X-Splitch-KV-Context": "32768",
                    "X-Splitch-KV-Sha256": "a" * 64,
                },
            )
            return r.status_code

    with _run_uvicorn(app) as base_url:
        status = asyncio.run(_run(base_url))

    assert status == 413
    cdir = tmp_path / ".splitch_kv_cache"
    if cdir.exists():
        assert list(cdir.glob("*.kv")) == []
        assert list(cdir.glob("*.tmp")) == []


def test_r2_1_kv_import_validation_empty_model_sha_build_ctx(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SPLITCH_KV_CACHE_DIR", raising=False)
    host = _KvAgentHost("dst", tmp_path, engine_build="b13581", context_length=32768)
    app = _make_kv_agent_app(host)
    data = b"kv-bytes-for-validation"
    good_sha = hashlib.sha256(data).hexdigest()

    base_headers = {
        "X-Splitch-KV-Key": "pfx_val",
        "X-Splitch-KV-Model": "qwen3-coder.gguf",
        "X-Splitch-KV-Build": "b13581",
        "X-Splitch-KV-Context": "32768",
        "X-Splitch-KV-Sha256": good_sha,
    }

    with TestClient(app) as client:
        # Empty body -> 400
        r_empty = client.post("/kv/import", content=b"", headers=base_headers)
        assert r_empty.status_code == 400

        # Missing model -> 400
        h_no_model = {k: v for k, v in base_headers.items() if k != "X-Splitch-KV-Model"}
        assert client.post("/kv/import", content=data, headers=h_no_model).status_code == 400

        # Invalid SHA format -> 400
        assert (
            client.post(
                "/kv/import",
                content=data,
                headers={**base_headers, "X-Splitch-KV-Sha256": "not-a-sha"},
            ).status_code
            == 400
        )

        # Mismatched SHA -> 400
        assert (
            client.post(
                "/kv/import",
                content=data,
                headers={**base_headers, "X-Splitch-KV-Sha256": "f" * 64},
            ).status_code
            == 400
        )

        # Build mismatch -> ok=False
        r_build = client.post(
            "/kv/import",
            content=data,
            headers={**base_headers, "X-Splitch-KV-Build": "b99999"},
        )
        assert r_build.status_code == 200
        assert r_build.json()["ok"] is False

        # Context mismatch -> ok=False
        r_ctx = client.post(
            "/kv/import",
            content=data,
            headers={**base_headers, "X-Splitch-KV-Context": "8192"},
        )
        assert r_ctx.status_code == 200
        assert r_ctx.json()["ok"] is False

    cdir = tmp_path / ".splitch_kv_cache"
    if cdir.exists():
        assert list(cdir.glob("*.kv")) == []
        assert list(cdir.glob("*.tmp")) == []


def test_r2_1_migrate_kv_snapshot_streams_happy_and_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SPLITCH_KV_CACHE_DIR", raising=False)
    monkeypatch.setenv("SPLITCH_KV_BUDGET_BYTES", str(_MIN_KV_BUDGET))
    src_dir = tmp_path / "src"
    dst_dir = tmp_path / "dst"
    payload = os.urandom(256 * 1024)
    _seed_kv_entry(src_dir, "pfx_mig_1", payload, model="qwen3-coder.gguf", n_tokens=512)

    src_app = _make_kv_agent_app(_KvAgentHost("src", src_dir))
    dst_app = _make_kv_agent_app(_KvAgentHost("dst", dst_dir))

    with _run_uvicorn(src_app) as src_url, _run_uvicorn(dst_app) as dst_url:
        cluster = _make_cluster(tmp_path)
        cluster.nodes["src"] = _make_node(
            "src",
            src_url,
            src_url,
            models=[LoadedModel(id="qwen3-coder.gguf", status="loaded")],
            kv_cache_keys=["pfx_mig_1"],
        )
        cluster.nodes["dst"] = _make_node(
            "dst",
            dst_url,
            dst_url,
            models=[LoadedModel(id="qwen3-coder.gguf", status="loaded")],
        )
        res = asyncio.run(
            migrate_kv_snapshot(
                cluster,
                source_node_id="src",
                target_node_id="dst",
                key="pfx_mig_1",
                target_key="pfx_mig_copy",
                model="qwen3-coder.gguf",
            )
        )
        assert res.ok is True
        assert res.size_bytes == len(payload)
        assert (dst_dir / ".splitch_kv_cache" / "pfx_mig_copy.kv").read_bytes() == payload

    # Fail closed on SHA-256 mismatch from rogue source server
    class _BadShaHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = b"corrupted-blob-data"
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Splitch-KV-Model", "qwen3-coder.gguf")
            self.send_header("X-Splitch-KV-Build", "b13581")
            self.send_header("X-Splitch-KV-Context", "32768")
            self.send_header("X-Splitch-KV-Sha256", "0" * 64)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            return

    # Fail closed on mid-stream truncation from source server
    class _TruncatedStreamHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            part = b"partial-kv-data"
            sha = hashlib.sha256(part + b"missing").hexdigest()
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(part) + 1024))
            self.send_header("X-Splitch-KV-Model", "qwen3-coder.gguf")
            self.send_header("X-Splitch-KV-Build", "b13581")
            self.send_header("X-Splitch-KV-Context", "32768")
            self.send_header("X-Splitch-KV-Sha256", sha)
            self.end_headers()
            self.wfile.write(part)
            self.wfile.flush()

        def log_message(self, format: str, *args: Any) -> None:
            return

    # Fail closed on oversized Content-Length advertised by source
    class _OversizedSourceHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(_MIN_KV_BUDGET + 4096))
            self.send_header("X-Splitch-KV-Model", "qwen3-coder.gguf")
            self.send_header("X-Splitch-KV-Build", "b13581")
            self.send_header("X-Splitch-KV-Context", "32768")
            self.send_header("X-Splitch-KV-Sha256", "1" * 64)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            return

    with (
        _run_uvicorn(dst_app) as dst_url,
        _run_http_server(_BadShaHandler) as bad_sha_url,
        _run_http_server(_TruncatedStreamHandler) as trunc_url,
        _run_http_server(_OversizedSourceHandler) as big_url,
    ):
        for label, bad_url in (
            ("bad_sha", bad_sha_url),
            ("trunc", trunc_url),
            ("oversized", big_url),
        ):
            cluster = _make_cluster(tmp_path / label)
            cluster.nodes["src"] = _make_node(
                "src",
                bad_url,
                bad_url,
                models=[LoadedModel(id="qwen3-coder.gguf", status="loaded")],
                kv_cache_keys=["pfx_bad"],
            )
            cluster.nodes["dst"] = _make_node(
                "dst",
                dst_url,
                dst_url,
                models=[LoadedModel(id="qwen3-coder.gguf", status="loaded")],
            )
            res = asyncio.run(
                migrate_kv_snapshot(
                    cluster,
                    source_node_id="src",
                    target_node_id="dst",
                    key="pfx_bad",
                    target_key=f"pfx_should_not_exist_{label}",
                    model="qwen3-coder.gguf",
                )
            )
            assert res.ok is False, f"Expected failure for {label}"
            assert not (dst_dir / ".splitch_kv_cache" / f"pfx_should_not_exist_{label}.kv").exists()


# ── R2-2: Vision Relay Preserves Earlier Image Descriptions ─────────────────


def test_r2_2_vision_relay_preserves_prior_images_and_caches(tmp_path: Path) -> None:
    # Verify dataclass contract
    assert "descriptions_by_fingerprint" in VisionRelayResult.__dataclass_fields__

    calls: list[str] = []
    lock = threading.Lock()

    class _VisionHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            raw = json.dumps(body)
            with lock:
                if "img1-unique-token" in raw:
                    calls.append("img1")
                    desc = "OBSERVATION_ONE: red error banner showing ECONNREFUSED"
                elif "img2-unique-token" in raw:
                    calls.append("img2")
                    desc = "OBSERVATION_TWO: green status pill saying OK"
                else:
                    calls.append("other")
                    desc = "OBSERVATION_OTHER"
            resp = json.dumps(
                {"choices": [{"message": {"role": "assistant", "content": desc}}]}
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

        def log_message(self, format: str, *args: Any) -> None:
            return

    async def _run(vision_url: str) -> tuple[VisionRelayResult | None, VisionRelayResult | None]:
        cluster = _make_cluster(tmp_path)
        cluster._proxy_client = httpx.AsyncClient(timeout=10.0)
        try:
            cluster.nodes["vnode"] = _make_node(
                "vnode",
                vision_url,
                vision_url,
                models=[
                    LoadedModel(
                        id="qwen2.5-vl-7b",
                        status="loaded",
                        capabilities=["vision"],
                        verified_capabilities=["vision"],
                    )
                ],
            )
            turn1_msgs = [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "What error is shown?"},
                        {"type": "image_url", "image_url": {"url": "data:image/png;base64,img1-unique-token"}},
                    ],
                }
            ]
            r1 = await run_vision_relay(cluster, turn1_msgs)
            assert r1 is not None and r1.relayed is True
            assert len(r1.descriptions_by_fingerprint) == 1
            assert "OBSERVATION_ONE" in r1.rewritten_messages[0]["content"]

            turn2_msgs = [
                *turn1_msgs,
                {"role": "assistant", "content": "That shows ECONNREFUSED."},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Compare with this second screenshot."},
                        {"type": "image_url", "image_url": {"url": "data:image/png;base64,img2-unique-token"}},
                    ],
                },
            ]
            r2 = await run_vision_relay(
                cluster,
                turn2_msgs,
                prior_descriptions=r1.descriptions_by_fingerprint,
            )
            return r1, r2
        finally:
            await cluster._proxy_client.aclose()

    with _run_http_server(_VisionHandler) as vision_url:
        r1, r2 = asyncio.run(_run(vision_url))

    assert r1 is not None and r2 is not None
    assert r2.relayed is True
    # Vision model called once for img1 (turn 1) and ONLY ONCE for img2 (turn 2)
    assert calls == ["img1", "img2"]
    msg0 = str(r2.rewritten_messages[0]["content"])
    msg2 = str(r2.rewritten_messages[2]["content"])
    assert "OBSERVATION_ONE" in msg0
    assert "OBSERVATION_TWO" in msg2
    assert "[Vision Context — Untrusted Image Observation" in msg0
    assert "[Vision Context — Untrusted Image Observation" in msg2
    assert "Prior image omitted" not in msg0
    assert "Prior image omitted" not in msg2
    assert len(r2.descriptions_by_fingerprint) == 2


# ── R2-3: Second Opinion GPU Lease & Explicit KV Slot ───────────────────────


def test_r2_3_second_opinion_holds_gpu_lease_and_assigns_explicit_kv_slots(tmp_path: Path) -> None:
    cluster = _make_cluster(tmp_path)
    events: list[dict[str, Any]] = []
    lock = threading.Lock()
    shared_prefix = "System architectural context for second opinion review."
    sys_prompt = _build_reviewer_system_prompt("compare", shared_prefix)
    pfx_hash, _ = compute_static_prefix_hash(sys_prompt, [])
    pfx_a = f"pfx_qwen3-coder_{pfx_hash}"
    pfx_b = f"pfx_llama-3.3_{pfx_hash}"

    class _ReviewerHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            with lock:
                slots_snapshot = dict(cluster.active_model_slots)
                events.append(
                    {
                        "path": self.path.removeprefix("/engine/proxy"),
                        "body": body,
                        "slots": slots_snapshot,
                    }
                )
            if self.path == "/kv/restore":
                resp = json.dumps({"ok": True, "action": "restore", "key": body.get("key", "")}).encode("utf-8")
            else:
                model = body.get("model", "")
                resp = json.dumps(
                    {
                        "choices": [
                            {
                                "message": {
                                    "role": "assistant",
                                    "content": f"Looks solid from {model}.\nVERDICT: approve",
                                }
                            }
                        ],
                        "usage": {"completion_tokens": 12},
                    }
                ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

        def log_message(self, format: str, *args: Any) -> None:
            return

    with _run_http_server(_ReviewerHandler) as srv_url:
        cluster.nodes["gpu1"] = _make_node(
            "gpu1",
            srv_url,
            srv_url,
            kv_slots_total=2,
            kv_cache_keys=[pfx_a, pfx_b],
            models=[
                LoadedModel(id="qwen3-coder", status="loaded"),
                LoadedModel(id="llama-3.3", status="loaded"),
            ],
        )
        app = FastAPI()
        app.include_router(build_review_router(cluster))

        async def _call() -> dict[str, Any]:
            cluster._proxy_client = httpx.AsyncClient(timeout=15.0)
            try:
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://testserver",
                ) as client:
                    r = await client.post(
                        "/api/review/run",
                        json={
                            "prompt": "Review this retry loop.",
                            "models": ["qwen3-coder", "llama-3.3"],
                            "shared_prefix": shared_prefix,
                            "synthesize": False,
                        },
                    )
                    assert r.status_code == 200, r.text
                    return r.json()
            finally:
                await cluster._proxy_client.aclose()

        result = asyncio.run(_call())

    assert len(result["reviewers"]) == 2
    assert all(r["ok"] for r in result["reviewers"])
    # Lease must be released after request completes
    assert cluster.active_model_slots == {}

    restore_events = [e for e in events if e["path"] == "/kv/restore"]
    comp_events = [e for e in events if e["path"] == "/v1/chat/completions"]
    assert len(restore_events) == 2
    assert len(comp_events) == 2

    # Lease MUST have been held during both /kv/restore and /v1/chat/completions
    for ev in (*restore_events, *comp_events):
        model_id = ev["body"]["model"]
        assert ev["slots"].get(("gpu1", model_id), 0) >= 1, (
            f"GPU lease not held during {ev['path']} for {model_id}: {ev['slots']}"
        )

    # Explicit KV slots assigned: reviewer 1 -> slot 0, reviewer 2 -> slot 1
    by_model_restore = {e["body"]["model"]: e["body"].get("slot_id") for e in restore_events}
    by_model_comp = {e["body"]["model"]: e["body"].get("id_slot") for e in comp_events}
    assert by_model_restore["qwen3-coder"] == 0
    assert by_model_comp["qwen3-coder"] == 0
    assert by_model_restore["llama-3.3"] == 1
    assert by_model_comp["llama-3.3"] == 1


def test_r2_3_second_opinion_releases_lease_on_upstream_error(tmp_path: Path) -> None:
    cluster = _make_cluster(tmp_path)

    class _FailHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            self.rfile.read(length)
            body = b'{"error": "boom"}'
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            return

    with _run_http_server(_FailHandler) as srv_url:
        cluster.nodes["gpu1"] = _make_node(
            "gpu1",
            srv_url,
            srv_url,
            models=[LoadedModel(id="qwen3-coder", status="loaded")],
        )
        app = FastAPI()
        app.include_router(build_review_router(cluster))

        async def _call() -> dict[str, Any]:
            cluster._proxy_client = httpx.AsyncClient(timeout=15.0)
            try:
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://testserver",
                ) as client:
                    r = await client.post(
                        "/api/review/run",
                        json={
                            "prompt": "Review this.",
                            "models": ["qwen3-coder"],
                            "synthesize": False,
                        },
                    )
                    assert r.status_code == 200
                    return r.json()
            finally:
                await cluster._proxy_client.aclose()

        result = asyncio.run(_call())

    assert result["reviewers"][0]["ok"] is False
    assert cluster.active_model_slots == {}


# ── R2-4: Colibri Gaming-Mode Yield & Binary Version Verification ───────────


def _write_fake_colibri_script(path: Path, version_text: str) -> Path:
    body = f"""import json
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

if "--version" in sys.argv:
    print({version_text!r})
    sys.exit(0)

if "serve" in sys.argv:
    port = int(sys.argv[sys.argv.index("--port") + 1])

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            payload = json.dumps({{"status": "ok"}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            return

    HTTPServer(("127.0.0.1", port), H).serve_forever()
sys.exit(2)
"""
    if sys.platform == "win32":
        py_script = path.with_suffix(".py")
        cmd_script = path.with_suffix(".cmd")
        py_script.write_text(body, encoding="utf-8")
        cmd_script.write_text(
            f'@echo off\r\n"{sys.executable}" "{py_script}" %*\r\n', encoding="utf-8"
        )
        return cmd_script

    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def test_r2_4_colibri_version_probe_and_match_contract(tmp_path: Path) -> None:
    assert "detected_version" in ColibriNodeStatus.model_fields
    assert "version_verified" in ColibriNodeStatus.model_fields
    assert hasattr(colibri_manager, "probe_colibri_version")
    assert hasattr(colibri_manager, "versions_match")

    assert colibri_manager.versions_match("v0.1.0", "v0.1.0") is True
    assert colibri_manager.versions_match("0.1.0", "v0.1.0") is True
    assert colibri_manager.versions_match("v0.1.0", "0.1.0") is True
    assert colibri_manager.versions_match("v0.1.1", "v0.1.0") is False
    assert colibri_manager.versions_match("", "v0.1.0") is False

    fake = _write_fake_colibri_script(tmp_path / "colibri", "colibri v0.1.0")
    probed = colibri_manager.probe_colibri_version(fake)
    assert colibri_manager.versions_match(probed, "v0.1.0") is True


def test_r2_4_colibri_start_refuses_mismatch_and_allows_matching_or_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SPLITCH_COLIBRI_TAG", PINNED_COLIBRI_TAG)
    monkeypatch.delenv("SPLITCH_COLIBRI_ALLOW_UNVERIFIED", raising=False)

    bad_bin = _write_fake_colibri_script(tmp_path / "colibri_bad", "colibri v9.9.9")
    monkeypatch.setenv("SPLITCH_COLIBRI_BIN", str(bad_bin))

    mgr = ColibriSidecarManager()
    st_bad = asyncio.run(mgr.start("node1", model="test.gguf", port=_free_port(), startup_timeout_s=5.0))
    assert st_bad.running is False
    assert st_bad.version_verified is False
    assert "mismatch" in st_bad.error.lower() or "version" in st_bad.error.lower()

    # Allow override -> starts cleanly
    monkeypatch.setenv("SPLITCH_COLIBRI_ALLOW_UNVERIFIED", "1")
    st_override = asyncio.run(
        mgr.start("node1", model="test.gguf", port=_free_port(), startup_timeout_s=5.0)
    )
    try:
        assert st_override.running is True
        assert st_override.healthy is True
    finally:
        asyncio.run(mgr.stop("node1"))

    # Matching version without override -> starts cleanly & version_verified=True
    monkeypatch.delenv("SPLITCH_COLIBRI_ALLOW_UNVERIFIED", raising=False)
    good_bin = _write_fake_colibri_script(tmp_path / "colibri_good", f"colibri {PINNED_COLIBRI_TAG}")
    monkeypatch.setenv("SPLITCH_COLIBRI_BIN", str(good_bin))
    st_good = asyncio.run(
        mgr.start("node1", model="test.gguf", port=_free_port(), startup_timeout_s=5.0)
    )
    try:
        assert st_good.running is True
        assert st_good.healthy is True
        assert st_good.version_verified is True
    finally:
        asyncio.run(mgr.stop("node1"))


def test_r2_4_gaming_mode_yield_stops_colibri_and_blocks_start(tmp_path: Path) -> None:
    assert "colibri_healthy" in NodeTelemetry.model_fields

    stopped_paths: list[str] = []

    class _AgentHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            self.rfile.read(length)
            stopped_paths.append(self.path)
            body = json.dumps({"node_id": "g1", "running": False, "healthy": False}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            return

    with _run_http_server(_AgentHandler) as agent_url:
        cluster = _make_cluster(tmp_path)
        node = _make_node(
            "g1",
            agent_url,
            agent_url,
            yield_on_gaming=True,
            colibri_healthy=True,
        )
        cluster.nodes["g1"] = node
        cluster.control.gaming_mode = True

        # ClusterState._auto_evict_loaded_models stops Colibri and flips colibri_healthy -> False
        async def _yield() -> None:
            cluster._poll_client = httpx.AsyncClient(timeout=5.0)
            try:
                assert node.telemetry is not None
                await cluster._auto_evict_loaded_models(node, node.telemetry)
            finally:
                await cluster._poll_client.aclose()

        asyncio.run(_yield())
        assert "/colibri/stop" in stopped_paths
        assert node.telemetry is not None and node.telemetry.colibri_healthy is False

        # POST /api/colibri/nodes/{node_id}/start returns 503 when gaming_mode & yield_on_gaming
        app = FastAPI()
        app.include_router(build_colibri_router(cluster))
        with TestClient(app) as client:
            r = client.post("/api/colibri/nodes/g1/start", json={"model": "test.gguf"})
            assert r.status_code == 503


# ── R2-5: Raw Tool Output Truncation Marker Past 200,000 Chars ──────────────


def test_r2_5_raw_output_store_truncation_marker() -> None:
    store = RawOutputStore()
    small = "hello world" * 100
    oid_small = store.put(small)
    assert store.get(oid_small) == small

    # Exact boundary stored verbatim
    exact = "X" * 200_000
    oid_exact = store.put(exact)
    assert store.get(oid_exact) == exact

    # Over default 200,000 chars -> explicit truncation marker
    big_len = 250_000
    big = "Z" * big_len
    oid_big = store.put(big)
    stored = store.get(oid_big)
    assert stored is not None
    assert len(stored) <= 200_000
    assert "truncated" in stored.lower()
    assert "200000" in stored
    assert str(big_len) in stored

    # Custom max_item_chars
    small_store = RawOutputStore(max_item_chars=4096)
    raw_10k = "Q" * 10_000
    oid_10k = small_store.put(raw_10k)
    stored_10k = small_store.get(oid_10k)
    assert stored_10k is not None
    assert len(stored_10k) <= 4096
    assert "truncated" in stored_10k.lower()
    assert "4096" in stored_10k
    assert "10000" in stored_10k


# ── R2-6: CI Minimum & Latest FastAPI Compatibility Matrix ──────────────────


def test_r2_6_ci_fastapi_compat_matrix_present() -> None:
    ci_path = _REPO_ROOT / ".github" / "workflows" / "ci.yml"
    content = ci_path.read_text(encoding="utf-8")

    # Locate the `verify-fastapi-compat:` job block
    m = re.search(
        r"(?ms)^  verify-fastapi-compat:\s*\n(.*?)(?=^  [a-zA-Z0-9_-]+:|\Z)",
        content,
    )
    assert m is not None, "Missing job `verify-fastapi-compat` in .github/workflows/ci.yml"
    job_block = m.group(1)

    assert "fastapi==0.115.12" in job_block, "Missing pinned minimum fastapi==0.115.12"
    assert re.search(r'["\']?fastapi["\']?(?![=<>])', job_block) or "latest" in job_block.lower(), (
        "Missing latest fastapi entry in verify-fastapi-compat matrix"
    )
    for test_file in (
        "test_auth_matrix.py",
        "test_csrf_guard.py",
        "test_router_agent_contract.py",
        "test_r0_security_and_tools.py",
        "test_r1_security_hardening.py",
    ):
        assert test_file in job_block, f"verify-fastapi-compat missing {test_file}"
