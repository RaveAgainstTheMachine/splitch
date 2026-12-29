"""Zero-mock tests for Splitch P4.2 — Cross-Model Second Opinion, Disagreement Synthesis & Executable Verification."""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.agent import main as agent_main
from backend.agent import tools as agent_tools
from backend.router.chat_context import compute_static_prefix_hash
from backend.router.config import SplitchConfig
from backend.router.review_api import (
    _build_reviewer_system_prompt,
    build_review_router,
    compute_family_consensus,
    detect_security_triggers,
    infer_model_family,
    parse_verdict_from_text,
)
from backend.router.telemetry import ClusterState
from backend.router.trace_store import TraceStore
from backend.shared.models import (
    LoadedModel,
    NodeStatus,
    NodeTelemetry,
    ReviewerResponseItem,
)
from backend.shared.secrets import SecretVault


def _start_review_loopback(
    model_replies: dict[str, str],
    *,
    kv_restore_ok: bool = True,
) -> tuple[str, ThreadingHTTPServer, list[dict[str, Any]]]:
    """Real loopback HTTP server simulating external OpenAI /v1/chat/completions & /kv/restore."""
    calls: list[dict[str, Any]] = []

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, code: int, payload: Any) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            calls.append(
                {
                    "path": self.path,
                    "auth": self.headers.get("Authorization", ""),
                    "body": body,
                }
            )
            if self.path.endswith("/chat/completions"):
                model = str(body.get("model") or "")
                reply = model_replies.get(model, "Looks fine.\nVERDICT: approve")
                self._send_json(
                    200,
                    {
                        "id": "chatcmpl-test",
                        "choices": [{"message": {"role": "assistant", "content": reply}}],
                        "usage": {"prompt_tokens": 64, "completion_tokens": 32},
                    },
                )
                return
            if self.path == "/kv/restore":
                self._send_json(
                    200,
                    {"ok": kv_restore_ok, "n_tokens": 512, "elapsed_ms": 12.0},
                )
                return
            self._send_json(404, {"detail": "not found"})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{port}", srv, calls


def _make_node(
    node_id: str,
    *,
    base_url: str,
    models: list[LoadedModel],
    kv_cache_keys: list[str] | None = None,
    tools_enabled: bool = True,
    cmd_sandbox: str = "bwrap",
) -> NodeStatus:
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
            tools_enabled=tools_enabled,
            cmd_sandbox=cmd_sandbox,
            models=models,
            kv_cache_keys=kv_cache_keys or [],
        ),
    )


def test_family_classifier_security_triggers_and_verdict_parsing() -> None:
    assert infer_model_family("Qwen3.5-27B-Q4_K_M") == "qwen"
    assert infer_model_family("Meta-Llama-3.3-70B") == "llama"
    assert infer_model_family("gemma-3-27b-it") == "gemma"
    assert infer_model_family("DeepSeek-R1-Distill-32B") == "deepseek"
    assert infer_model_family("claude-sonnet-4") == "claude"
    assert infer_model_family("gpt-4o-mini") == "gpt"
    assert infer_model_family("custom-unknown-7b") == "other"

    triggers = detect_security_triggers("diff --git a/backend/router/auth.py b/install.sh win_sandbox")
    assert "auth" in triggers
    assert "installer" in triggers
    assert "sandbox" in triggers

    assert parse_verdict_from_text("Looks safe.\nVERDICT: approve") == "approve"
    assert parse_verdict_from_text("Minor issue.\n**VERDICT:** caution") == "caution"
    assert parse_verdict_from_text("Critical bug.\nVERDICT: block") == "block"
    assert parse_verdict_from_text("No verdict line here") == "unknown"


def test_same_family_downweighting_in_consensus() -> None:
    # 2 Qwen models approve (combined family weight = 1.0), 1 Llama model blocks (weight = 1.0)
    # Block ties approve -> block wins (same-family models cannot outvote an independent family 2-to-1)
    items = [
        ReviewerResponseItem(
            reviewer_id="r1",
            requested_model="Qwen3-8B",
            resolved_model="Qwen3-8B",
            node_id="pc",
            family="qwen",
            ok=True,
            verdict="approve",
        ),
        ReviewerResponseItem(
            reviewer_id="r2",
            requested_model="Qwen3-32B",
            resolved_model="Qwen3-32B",
            node_id="pc",
            family="qwen",
            ok=True,
            verdict="approve",
        ),
        ReviewerResponseItem(
            reviewer_id="r3",
            requested_model="Llama-3.3-70B",
            resolved_model="Llama-3.3-70B",
            node_id="mac",
            family="llama",
            ok=True,
            verdict="block",
        ),
    ]
    fams, same_warn, weight, consensus, disagreements = compute_family_consensus(items)
    assert fams == ["qwen", "llama"]
    assert same_warn is False
    assert weight == round(2 / 3, 2)
    assert consensus == "block"
    assert len(disagreements) == 3

    # Only same-family reviewers triggers same_family_warning
    same_items = items[:2]
    fams2, same_warn2, weight2, consensus2, dis2 = compute_family_consensus(same_items)
    assert fams2 == ["qwen"]
    assert same_warn2 is True
    assert weight2 == 0.5
    assert consensus2 == "approve"
    assert any("same-family" in d.lower() for d in dis2)


