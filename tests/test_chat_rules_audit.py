"""Tests for deterministic prompt rules injection & runtime guardrails audit (`v0.40.0`)."""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.agent import main as agent_main
from backend.router.chat_api import build_chat_router
from backend.router.config import NodeConfig, SplitchConfig
from backend.router.telemetry import ClusterState
from backend.shared.models import GpuDevice, NodeStatus, NodeTelemetry


def _build_audit_app(tmp_path: Path, transport: httpx.AsyncBaseTransport | None = None) -> FastAPI:
    cfg = SplitchConfig()
    cluster = ClusterState(cfg)
    if transport is not None:
        cluster._proxy_client = httpx.AsyncClient(transport=transport)
    cluster.nodes["node-a"] = NodeStatus(
        node_id="node-a",
        display_name="Node A",
        role="gpu",
        agent_url="http://127.0.0.1:8090",
        engine_url="http://127.0.0.1:8081",
        online=True,
        telemetry=NodeTelemetry(
            node_id="node-a",
            role="gpu",
            platform="linux",
            timestamp=time.time(),
            gpu_name="RTX 4090",
            vram_total_mb=24564.0,
            vram_used_mb=2000.0,
            vram_free_mb=22564.0,
            gpus=[GpuDevice(index=0, vendor="nvidia", name="RTX 4090", vram_total_mb=24564.0)],
            engine="llama-server",
            engine_healthy=True,
            tools_enabled=True,
            cmd_sandbox="bwrap",
            models=[{"id": "demo-coder", "status": "loaded"}],
        ),
    )
    cfg.nodes = [
        NodeConfig(
            id="node-a",
            display_name="Node A",
            agent_url="http://127.0.0.1:8090",
            engine_url="http://127.0.0.1:8081",
        )
    ]

    app = FastAPI()
    chat_router = build_chat_router(cluster, tmp_path / "data", tmp_path / "skills")
    app.include_router(chat_router)
    return app


def test_rules_audit_endpoint_reflects_sources_hashes_and_guardrails(tmp_path: Path) -> None:
    app = _build_audit_app(tmp_path)
    client = TestClient(app)

    rule_text = "Always run preflight checks before committing."
    expected_hash = hashlib.sha256(rule_text.encode("utf-8")).hexdigest()[:8]

    r_put = client.put("/api/chat/rules", json={"global_rules": rule_text, "personas": []})
    assert r_put.status_code == 200

    r_audit = client.get(
        "/api/chat/rules/audit",
        params={"agent_mode": "plan", "tools_enabled": "true", "auto_approve": "false"},
    )
    assert r_audit.status_code == 200
    snap = r_audit.json()
    assert len(snap["sources"]) == 1
    src = snap["sources"][0]
    assert src["label"] == "Global User Rules"
    assert src["scope"] == "global"
    assert src["sha256_short"] == expected_hash
    assert src["tokens"] >= 1

    guards = {g["id"]: g for g in snap["guardrails"]}
    assert guards["workspace_sandbox"]["enforced"] is True
    assert guards["plan_readonly"]["enforced"] is True
    assert guards["hitl_approvals"]["enforced"] is True
    assert guards["shell_guard"]["enforced"] is True
    assert guards["post_edit_verify"]["enforced"] is True

    # Auto-approve flips HITL Approvals off
    r_auto = client.get(
        "/api/chat/rules/audit",
        params={"agent_mode": "build", "tools_enabled": "true", "auto_approve": "true"},
    )
    assert r_auto.status_code == 200
    guards2 = {g["id"]: g for g in r_auto.json()["guardrails"]}
    assert guards2["plan_readonly"]["enforced"] is False
    assert guards2["hitl_approvals"]["enforced"] is False


def test_rules_audit_persists_in_chat_turn_and_counts_plan_blocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "AGENTS.md").write_text("Never leak secrets.", encoding="utf-8")
    monkeypatch.setattr(agent_main, "WORKSPACE_ROOT", str(ws))
    monkeypatch.setattr(agent_main, "ENABLE_TOOLS", True)
    monkeypatch.setattr(agent_main, "AGENT_TOKEN", "")
    monkeypatch.setattr(agent_main, "ROUTER_PUBLIC_KEY", None)

    turn_idx = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal turn_idx
        if request.url.path == "/v1/chat/completions":
            turn_idx += 1
            if turn_idx == 1:
                chunks = [
                    {
                        "choices": [
                            {
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "call_1",
                                            "type": "function",
                                            "function": {
                                                "name": "write_file",
                                                "arguments": json.dumps(
                                                    {"path": "x.txt", "content": "hi"}
                                                ),
                                            },
                                        }
                                    ]
                                }
                            }
                        ]
                    }
                ]
            else:
                chunks = [
                    {"choices": [{"delta": {"content": "Write was blocked in Plan Mode."}}]},
                    {
                        "choices": [],
                        "usage": {"prompt_tokens": 50, "completion_tokens": 7},
                    },
                ]
            body = b"".join(
                f"data: {json.dumps(c)}\n\n".encode() for c in chunks
            ) + b"data: [DONE]\n\n"
            return httpx.Response(
                200,
                content=body,
                headers={"content-type": "text/event-stream"},
            )
        return httpx.Response(404, json={"detail": "not found"})

    asgi_tx = httpx.ASGITransport(app=agent_main.app)
    engine_tx = httpx.MockTransport(handler)

    class _DispatchTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            port_part = f":{request.url.port}" if request.url.port is not None else ""
            if (
                f"{request.url.scheme}://{request.url.host}{port_part}" == "http://127.0.0.1:8090"
                and not request.url.path.startswith("/engine/proxy/")
            ):
                return await asgi_tx.handle_async_request(request)
            if request.url.path.startswith("/engine/proxy/"):
                rewritten = httpx.Request(
                    request.method,
                    f"http://127.0.0.1:8081{request.url.path.removeprefix('/engine/proxy')}",
                    headers=request.headers,
                    content=request.content,
                )
                return await engine_tx.handle_async_request(rewritten)
            return await engine_tx.handle_async_request(request)

    app = _build_audit_app(tmp_path, transport=_DispatchTransport())
    client = TestClient(app)

    client.put("/api/chat/rules", json={"global_rules": "Global rule X", "personas": []})
    c_res = client.post(
        "/api/chat/conversations",
        json={"title": "Audit Chat", "model": "node-a/demo-coder", "agent_mode": "plan"},
    )
    assert c_res.status_code == 200
    cid = c_res.json()["id"]

    with client.stream(
        "POST",
        f"/api/chat/conversations/{cid}/send",
        json={"content": "Try writing a file"},
    ) as resp:
        assert resp.status_code == 200
        sse_body = resp.read().decode("utf-8")

    assert '"rules_audit"' in sse_body
    msgs = client.get(f"/api/chat/conversations/{cid}/messages").json()
    final_asst = [m for m in msgs if m["role"] == "assistant"][-1]
    audit = final_asst["meta"]["rules_audit"]
    labels = {s["label"] for s in audit["sources"]}
    assert "Global User Rules" in labels
    assert "AGENTS.md" in labels
    assert audit["blocked_count"] == 1
