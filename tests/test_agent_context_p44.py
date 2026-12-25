"""Zero-mock tests for Splitch P4.4 — Vision Relay MVP, Semantic Log Compression & Markdown Knowledge Vault."""

from __future__ import annotations

import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.router.chat_api import build_chat_router
from backend.router.chat_context import is_turn_tainted
from backend.router.chat_tool_schemas import APPROVAL_REQUIRED_TOOLS
from backend.router.config import SplitchConfig
from backend.router.telemetry import ClusterState
from backend.router.vault_kb import (
    build_vault_kb_router,
    execute_vault_tool,
    find_secret_violations,
    vault_add_todo_sync,
    vault_read_sync,
    vault_search_sync,
    vault_write_sync,
)
from backend.router.vision_relay import run_vision_relay
from backend.shared.log_compressor import (
    RawOutputStore,
    compress_tool_output,
    default_raw_output_store,
)
from backend.shared.models import AliasConfig, LoadedModel, NodeStatus, NodeTelemetry


def _start_vision_loopback(description: str) -> tuple[str, ThreadingHTTPServer, list[dict[str, Any]]]:
    calls: list[dict[str, Any]] = []

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            calls.append({"path": self.path, "body": body})
            payload = json.dumps(
                {
                    "id": "chatcmpl-vis",
                    "choices": [{"message": {"role": "assistant", "content": description}}],
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{port}", srv, calls


def _make_node(node_id: str, *, base_url: str, models: list[LoadedModel]) -> NodeStatus:
    return NodeStatus(
        node_id=node_id,
        display_name=node_id.upper(),
        role="gpu",
        agent_url=base_url,
        engine_url=base_url,
        online=True,
        telemetry=NodeTelemetry(
            node_id=node_id,
            platform="linux",
            timestamp=time.time(),
            engine="llama-server",
            engine_healthy=True,
            storage_mounted=True,
            vram_total_mb=24576,
            vram_free_mb=20000,
            models=models,
        ),
    )


# ── 1. Semantic Log Compression & Raw Output Retrieval ───────────────────────


def test_log_compressor_preserves_all_error_lines_and_raw_output(tmp_path: Path) -> None:
    lines = [f"INFO building module_{i} ok" for i in range(400)]
    lines[150] = "Traceback (most recent call last):"
    lines[151] = "AssertionError: expected status 200 got 403"
    lines[260] = "FAILED tests/test_auth.py::test_csrf"
    raw = "\n".join(lines)
    assert len(raw) > 6000

    store = RawOutputStore(max_items=8)
    comp = compress_tool_output(raw, max_chars=2500, tool_name="run_command", store=store)
    assert comp.compressed is True
    assert comp.dropped_lines > 250
    assert comp.kept_error_lines >= 3
    assert "Traceback (most recent call last):" in comp.text
    assert "AssertionError: expected status 200 got 403" in comp.text
    assert "FAILED tests/test_auth.py::test_csrf" in comp.text
    assert store.get(comp.output_id) == raw

    # Router GET /api/chat/tool-output/{output_id}
    oid = default_raw_output_store.put("raw payload text")
    cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
    app = FastAPI()
    app.include_router(build_chat_router(cluster, data_dir=tmp_path, skills_dir=tmp_path / "skills"))
    client = TestClient(app)

    r_ok = client.get(f"/api/chat/tool-output/{oid}")
    assert r_ok.status_code == 200
    assert r_ok.json()["content"] == "raw payload text"
    assert client.get("/api/chat/tool-output/nonexistent_id").status_code == 404


def test_raw_output_store_eviction_and_compressor_edge_cases() -> None:
    # Ring-buffer eviction when exceeding max_items (minimum clamped to 8)
    store = RawOutputStore(max_items=8)
    ids = [store.put(f"payload-{i}") for i in range(11)]
    for evicted_id in ids[:3]:
        assert store.get(evicted_id) is None
    for idx, kept_id in enumerate(ids[3:], start=3):
        assert store.get(kept_id) == f"payload-{idx}"

    # Short text below max_chars is returned uncompressed with no store entry
    short_res = compress_tool_output("all tests passed\n", max_chars=2500, store=store)
    assert short_res.compressed is False
    assert short_res.output_id == ""
    assert short_res.text == "all tests passed\n"
    assert short_res.dropped_lines == 0
    assert short_res.kept_error_lines == 0

    # Single-line huge minified JSON uses head+tail char truncation and preserves full raw text
    huge_json = json.dumps({"records": [{"id": i, "status": "ok"} for i in range(500)]})
    assert "\n" not in huge_json
    assert len(huge_json) > 6000
    json_res = compress_tool_output(huge_json, max_chars=1500, tool_name="read_file", store=store)
    assert json_res.compressed is True
    assert json_res.output_id != ""
    assert json_res.dropped_lines == 0
    assert json_res.kept_error_lines == 0
    assert len(json_res.text) < len(huge_json)
    assert f"raw_id={json_res.output_id}" in json_res.text
    assert store.get(json_res.output_id) == huge_json


# ── 2. Automatic Vision Relay MVP ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_vision_relay_rewrites_images_into_tainted_text_and_releases_lease(
    tmp_path: Path,
) -> None:
    base_url, srv, calls = _start_vision_loopback(
        "The screenshot shows a red banner: 'HTTP 502 Bad Gateway' next to port 8080."
    )
    try:
        cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
        cluster._proxy_client = httpx.AsyncClient()
        cluster.nodes["mac"] = _make_node(
            "mac",
            base_url=base_url,
            models=[
                LoadedModel(
                    id="Gemma-3-12B-IT",
                    status="loaded",
                    capabilities=["vision"],
                    verified_capabilities=["vision"],
                )
            ],
        )
        cluster.aliases["vision"] = AliasConfig(
            alias="vision", primary_node="mac", primary_model="Gemma-3-12B-IT"
        )

        msgs = [
            {"role": "system", "content": "You are a helper."},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Why is this failing?"},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="}},
                ],
            },
        ]
        res = await run_vision_relay(cluster, msgs)
        assert res is not None
        assert res.relayed is True
        assert res.vision_node == "mac"
        assert res.vision_model == "Gemma-3-12B-IT"
        assert "HTTP 502 Bad Gateway" in res.description
        # Rewritten message is pure string (no image_url parts left for text-only model)
        user_content = res.rewritten_messages[1]["content"]
        assert isinstance(user_content, str)
        assert "[Vision Context" in user_content
        assert "Untrusted Image Observation" in user_content
        assert "HTTP 502 Bad Gateway" in user_content
        # GpuSlotLease was cleanly released
        assert cluster.active_model_slots.get(("mac", "Gemma-3-12B-IT"), 0) == 0
        assert len(calls) == 1
    finally:
        await cluster.proxy_client.aclose()
        srv.shutdown()
        srv.server_close()