def _make_hybrid_client(agent_origin: str) -> httpx.AsyncClient:
    """Route `agent_origin` to the real `backend.agent.main:app`; send external URLs over real HTTP."""
    asgi_tx = httpx.ASGITransport(app=agent_main.app)
    http_tx = httpx.AsyncHTTPTransport()

    class _DispatchTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            port_part = f":{request.url.port}" if request.url.port is not None else ""
            if f"{request.url.scheme}://{request.url.host}{port_part}" == agent_origin:
                return await asgi_tx.handle_async_request(request)
            return await http_tx.handle_async_request(request)

        async def aclose(self) -> None:
            await http_tx.aclose()

    return httpx.AsyncClient(transport=_DispatchTransport())


def _real_sandbox_or_skip() -> str:
    mode = agent_tools.detect_effective_sandbox()
    if mode not in ("bwrap", "seatbelt", "appcontainer", "wsl-bwrap"):
        pytest.skip(f"No OS command sandbox available in this environment (got {mode!r})")
    return mode


def test_second_opinion_n_family_verify_outranks_consensus_and_trace_provenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = _real_sandbox_or_skip()
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setattr(agent_main, "WORKSPACE_ROOT", str(ws))
    monkeypatch.setattr(agent_main, "ENABLE_TOOLS", True)
    monkeypatch.setattr(agent_main, "AGENT_TOKEN", "rev-tok-1")
    monkeypatch.setattr(agent_main, "ROUTER_PUBLIC_KEY", None)

    replies = {
        "Qwen3-27B": "Looks reasonable.\nVERDICT: approve",
        "Llama-3.3-8B": "Looks good to me.\nVERDICT: approve",
        "Gemma-3-12B": "Wait, check edge case.\nVERDICT: caution",
    }
    base_url, srv, _calls = _start_review_loopback(replies)
    monkeypatch.setattr(agent_main, "ENGINE_URL", base_url)
    try:
        cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
        cluster.agent_token = "rev-tok-1"
        cluster.trace_store = TraceStore(tmp_path / "traces.db")
        cluster._proxy_client = _make_hybrid_client("http://127.0.0.1:8090")
        node = _make_node(
            "pc",
            base_url=base_url,
            models=[
                LoadedModel(id="Qwen3-27B", status="loaded"),
                LoadedModel(id="Llama-3.3-8B", status="loaded"),
                LoadedModel(id="Gemma-3-12B", status="loaded"),
            ],
            cmd_sandbox=sandbox,
        )
        node.agent_url = "http://127.0.0.1:8090"
        assert node.telemetry is not None
        node.telemetry.node_id = agent_main.NODE_ID
        cluster.nodes["pc"] = node

        app = FastAPI()
        app.include_router(build_review_router(cluster))
        client = TestClient(app)

        # Candidates endpoint prioritizes distinct families
        cand = client.get("/api/review/candidates").json()
        assert len(cand["candidates"]) == 3
        assert len(cand["recommended"]) == 3

        # Run 3-family review + real failing sandboxed verification probe -> execution outranks consensus
        r = client.post(
            "/api/review/run",
            json={
                "prompt": "Review backend/router/auth.py CSRF check",
                "models": ["Qwen3-27B", "Llama-3.3-8B", "Gemma-3-12B"],
                "mode": "security_review",
                "verify_command": "exit 1",
                "exec_node": "pc",
                "synthesize": True,
            },
        )
        assert r.status_code == 200
        body = r.json()
        assert body["security_sensitive_detected"] is True
        assert "auth" in body["security_triggers"]
        assert set(body["distinct_families"]) == {"qwen", "llama", "gemma"}
        assert body["same_family_warning"] is False
        assert body["consensus_verdict"] == "approve"
        assert body["verification"]["ran"] is True
        assert body["verification"]["exit_code"] == 1
        assert body["outranked_by_verification"] is True
        assert body["overall_verdict"] == "block"
        assert body["synthesis_summary"]

        # Provenance persisted in TraceStore & returned by /api/review/history
        hist = client.get("/api/review/history").json()
        assert len(hist) == 1
        assert hist[0]["id"] == body["id"]
        assert hist[0]["overall_verdict"] == "block"
    finally:
        srv.shutdown()
        srv.server_close()


