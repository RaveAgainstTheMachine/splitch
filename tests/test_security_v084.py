"""Independent spec-first security acceptance tests for Splitch v0.84.0."""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
import shutil
import socket
import subprocess
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.x509.oid import NameOID
from fastapi import Request
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from backend.agent import main as agent_mod
from backend.router import app as router_mod
from backend.router import auth as auth_mod
from backend.router.config import SplitchConfig
from backend.router.policy import RouteDecision
from backend.router.provision_api import JoinTokenManager
from backend.router.telemetry import ClusterState
from backend.shared.engines import install_llama_service
from backend.shared.models import NodeStatus
from backend.shared.secrets import (
    hash_secret_scrypt,
    sign_agent_request_ed25519,
    verify_agent_request_ed25519,
)
from backend.shared.security import NonceReplayCache
from backend.shared.updater import reconcile_os_services

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_ed25519_pair() -> tuple[Ed25519PrivateKey, Any]:
    priv = Ed25519PrivateKey.generate()
    return priv, priv.public_key()


def _make_csr_pem(common_name: str = "node-test") -> str:
    priv = Ed25519PrivateKey.generate()
    csr = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)]))
        .sign(priv, None)
    )
    return csr.public_bytes(serialization.Encoding.PEM).decode("ascii")


def _unused_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _make_request_with_headers(
    headers: dict[str, str],
    *,
    method: str = "GET",
    path: str = "/api/nodes",
    client_host: str = "127.0.0.1",
) -> Request:
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in headers.items()],
        "client": (client_host, 50000),
        "server": ("127.0.0.1", 8080),
    }
    return Request(scope)