@pytest.mark.asyncio
async def test_vision_relay_returns_none_without_images_or_online_vision_model(
    tmp_path: Path,
) -> None:
    base_url, srv, _calls = _start_vision_loopback("unused")
    try:
        cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
        cluster._proxy_client = httpx.AsyncClient()
        cluster.nodes["mac"] = _make_node(
            "mac",
            base_url=base_url,
            models=[
                LoadedModel(
                    id="Gemma-3-12B-IT",
                    status="loaded",
                    capabilities=["vision"],
                    verified_capabilities=["vision"],
                )
            ],
        )

        # 1. No images in messages -> returns None
        no_img_msgs = [
            {"role": "user", "content": "Plain text prompt"},
            {"role": "user", "content": [{"type": "text", "text": "Only text part"}]},
        ]
        assert await run_vision_relay(cluster, no_img_msgs) is None

        # 2. Images present, but only text-only model is online (and vision node is offline) -> returns None
        cluster.nodes["mac"].online = False
        cluster.nodes["gpu1"] = _make_node(
            "gpu1",
            base_url=base_url,
            models=[LoadedModel(id="Qwen2.5-Coder-32B", status="loaded", capabilities=[])],
        )
        img_msgs = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Check screenshot"},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
                ],
            }
        ]
        assert await run_vision_relay(cluster, img_msgs) is None
    finally:
        await cluster.proxy_client.aclose()
        srv.shutdown()
        srv.server_close()


# ── 3. Obsidian-Compatible Markdown Knowledge Vault ──────────────────────────