def test_second_opinion_external_upstream_vault_key_and_kv_prefix_reuse(
    tmp_path: Path,
) -> None:
    shared_prefix = "Repo rules: never use eval()."
    sys_prompt = _build_reviewer_system_prompt("compare", shared_prefix)
    pfx_hash, _ = compute_static_prefix_hash(sys_prompt, [])
    pfx_key = f"pfx_Qwen3-27B_{pfx_hash}"

    replies = {
        "Qwen3-27B": "Local review OK.\nVERDICT: approve",
        "gpt-4o": "External review caution.\nVERDICT: caution",
    }
    base_url, srv, calls = _start_review_loopback(replies, kv_restore_ok=True)
    try:
        cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
        cluster._proxy_client = httpx.AsyncClient()
        vault = SecretVault(tmp_path / "vault.enc")
        vault.set("TEST_EXT_KEY", "sk-test-secret-12345", allowed_hosts=[base_url])
        cluster.vault = vault
        cluster.nodes["pc"] = _make_node(
            "pc",
            base_url=base_url,
            models=[LoadedModel(id="Qwen3-27B", status="loaded")],
            kv_cache_keys=[pfx_key],
            cmd_sandbox="host",  # unsandboxed -> verify probe must refuse fail-closed
        )

        app = FastAPI()
        app.include_router(build_review_router(cluster))
        client = TestClient(app)

        r = client.post(
            "/api/review/run",
            json={
                "prompt": "Check this helper",
                "models": ["Qwen3-27B"],
                "shared_prefix": shared_prefix,
                "verify_command": "echo hi",
                "exec_node": "pc",
                "external_upstreams": [
                    {
                        "label": "CloudTest",
                        "base_url": base_url,
                        "model": "gpt-4o",
                        "vault_secret_name": "TEST_EXT_KEY",
                    }
                ],
                "synthesize": False,
            },
        )
        assert r.status_code == 200
        body = r.json()
        assert body["has_external_reviewers"] is True
        assert body["verification"]["ran"] is False
        assert "Refused verification probe" in body["verification"]["detail"]
        assert body["outranked_by_verification"] is False

        by_id = {x["resolved_model"]: x for x in body["reviewers"]}
        assert by_id["Qwen3-27B"]["kv_prefix_hit"] is True
        assert by_id["Qwen3-27B"]["leaves_machine"] is False
        assert by_id["gpt-4o"]["leaves_machine"] is True
        assert by_id["gpt-4o"]["family"] == "gpt"
        assert by_id["gpt-4o"]["verdict"] == "caution"

        # Verify vault Bearer key was sent to external endpoint and never leaked in response
        ext_calls = [c for c in calls if c["body"].get("model") == "gpt-4o"]
        assert len(ext_calls) == 1
        assert ext_calls[0]["auth"] == "Bearer sk-test-secret-12345"
        assert "sk-test-secret-12345" not in json.dumps(body)
    finally:
        srv.shutdown()
        srv.server_close()


def test_external_upstream_disallowed_url_scheme_fails_cleanly(tmp_path: Path) -> None:
    cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
    cluster._proxy_client = httpx.AsyncClient()

    app = FastAPI()
    app.include_router(build_review_router(cluster))
    client = TestClient(app)

    r = client.post(
        "/api/review/run",
        json={
            "prompt": "Check this snippet",
            "external_upstreams": [
                {
                    "label": "LocalFile",
                    "base_url": "file:///etc/passwd",
                    "model": "gpt-4o",
                },
                {
                    "label": "FtpHost",
                    "base_url": "ftp://example.com/v1",
                    "model": "claude-sonnet-4",
                },
            ],
            "synthesize": False,
        },
    )
    assert r.status_code == 200
    body = r.json()
    assert body["has_external_reviewers"] is True
    assert len(body["reviewers"]) == 2
    for rev in body["reviewers"]:
        assert rev["ok"] is False
        assert rev["leaves_machine"] is True
        assert "http://" in (rev["error"] or "")
    assert body["consensus_verdict"] == "unknown"
    assert body["overall_verdict"] == "unknown"