@contextmanager
def _loopback_engine_server() -> Iterator[tuple[str, list[dict[str, Any]]]]:
    """Real loopback HTTP server standing in for an external llama-server backend."""
    recorded: list[dict[str, Any]] = []

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            recorded.append({"method": "GET", "path": self.path})
            if self.path == "/v1/models":
                body = json.dumps({"object": "list", "data": [{"id": "local-model"}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            body = json.dumps({"error": "unexpected path", "path": self.path}).encode()
            self.send_response(404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or "0")
            raw = self.rfile.read(length) if length > 0 else b""
            recorded.append({"method": "POST", "path": self.path, "body": raw})
            if self.path == "/v1/chat/completions":
                payload = json.loads(raw.decode("utf-8") or "{}")
                if payload.get("stream"):
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    chunk = json.dumps(
                        {"id": "chatcmpl-1", "choices": [{"delta": {"content": "hello"}}]}
                    )
                    self.wfile.write(f"data: {chunk}\n\ndata: [DONE]\n\n".encode())
                    self.wfile.flush()
                    return
                body = json.dumps(
                    {
                        "id": "chatcmpl-1",
                        "choices": [{"message": {"role": "assistant", "content": "pong"}}],
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    port = _unused_port()
    server = ThreadingHTTPServer(("127.0.0.1", port), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}", recorded
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3.0)


def _node_status(
    node_id: str,
    *,
    agent_url: str = "http://10.0.0.10:8090",
    engine_url: str = "http://127.0.0.1:8081",
) -> NodeStatus:
    return NodeStatus(
        node_id=node_id,
        display_name=node_id,
        role="gpu",
        agent_url=agent_url,
        engine_url=engine_url,
        online=True,
    )


# ── Finding #1: Loopback llama-server & Signed Agent Engine Proxy ────────────


def test_agent_engine_proxy_requires_ed25519_when_router_key_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _priv, pub = _make_ed25519_pair()
    monkeypatch.setattr(agent_mod, "ROUTER_PUBLIC_KEY", pub)
    monkeypatch.setattr(agent_mod, "NODE_ID", "gpu-proxy-1")

    with _loopback_engine_server() as (engine_url, recorded):
        monkeypatch.setattr(agent_mod, "ENGINE_URL", engine_url)
        with TestClient(agent_mod.app) as client:
            resp = client.get("/engine/proxy/v1/models")

    assert resp.status_code == 401
    assert [r for r in recorded if r["path"] not in ("/health", "/models", "/api/tags", "/v1/models")] == []


@pytest.mark.parametrize("disallowed", ["slots/0", "props", "health/../../etc/passwd"])
def test_agent_engine_proxy_rejects_non_allowlisted_paths(
    monkeypatch: pytest.MonkeyPatch,
    disallowed: str,
) -> None:
    priv, pub = _make_ed25519_pair()
    monkeypatch.setattr(agent_mod, "ROUTER_PUBLIC_KEY", pub)
    monkeypatch.setattr(agent_mod, "NODE_ID", "gpu-proxy-1")

    with _loopback_engine_server() as (engine_url, recorded):
        monkeypatch.setattr(agent_mod, "ENGINE_URL", engine_url)
        path = f"/engine/proxy/{disallowed}"
        headers = sign_agent_request_ed25519(
            priv,
            "GET",
            path,
            target_node_id="gpu-proxy-1",
        )
        with TestClient(agent_mod.app) as client:
            resp = client.get(path, headers=headers)

    if ".." in disallowed:
        assert resp.status_code in (401, 403)
    else:
        assert resp.status_code == 403
    assert [r for r in recorded if r["path"] not in ("/health", "/models", "/api/tags", "/v1/models")] == []


def test_agent_engine_proxy_streams_sse_and_json(monkeypatch: pytest.MonkeyPatch) -> None:
    priv, pub = _make_ed25519_pair()
    monkeypatch.setattr(agent_mod, "ROUTER_PUBLIC_KEY", pub)
    monkeypatch.setattr(agent_mod, "NODE_ID", "gpu-proxy-1")

    with _loopback_engine_server() as (engine_url, recorded):
        monkeypatch.setattr(agent_mod, "ENGINE_URL", engine_url)
        with TestClient(agent_mod.app) as client:
            # Non-streaming JSON
            json_body = json.dumps(
                {"model": "local-model", "messages": [{"role": "user", "content": "ping"}]}
            ).encode()
            json_headers = sign_agent_request_ed25519(
                priv,
                "POST",
                "/engine/proxy/v1/chat/completions",
                body=json_body,
                target_node_id="gpu-proxy-1",
            )
            json_headers["Content-Type"] = "application/json"
            r_json = client.post(
                "/engine/proxy/v1/chat/completions",
                content=json_body,
                headers=json_headers,
            )
            assert r_json.status_code == 200
            assert r_json.json()["choices"][0]["message"]["content"] == "pong"

            # Streaming SSE
            sse_body = json.dumps(
                {
                    "model": "local-model",
                    "stream": True,
                    "messages": [{"role": "user", "content": "hi"}],
                }
            ).encode()
            sse_headers = sign_agent_request_ed25519(
                priv,
                "POST",
                "/engine/proxy/v1/chat/completions",
                body=sse_body,
                target_node_id="gpu-proxy-1",
            )
            sse_headers["Content-Type"] = "application/json"
            r_sse = client.post(
                "/engine/proxy/v1/chat/completions",
                content=sse_body,
                headers=sse_headers,
            )
            assert r_sse.status_code == 200
            assert "text/event-stream" in r_sse.headers.get("content-type", "")
            assert "data: [DONE]" in r_sse.text
            assert "hello" in r_sse.text

    proxied = [r for r in recorded if r["path"] == "/v1/chat/completions"]
    assert len(proxied) == 2
    assert all(item["path"] == "/v1/chat/completions" for item in proxied)


def test_cluster_state_resolve_upstream_target_routes_via_agent_engine_proxy() -> None:
    cfg = SplitchConfig()
    state = ClusterState(cfg)

    with_agent = _node_status(
        "gpu-a",
        agent_url="https://10.0.0.10:8090",
        engine_url="http://127.0.0.1:8081",
    )
    decision_agent = RouteDecision(
        node=with_agent,
        target_model="m1",
        requested_model="m1",
    )
    url, auth = state.resolve_upstream_target(decision_agent, "/v1/chat/completions")
    assert url == "https://10.0.0.10:8090/engine/proxy/v1/chat/completions"
    assert auth is not None

    direct_only = _node_status(
        "gpu-direct",
        agent_url="",
        engine_url="http://10.0.0.20:8081",
    )
    decision_direct = RouteDecision(
        node=direct_only,
        target_model="m1",
        requested_model="m1",
    )
    direct_url, direct_auth = state.resolve_upstream_target(decision_direct, "/v1/chat/completions")
    assert direct_url == "http://10.0.0.20:8081/v1/chat/completions"
    assert direct_auth is None


def test_install_llama_service_and_installers_default_to_loopback() -> None:
    sig = inspect.signature(install_llama_service)
    assert sig.parameters["host"].default == "127.0.0.1"

    cli_src = (REPO_ROOT / "backend" / "cli.py").read_text(encoding="utf-8")
    assert 'install-service' in cli_src
    # Find the install-service subparser block and confirm --host defaults to 127.0.0.1
    idx = cli_src.rfind('"install-service"')
    assert idx != -1
    snippet = cli_src[idx : idx + 1500]
    assert '"--host"' in snippet
    assert 'default="127.0.0.1"' in snippet
    assert 'default="0.0.0.0"' not in snippet

    install_sh = (REPO_ROOT / "install.sh").read_text(encoding="utf-8")
    assert "engine install-service --host 127.0.0.1" in install_sh
    assert "engine install-service --host 0.0.0.0" not in install_sh

    install_ps1 = (REPO_ROOT / "install.ps1").read_text(encoding="utf-8")
    assert "engine install-service" in install_ps1
    assert "--host 127.0.0.1" in install_ps1
    assert "--host 0.0.0.0" not in install_ps1
    assert "-Profile Private" in install_ps1
    for line in install_ps1.splitlines():
        if "New-NetFirewallRule" in line:
            assert "$EnginePort" not in line


def test_reconcile_os_services_migrates_llama_host_to_loopback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: fake_home)

    unit_path = fake_home / ".config" / "systemd" / "user" / "splitch-llama.service"
    unit_path.parent.mkdir(parents=True)
    unit_path.write_text(
        "[Service]\nExecStart=/usr/local/bin/llama-server --host 0.0.0.0 --port 8081\n",
        encoding="utf-8",
    )

    plist_path = fake_home / "Library" / "LaunchAgents" / "com.splitch.llama.plist"
    plist_path.parent.mkdir(parents=True)
    plist_path.write_text(
        "<?xml version='1.0' encoding='UTF-8'?>\n"
        "<plist version='1.0'><dict><key>ProgramArguments</key><array>"
        "<string>/usr/local/bin/llama-server</string>"
        "<string>--host</string><string>0.0.0.0</string>"
        "<string>--port</string><string>8081</string>"
        "</array></dict></plist>\n",
        encoding="utf-8",
    )

    import sys

    monkeypatch.setattr(sys, "platform", "linux")
    reconcile_os_services(data_root=tmp_path / "data")
    assert "--host 127.0.0.1" in unit_path.read_text(encoding="utf-8")
    assert "--host 0.0.0.0" not in unit_path.read_text(encoding="utf-8")

    monkeypatch.setattr(sys, "platform", "darwin")
    reconcile_os_services(data_root=tmp_path / "data")
    plist_text = plist_path.read_text(encoding="utf-8")
    assert "127.0.0.1" in plist_text
    assert "0.0.0.0" not in plist_text


# ── Finding #2: Join-Token Node Binding & CSR Anti-Spoofing ──────────────────


def test_join_token_manager_consume_token_returns_entry_with_node_hint() -> None:
    mgr = JoinTokenManager()
    minted = mgr.create(ttl_seconds=300, node_hint="laptop-1")

    consumed = mgr.consume_token(minted.secret)
    assert consumed is not None
    assert consumed.node_hint == "laptop-1"
    # Second consume must fail (single-use)
    assert mgr.consume_token(minted.secret) is None

    minted2 = mgr.create(ttl_seconds=300, node_hint="laptop-2")
    assert mgr.validate_and_consume(minted2.secret) is True
    assert mgr.validate_and_consume(minted2.secret) is False


def test_register_node_join_token_binding_and_anti_spoofing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(router_mod, "API_KEY", "admin-secret-key-v084")
    monkeypatch.setattr(router_mod, "API_KEY_HASH", "")

    orig_pub_url = router_mod.config.router.public_url
    orig_data_dir = router_mod.cluster.data_dir
    orig_nodes = dict(router_mod.cluster.nodes)
    orig_overridden = set(router_mod.cluster._overridden_node_ids)
    router_mod.config.router.public_url = "https://router.example.test:8080"
    router_mod.cluster.data_dir = tmp_path
    router_mod.cluster.nodes.clear()
    router_mod.cluster.nodes["gpu1"] = NodeStatus(
        node_id="gpu1",
        display_name="GPU 1",
        role="gpu",
        agent_url="https://10.0.0.50:8090",
        engine_url="http://127.0.0.1:8081",
    )
    router_mod.join_tokens._tokens.clear()

    csr_pem = _make_csr_pem("node-spoof")
    try:
        with TestClient(router_mod.app, base_url="http://127.0.0.1:8080") as client:
            # 1. Token with node_hint="new-laptop" trying to register id="gpu1" -> 403, no cert
            tok_hint = router_mod.join_tokens.create(ttl_seconds=300, node_hint="new-laptop")
            r1 = client.post(
                "/api/nodes",
                headers={"X-Splitch-Join-Token": tok_hint.secret},
                json={
                    "id": "gpu1",
                    "display_name": "Spoof",
                    "agent_url": "https://10.0.0.77:8090",
                    "engine_url": "http://127.0.0.1:8081",
                    "csr_pem": csr_pem,
                },
            )
            assert r1.status_code == 403
            assert "agent_cert_pem" not in r1.text or r1.json().get("agent_cert_pem") is None

            # 2. Token with no node_hint trying to overwrite existing node_id "gpu1" -> 409, no cert
            tok_overwrite = router_mod.join_tokens.create(ttl_seconds=300, node_hint="")
            r2 = client.post(
                "/api/nodes",
                headers={"X-Splitch-Join-Token": tok_overwrite.secret},
                json={
                    "id": "gpu1",
                    "display_name": "Overwrite",
                    "agent_url": "https://10.0.0.78:8090",
                    "engine_url": "http://127.0.0.1:8081",
                    "csr_pem": csr_pem,
                },
            )
            assert r2.status_code == 409
            assert "agent_cert_pem" not in r2.text or r2.json().get("agent_cert_pem") is None

            # 3. Token claiming agent_url whose host/IP collides with existing node gpu1 -> 409
            tok_collide = router_mod.join_tokens.create(ttl_seconds=300, node_hint="new-node-1")
            r3 = client.post(
                "/api/nodes",
                headers={"X-Splitch-Join-Token": tok_collide.secret},
                json={
                    "id": "new-node-1",
                    "display_name": "Collider",
                    "agent_url": "https://10.0.0.50:9099",
                    "engine_url": "http://127.0.0.1:8081",
                    "csr_pem": csr_pem,
                },
            )
            assert r3.status_code == 409
            assert "agent_cert_pem" not in r3.text or r3.json().get("agent_cert_pem") is None

            # 4. Token claiming router's own loopback / public_url host -> 403
            for bad_agent_url in ("http://127.0.0.1:8090", "https://router.example.test:8090"):
                tok_self = router_mod.join_tokens.create(ttl_seconds=300, node_hint="new-node-2")
                r4 = client.post(
                    "/api/nodes",
                    headers={"X-Splitch-Join-Token": tok_self.secret},
                    json={
                        "id": "new-node-2",
                        "display_name": "SelfRef",
                        "agent_url": bad_agent_url,
                        "engine_url": "http://127.0.0.1:8081",
                        "csr_pem": csr_pem,
                    },
                )
                assert r4.status_code == 403
                assert "agent_cert_pem" not in r4.text or r4.json().get("agent_cert_pem") is None

            # 5. Admin Bearer auth CAN still update/re-register an existing node ID -> 200
            r5 = client.post(
                "/api/nodes",
                headers={"Authorization": "Bearer admin-secret-key-v084"},
                json={
                    "id": "gpu1",
                    "display_name": "GPU 1 Updated",
                    "agent_url": "https://10.0.0.50:8090",
                    "engine_url": "http://127.0.0.1:8081",
                },
            )
            assert r5.status_code == 200
            assert r5.json()["node_id"] == "gpu1"
    finally:
        router_mod.config.router.public_url = orig_pub_url
        router_mod.cluster.data_dir = orig_data_dir
        router_mod.cluster.nodes.clear()
        router_mod.cluster.nodes.update(orig_nodes)
        router_mod.cluster._overridden_node_ids.clear()
        router_mod.cluster._overridden_node_ids.update(orig_overridden)
        router_mod.join_tokens._tokens.clear()


# ── Finding #3: Ed25519 req3: Node + Query Binding & Legacy Removal ──────────


def test_ed25519_req3_signing_and_verification() -> None:
    priv, pub = _make_ed25519_pair()
    now = int(time.time())
    body = b'{"ok":true}'

    # Auto-generates nonce and sets X-Splitch-Auth-Node when target_node_id is set
    hdrs = sign_agent_request_ed25519(
        priv,
        "POST",
        "/files/read",
        timestamp=now,
        body=body,
        target_node_id="node-a",
        query="path=README.md",
    )
    assert hdrs.get("X-Splitch-Auth-Nonce")
    assert hdrs.get("X-Splitch-Auth-Body-Sha256")
    assert hdrs.get("X-Splitch-Auth-Node") == "node-a"

    # Rejects legacy req: signature even if cryptographically valid
    legacy_msg = f"req:{now}:GET:/metrics".encode()
    legacy_sig = base64.urlsafe_b64encode(priv.sign(legacy_msg)).decode("ascii").rstrip("=")
    assert (
        verify_agent_request_ed25519(
            pub,
            str(now),
            f"ed25519:{legacy_sig}",
            "GET",
            "/metrics",
            now_ts=now,
        )
        is False
    )

    # Rejects missing nonce_header or missing body_sha256_header
    assert (
        verify_agent_request_ed25519(
            pub,
            hdrs["X-Splitch-Auth-Ts"],
            hdrs["X-Splitch-Auth-Sig"],
            "POST",
            "/files/read",
            nonce_header="",
            body=body,
            body_sha256_header=hdrs["X-Splitch-Auth-Body-Sha256"],
            expected_node_id="node-a",
            query="path=README.md",
            node_header="node-a",
            now_ts=now,
        )
        is False
    )
    assert (
        verify_agent_request_ed25519(
            pub,
            hdrs["X-Splitch-Auth-Ts"],
            hdrs["X-Splitch-Auth-Sig"],
            "POST",
            "/files/read",
            nonce_header=hdrs["X-Splitch-Auth-Nonce"],
            body=body,
            body_sha256_header="",
            expected_node_id="node-a",
            query="path=README.md",
            node_header="node-a",
            now_ts=now,
        )
        is False
    )

    # Rejects wrong expected_node_id
    assert (
        verify_agent_request_ed25519(
            pub,
            hdrs["X-Splitch-Auth-Ts"],
            hdrs["X-Splitch-Auth-Sig"],
            "POST",
            "/files/read",
            nonce_header=hdrs["X-Splitch-Auth-Nonce"],
            body=body,
            body_sha256_header=hdrs["X-Splitch-Auth-Body-Sha256"],
            expected_node_id="node-b",
            query="path=README.md",
            node_header="node-a",
            now_ts=now,
        )
        is False
    )

    # Rejects mutated query string
    assert (
        verify_agent_request_ed25519(
            pub,
            hdrs["X-Splitch-Auth-Ts"],
            hdrs["X-Splitch-Auth-Sig"],
            "POST",
            "/files/read",
            nonce_header=hdrs["X-Splitch-Auth-Nonce"],
            body=body,
            body_sha256_header=hdrs["X-Splitch-Auth-Body-Sha256"],
            expected_node_id="node-a",
            query="path=.env",
            node_header="node-a",
            now_ts=now,
        )
        is False
    )

    # Accepts valid req3: signature once and rejects replay on second call
    replay_cache = NonceReplayCache()
    assert (
        verify_agent_request_ed25519(
            pub,
            hdrs["X-Splitch-Auth-Ts"],
            hdrs["X-Splitch-Auth-Sig"],
            "POST",
            "/files/read",
            nonce_header=hdrs["X-Splitch-Auth-Nonce"],
            body=body,
            body_sha256_header=hdrs["X-Splitch-Auth-Body-Sha256"],
            expected_node_id="node-a",
            query="path=README.md",
            node_header="node-a",
            now_ts=now,
            replay_cache=replay_cache,
        )
        is True
    )
    assert (
        verify_agent_request_ed25519(
            pub,
            hdrs["X-Splitch-Auth-Ts"],
            hdrs["X-Splitch-Auth-Sig"],
            "POST",
            "/files/read",
            nonce_header=hdrs["X-Splitch-Auth-Nonce"],
            body=body,
            body_sha256_header=hdrs["X-Splitch-Auth-Body-Sha256"],
            expected_node_id="node-a",
            query="path=README.md",
            node_header="node-a",
            now_ts=now,
            replay_cache=replay_cache,
        )
        is False
    )


def test_agent_rejects_request_signed_for_other_node(monkeypatch: pytest.MonkeyPatch) -> None:
    priv, pub = _make_ed25519_pair()
    monkeypatch.setattr(agent_mod, "ROUTER_PUBLIC_KEY", pub)
    monkeypatch.setattr(agent_mod, "NODE_ID", "node-b")

    hdrs = sign_agent_request_ed25519(
        priv,
        "GET",
        "/metrics",
        target_node_id="node-a",
    )
    with TestClient(agent_mod.app) as client:
        resp = client.get("/metrics", headers=hdrs)

    assert resp.status_code == 401


# ── Finding #4: Fast sha256$ Router Keys, Off-Loop scrypt$, & Bearer RL ─────


def test_rotate_router_api_key_persists_sha256_hash(tmp_path: Path) -> None:
    raw_key, key_hash = auth_mod.rotate_router_api_key(tmp_path)
    assert raw_key.startswith("sp_")
    assert key_hash.startswith("sha256$")
    assert not key_hash.startswith("scrypt$")
    stored_hash = (tmp_path / "router_api_key.hash").read_text(encoding="utf-8").strip()
    assert stored_hash == key_hash


def test_resolve_auth_method_async_matches_sync_and_verifies_scrypt() -> None:
    secret = "super-secret-scrypt-key-123"
    scrypt_hash = hash_secret_scrypt(secret)

    req_ok = _make_request_with_headers({"Authorization": f"Bearer {secret}"})
    req_bad = _make_request_with_headers({"Authorization": "Bearer wrong-key"})
    req_none = _make_request_with_headers({})

    assert asyncio.run(
        auth_mod.resolve_auth_method_async(req_ok, api_key="", api_key_hash=scrypt_hash)
    ) == "header"
    assert asyncio.run(
        auth_mod.resolve_auth_method_async(req_bad, api_key="", api_key_hash=scrypt_hash)
    ) == "none"
    assert asyncio.run(
        auth_mod.resolve_auth_method_async(req_none, api_key="", api_key_hash=scrypt_hash)
    ) == "none"
    assert asyncio.run(
        auth_mod.resolve_auth_method_async(req_none, api_key="", api_key_hash="")
    ) == "open"


def test_bearer_auth_rate_limits_repeated_invalid_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(router_mod, "API_KEY", "valid-bearer-secret-v084")
    monkeypatch.setattr(router_mod, "API_KEY_HASH", "")
    orig_max = router_mod.config.security.login_max_attempts
    router_mod.config.security.login_max_attempts = 3
    router_mod._LOGIN_FAILURES.clear()

    statuses: list[int] = []
    retry_after = ""
    try:
        with TestClient(router_mod.app, base_url="http://127.0.0.1:8080") as client:
            for _ in range(6):
                r = client.get(
                    "/api/nodes",
                    headers={"Authorization": "Bearer bad-key-attempt"},
                )
                statuses.append(r.status_code)
                if r.status_code == 429:
                    retry_after = r.headers.get("retry-after", "")
                    break
    finally:
        router_mod.config.security.login_max_attempts = orig_max
        router_mod._LOGIN_FAILURES.clear()

    assert 429 in statuses, f"Expected 429 after repeated invalid Bearer auth, got {statuses}"
    assert retry_after != ""


# ── Finding #5: Remove WebSocket ?token= Query Auth ──────────────────────────


def test_ws_status_rejects_query_token_and_allows_single_use_ticket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(router_mod, "API_KEY", "ws-secret-key-v084")
    monkeypatch.setattr(router_mod, "API_KEY_HASH", "")

    with TestClient(router_mod.app, base_url="http://127.0.0.1:8080") as client:
        # Query ?token=<valid_api_key> must be rejected
        with (
            pytest.raises(WebSocketDisconnect) as exc_info,
            client.websocket_connect("/ws/status?token=ws-secret-key-v084"),
        ):
            pass
        assert exc_info.value.code == 1008

        # Mint a single-use ws-ticket via authenticated POST
        r_ticket = client.post(
            "/api/auth/ws-ticket",
            headers={"Authorization": "Bearer ws-secret-key-v084"},
        )
        assert r_ticket.status_code == 200
        ticket = r_ticket.json()["ticket"]
        assert ticket.startswith("wst_")

        # First connection succeeds
        with client.websocket_connect(f"/ws/status?ticket={ticket}") as ws:
            msg = ws.receive_json()
            assert isinstance(msg, dict)

        # Replay of the same ticket fails
        with (
            pytest.raises(WebSocketDisconnect) as replay_exc,
            client.websocket_connect(f"/ws/status?ticket={ticket}"),
        ):
            pass
        assert replay_exc.value.code == 1008


# ── Finding #6: Release Gate Script Hardening ────────────────────────────────


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )


def _init_temp_gate_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "scripts").mkdir(parents=True)
    shutil.copy2(REPO_ROOT / "scripts" / "check-release-gate.sh", repo / "scripts" / "check-release-gate.sh")
    (repo / "README.md").write_text("init\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "chore: initial commit")
    _git(repo, "checkout", "-b", "dev")
    return repo


def _run_gate(repo: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["sh", "scripts/check-release-gate.sh", "main"],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    "rel_path",
    [
        "backend/router/auth.py",
        "backend/shared/tls.py",
        "backend/agent/tools.py",
    ],
)
def test_release_gate_blocks_new_sensitive_paths_without_review(
    tmp_path: Path,
    rel_path: str,
) -> None:
    repo = _init_temp_gate_repo(tmp_path)
    target = repo / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("# modified\n", encoding="utf-8")
    _git(repo, "add", rel_path)
    _git(repo, "commit", "-m", f"fix: touch {rel_path}")

    proc = _run_gate(repo)
    assert proc.returncode != 0, f"Expected gate to block {rel_path}, got exit 0: {proc.stdout}"


def test_release_gate_rejects_stale_reviewed_by_and_accepts_latest(tmp_path: Path) -> None:
    repo = _init_temp_gate_repo(tmp_path)
    auth_file = repo / "backend" / "router" / "auth.py"
    auth_file.parent.mkdir(parents=True, exist_ok=True)

    # Earlier sensitive commit WITH Reviewed-By
    auth_file.write_text("# v1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "fix: auth v1\n\nReviewed-By: Reviewer")

    # Newer sensitive commit WITHOUT Reviewed-By -> must fail
    auth_file.write_text("# v2\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "fix: auth v2 unreviewed")
    proc_stale = _run_gate(repo)
    assert proc_stale.returncode != 0

    # Record Reviewed-By on a follow-up commit after latest sensitive commit -> must pass
    _git(repo, "commit", "--allow-empty", "-m", "chore: record review\n\nReviewed-By: Reviewer")
    proc_ok = _run_gate(repo)
    assert proc_ok.returncode == 0, f"Expected gate to pass, stderr={proc_ok.stderr}"