@pytest.mark.asyncio
async def test_markdown_vault_crud_security_guards_and_router_endpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault_dir = tmp_path / "vault"
    vault_dir.mkdir()
    monkeypatch.setenv("SPLITCH_VAULT_PATH", str(vault_dir))

    # Approval & taint invariants
    assert "vault_write" in APPROVAL_REQUIRED_TOOLS
    assert "vault_add_todo" in APPROVAL_REQUIRED_TOOLS
    assert is_turn_tainted([{"role": "tool", "name": "vault_read", "content": "secret note"}]) is True

    # Write + Read + Todo + Search
    w = vault_write_sync(vault_dir, "20-Projects/Splitch", "# Splitch\nLocal AI router.\n")
    assert w["path"] == "20-Projects/Splitch.md"
    assert "Local AI router" in vault_read_sync(vault_dir, "20-Projects/Splitch.md")

    todo = vault_add_todo_sync(vault_dir, "20-Projects/Splitch", "Benchmark KV migration")
    assert todo["added"] == "Benchmark KV migration"
    assert "- [ ] Benchmark KV migration" in vault_read_sync(vault_dir, "20-Projects/Splitch.md")

    hits = vault_search_sync(vault_dir, "Benchmark migration")
    assert len(hits) == 1
    assert hits[0]["path"] == "20-Projects/Splitch.md"

    # Path traversal blocked
    with pytest.raises(ValueError, match="Path traversal blocked"):
        vault_write_sync(vault_dir, "../../etc/evil.md", "nope")

    # Secret-scrub guard blocks raw API keys / private keys
    assert "openai_or_anthropic_key" in find_secret_violations("token=sk-1234567890abcdefghijklmno")
    assert "private_key" in find_secret_violations("-----BEGIN OPENSSH PRIVATE KEY-----")
    with pytest.raises(ValueError, match="Secret-scrub guard"):
        vault_write_sync(vault_dir, "secrets.md", "api_key: sp_abcdefghijklmnopqrstuvwxyz1234")
    with pytest.raises(ValueError, match="Secret-scrub guard"):
        vault_add_todo_sync(vault_dir, "todo.md", "rotate ghp_1234567890abcdefghijklmno")

    # Async tool executor
    ok, out = await execute_vault_tool("vault_search", {"query": "Splitch"})
    assert ok is True
    assert "20-Projects/Splitch.md" in out

    # Router /api/vault/* endpoints
    app = FastAPI()
    app.include_router(build_vault_kb_router())
    client = TestClient(app)

    st = client.get("/api/vault/status").json()
    assert st["enabled"] is True
    assert st["note_count"] == 1

    sr = client.get("/api/vault/search?q=Benchmark").json()
    assert len(sr) == 1
    assert sr[0]["path"] == "20-Projects/Splitch.md"


@pytest.mark.asyncio
async def test_markdown_vault_edge_cases_overwrite_symlink_and_unconfigured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault_dir = tmp_path / "vault"
    vault_dir.mkdir()
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside_secret = outside_dir / "secret.md"
    outside_secret.write_text("TOP_SECRET_OUTSIDE_TOKEN_NEEDLE", encoding="utf-8")

    # overwrite=False raises FileExistsError on existing note
    vault_write_sync(vault_dir, "notes/existing.md", "v1\n", overwrite=False)
    with pytest.raises(FileExistsError, match="overwrite=False"):
        vault_write_sync(vault_dir, "notes/existing.md", "v2\n", overwrite=False)
    assert vault_read_sync(vault_dir, "notes/existing.md") == "v1\n"

    # POSIX symlink escape blocked on read, write, todo, search, and status count
    if os.name == "posix":
        escape_link = vault_dir / "escape.md"
        escape_link.symlink_to(outside_secret)
        with pytest.raises(ValueError, match="Symlink access blocked|Path traversal blocked"):
            vault_read_sync(vault_dir, "escape.md")
        with pytest.raises(ValueError, match="Symlink access blocked|Path traversal blocked"):
            vault_write_sync(vault_dir, "escape.md", "clobber")
        with pytest.raises(ValueError, match="Symlink access blocked|Path traversal blocked"):
            vault_add_todo_sync(vault_dir, "escape.md", "do evil")
        assert vault_search_sync(vault_dir, "TOP_SECRET_OUTSIDE_TOKEN_NEEDLE") == []

        monkeypatch.setenv("SPLITCH_VAULT_PATH", str(vault_dir))
        app_cfg = FastAPI()
        app_cfg.include_router(build_vault_kb_router())
        client_cfg = TestClient(app_cfg)
        assert client_cfg.get("/api/vault/status").json()["note_count"] == 1

    # Unconfigured vault (SPLITCH_VAULT_PATH unset)
    monkeypatch.delenv("SPLITCH_VAULT_PATH", raising=False)
    app = FastAPI()
    app.include_router(build_vault_kb_router())
    client = TestClient(app)

    st = client.get("/api/vault/status")
    assert st.status_code == 200
    assert st.json()["enabled"] is False
    assert st.json()["note_count"] == 0

    sr = client.get("/api/vault/search?q=Splitch")
    assert sr.status_code == 404

    ok, msg = await execute_vault_tool("vault_search", {"query": "Splitch"})
    assert ok is False
    assert "not configured" in msg