def test_external_upstream_missing_vault_secret_fails_cleanly(tmp_path: Path) -> None:
    base_url, srv, calls = _start_review_loopback({"gpt-4o": "VERDICT: approve"})
    try:
        cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
        cluster._proxy_client = httpx.AsyncClient()
        cluster.vault = SecretVault(tmp_path / "vault.enc")

        app = FastAPI()
        app.include_router(build_review_router(cluster))
        client = TestClient(app)

        # Case 1: Vault initialized, but referenced secret name does not exist
        r1 = client.post(
            "/api/review/run",
            json={
                "prompt": "Review config",
                "external_upstreams": [
                    {
                        "label": "MissingSecret",
                        "base_url": base_url,
                        "model": "gpt-4o",
                        "vault_secret_name": "MISSING_API_KEY",
                    }
                ],
                "synthesize": False,
            },
        )
        assert r1.status_code == 200
        b1 = r1.json()
        assert len(b1["reviewers"]) == 1
        assert b1["reviewers"][0]["ok"] is False
        assert b1["reviewers"][0]["leaves_machine"] is True
        assert "MISSING_API_KEY" in (b1["reviewers"][0]["error"] or "")
        assert "not found" in (b1["reviewers"][0]["error"] or "").lower()

        # Case 2: Vault is None on cluster
        cluster.vault = None
        r2 = client.post(
            "/api/review/run",
            json={
                "prompt": "Review config",
                "external_upstreams": [
                    {
                        "label": "NoVault",
                        "base_url": base_url,
                        "model": "gpt-4o",
                        "vault_secret_name": "ANY_KEY",
                    }
                ],
                "synthesize": False,
            },
        )
        assert r2.status_code == 200
        b2 = r2.json()
        assert b2["reviewers"][0]["ok"] is False
        assert b2["reviewers"][0]["leaves_machine"] is True
        assert "ANY_KEY" in (b2["reviewers"][0]["error"] or "")

        # Neither attempt should have hit the external HTTP endpoint
        assert calls == []
    finally:
        srv.shutdown()
        srv.server_close()


def test_run_no_online_nodes_and_no_external_upstreams_returns_503(tmp_path: Path) -> None:
    cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
    cluster._proxy_client = httpx.AsyncClient()

    app = FastAPI()
    app.include_router(build_review_router(cluster))
    client = TestClient(app)

    # Empty cluster
    r1 = client.post("/api/review/run", json={"prompt": "Review something"})
    assert r1.status_code == 503

    # Cluster with only an offline node
    offline = _make_node(
        "offline-pc",
        base_url="http://127.0.0.1:9",
        models=[LoadedModel(id="Qwen3-27B", status="loaded")],
    )
    offline.online = False
    cluster.nodes["offline-pc"] = offline

    r2 = client.post("/api/review/run", json={"prompt": "Review something"})
    assert r2.status_code == 503


def test_verification_probe_tools_disabled_and_unknown_sandbox_refuse_fail_closed(
    tmp_path: Path,
) -> None:
    base_url, srv, calls = _start_review_loopback({"Qwen3-27B": "Looks good.\nVERDICT: approve"})
    try:
        cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
        cluster._proxy_client = httpx.AsyncClient()
        cluster.nodes["pc"] = _make_node(
            "pc",
            base_url=base_url,
            models=[LoadedModel(id="Qwen3-27B", status="loaded")],
            tools_enabled=False,
            cmd_sandbox="bwrap",
        )

        app = FastAPI()
        app.include_router(build_review_router(cluster))
        client = TestClient(app)

        r1 = client.post(
            "/api/review/run",
            json={
                "prompt": "Check this helper",
                "models": ["Qwen3-27B"],
                "verify_command": "pytest -q",
                "exec_node": "pc",
                "synthesize": False,
            },
        )
        assert r1.status_code == 200
        b1 = r1.json()
        assert b1["verification"]["ran"] is False
        assert b1["verification"]["ok"] is False
        assert "disabled" in b1["verification"]["detail"].lower()
        assert b1["outranked_by_verification"] is False
        assert b1["overall_verdict"] == "approve"

        # Now enable tools, but set sandbox to unknown -> must still refuse fail-closed
        assert cluster.nodes["pc"].telemetry is not None
        cluster.nodes["pc"].telemetry.tools_enabled = True
        cluster.nodes["pc"].telemetry.cmd_sandbox = "unknown"

        r2 = client.post(
            "/api/review/run",
            json={
                "prompt": "Check this helper",
                "models": ["Qwen3-27B"],
                "verify_command": "pytest -q",
                "exec_node": "pc",
                "synthesize": False,
            },
        )
        assert r2.status_code == 200
        b2 = r2.json()
        assert b2["verification"]["ran"] is False
        assert b2["verification"]["ok"] is False
        assert "refused verification probe" in b2["verification"]["detail"].lower()
        assert b2["outranked_by_verification"] is False

        # Ensure /tools/execute and /workspace/run_command were never called
        probe_calls = [c for c in calls if c["path"] in ("/workspace/run_command", "/tools/execute")]
        assert probe_calls == []
    finally:
        srv.shutdown()
        srv.server_close()


def test_verification_probe_exit_zero_overrides_unanimous_block_consensus(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = _real_sandbox_or_skip()
    ws = tmp_path / "ws_ok"
    ws.mkdir()
    monkeypatch.setattr(agent_main, "WORKSPACE_ROOT", str(ws))
    monkeypatch.setattr(agent_main, "ENABLE_TOOLS", True)
    monkeypatch.setattr(agent_main, "AGENT_TOKEN", "rev-tok-2")
    monkeypatch.setattr(agent_main, "ROUTER_PUBLIC_KEY", None)

    replies = {
        "Qwen3-27B": "Potential race condition.\nVERDICT: block",
        "Llama-3.3-8B": "Likely unsafe.\nVERDICT: block",
    }
    base_url, srv, calls = _start_review_loopback(replies)
    monkeypatch.setattr(agent_main, "ENGINE_URL", base_url)
    try:
        cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
        cluster.agent_token = "rev-tok-2"
        cluster._proxy_client = _make_hybrid_client("http://127.0.0.1:8090")
        node = _make_node(
            "pc",
            base_url=base_url,
            models=[
                LoadedModel(id="Qwen3-27B", status="loaded"),
                LoadedModel(id="Llama-3.3-8B", status="loaded"),
            ],
            tools_enabled=True,
            cmd_sandbox=sandbox,
        )
        node.agent_url = "http://127.0.0.1:8090"
        assert node.telemetry is not None
        node.telemetry.node_id = agent_main.NODE_ID
        cluster.nodes["pc"] = node

        app = FastAPI()
        app.include_router(build_review_router(cluster))
        client = TestClient(app)

        r = client.post(
            "/api/review/run",
            json={
                "prompt": "Review lock handling",
                "models": ["Qwen3-27B", "Llama-3.3-8B"],
                "verify_command": "echo verified_ok",
                "exec_node": "pc",
                "synthesize": False,
            },
        )
        assert r.status_code == 200
        body = r.json()
        assert set(body["distinct_families"]) == {"qwen", "llama"}
        assert body["consensus_verdict"] == "block"
        assert body["verification"]["ran"] is True
        assert body["verification"]["ok"] is True
        assert body["verification"]["exit_code"] == 0
        assert "verified_ok" in body["verification"]["stdout_excerpt"]
        assert body["outranked_by_verification"] is False
        assert body["overall_verdict"] == "block"
        assert any("cannot override" in d.lower() for d in body["disagreements"])
        assert not any(c["path"] == "/workspace/run_command" for c in calls)
    finally:
        srv.shutdown()
        srv.server_close()


def test_review_history_none_trace_store_and_limit_parameter(tmp_path: Path) -> None:
    cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
    cluster.trace_store = None

    app = FastAPI()
    app.include_router(build_review_router(cluster))
    client = TestClient(app)

    # trace_store is None -> returns empty list
    r_empty = client.get("/api/review/history")
    assert r_empty.status_code == 200
    assert r_empty.json() == []

    # Populate TraceStore directly with 5 runs of increasing timestamps
    store = TraceStore(tmp_path / "traces.db")
    cluster.trace_store = store
    base_ts = time.time() - 100.0
    for i in range(5):
        store._append_review_run_sync(
            {
                "id": f"run-{i}",
                "timestamp": base_ts + i,
                "mode": "compare",
                "overall_verdict": "approve",
                "has_external_reviewers": False,
                "owner": "local",
            }
        )

    r_limited = client.get("/api/review/history?limit=2")
    assert r_limited.status_code == 200
    limited_items = r_limited.json()
    assert len(limited_items) == 2
    # Most recent first
    assert [x["id"] for x in limited_items] == ["run-4", "run-3"]

    r_all = client.get("/api/review/history")
    assert r_all.status_code == 200
    assert len(r_all.json()) == 5

