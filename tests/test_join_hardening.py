"""Independent spec-first acceptance & adversarial tests for Splitch v0.82.0 join hardening."""

from __future__ import annotations

import base64
import hashlib
import inspect
import json
import shutil
import socket
import ssl
import subprocess
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from fastapi.testclient import TestClient

from backend.agent import main as agent_mod
from backend.router import app as router_mod
from backend.shared.cluster_join import (
    _stop_and_disable_local_router,
    convert_standalone_to_worker,
    resolve_router_public_key,
)
from backend.shared.models import JoinTokenResponse, NodeTelemetry
from backend.shared.tls import (
    ensure_cluster_ca,
    ensure_router_cert,
    fetch_and_verify_cluster_ca,
    generate_self_signed_cert,
    get_cluster_ca_path_and_sha256,
    get_server_cert_spki_pin_b64,
)


def _unused_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _der_sha256_hex(pem_bytes: bytes) -> str:
    cert = x509.load_pem_x509_certificate(pem_bytes)
    return hashlib.sha256(cert.public_bytes(serialization.Encoding.DER)).hexdigest().lower()


@contextmanager
def _loopback_ca_and_router_server(
    *,
    cert_path: Path | None = None,
    key_path: Path | None = None,
    ca_pem_bytes: bytes | None = None,
    ca_status: int = 200,
    health_status: int = 200,
    nodes_status: int = 200,
    expected_join_token: str = "",
    router_public_key: str = "ed25519:TESTROUTERPUBKEY1234567890",
) -> Iterator[tuple[str, list[dict[str, Any]]]]:
    """Run a real loopback HTTP or HTTPS server serving /ca.crt, /health, and /api/nodes."""
    recorded: list[dict[str, Any]] = []

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            recorded.append({"method": "GET", "path": self.path})
            if self.path == "/ca.crt":
                if ca_status != 200 or ca_pem_bytes is None:
                    body = b"Not found"
                    self.send_response(ca_status if ca_status != 200 else 404)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/x-pem-file")
                self.send_header("Content-Length", str(len(ca_pem_bytes)))
                self.end_headers()
                self.wfile.write(ca_pem_bytes)
                return

            if self.path == "/health":
                body = json.dumps({"status": "ok" if health_status == 200 else "error"}).encode(
                    "utf-8"
                )
                self.send_response(health_status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or "0")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                payload = json.loads(raw.decode("utf-8"))
            except ValueError:
                payload = {}
            token = self.headers.get("X-Splitch-Join-Token", "")
            recorded.append(
                {
                    "method": "POST",
                    "path": self.path,
                    "token": token,
                    "payload": payload,
                }
            )
            if self.path != "/api/nodes":
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if expected_join_token and token != expected_join_token:
                body = json.dumps({"detail": "Invalid join token"}).encode("utf-8")
                self.send_response(401)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if nodes_status >= 400:
                body = json.dumps({"detail": "Rejected"}).encode("utf-8")
                self.send_response(nodes_status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            node_id = str(payload.get("id") or "worker")
            body = json.dumps(
                {
                    "node_id": node_id,
                    "display_name": str(payload.get("display_name") or node_id),
                    "role": str(payload.get("role") or "gpu"),
                    "agent_url": str(payload.get("agent_url") or ""),
                    "engine_url": str(payload.get("engine_url") or ""),
                    "media_url": str(payload.get("media_url") or ""),
                    "online": True,
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            if router_public_key:
                self.send_header("X-Splitch-Router-Public-Key", router_public_key)
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    scheme = "http"
    if cert_path is not None and key_path is not None:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
        scheme = "https"
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"{scheme}://127.0.0.1:{port}", recorded
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3.0)


@contextmanager
def _loopback_llama_server(state: dict[str, Any]) -> Iterator[str]:
    """Run a real loopback HTTP server simulating llama-server health/props/models responses."""

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            if self.path == "/health":
                code = int(state.get("health_status", 200))
                body = json.dumps(state.get("health_body", {"status": "ok"})).encode("utf-8")
            elif self.path == "/props":
                code = int(state.get("props_status", 200))
                body = json.dumps(
                    state.get("props_body", {"default_generation_settings": {"n_ctx": 8192}})
                ).encode("utf-8")
            elif self.path in ("/models", "/v1/models"):
                code = int(state.get("models_status", 500))
                raw_body = state.get(
                    "models_body",
                    {"error": {"message": "Operation not permitted", "type": "server_error"}},
                )
                body = (
                    raw_body.encode("utf-8")
                    if isinstance(raw_body, str)
                    else json.dumps(raw_body).encode("utf-8")
                )
            else:
                code = 404
                body = b"{}"
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3.0)


# ── 1. backend/shared/tls.py ────────────────────────────────────────────────


def test_get_cluster_ca_path_and_sha256_precedence_and_none(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    certs_dir = tmp_path / "certs"
    certs_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))

    assert get_cluster_ca_path_and_sha256(certs_dir) is None
    assert get_cluster_ca_path_and_sha256() is None

    # Corrupt PEM must not produce a valid tuple.
    bad_ca = certs_dir / "cluster-ca.pem"
    bad_ca.write_text("NOT A VALID CERT", encoding="utf-8")
    assert get_cluster_ca_path_and_sha256(certs_dir) is None
    bad_ca.unlink()

    # Lowest precedence: splitch-selfsigned.crt
    ss_cert, _ = generate_self_signed_cert()
    res_ss = get_cluster_ca_path_and_sha256(certs_dir)
    assert res_ss is not None
    assert res_ss[0] == ss_cert
    assert res_ss[1] == _der_sha256_hex(ss_cert.read_bytes())
    assert len(res_ss[1]) == 64 and res_ss[1] == res_ss[1].lower()

    # Middle precedence: ca.crt beats splitch-selfsigned.crt
    ca_crt_dir = tmp_path / "alt_ca"
    ca_src, _, _ = ensure_cluster_ca(certs_dir=ca_crt_dir)
    ca_crt = certs_dir / "ca.crt"
    ca_crt.write_bytes(ca_src.read_bytes())
    res_ca_crt = get_cluster_ca_path_and_sha256(certs_dir)
    assert res_ca_crt is not None
    assert res_ca_crt[0] == ca_crt
    assert res_ca_crt[1] == _der_sha256_hex(ca_crt.read_bytes())

    # Highest precedence: cluster-ca.pem beats ca.crt and splitch-selfsigned.crt
    cluster_ca, _, _ = ensure_cluster_ca(certs_dir=certs_dir)
    res_cluster = get_cluster_ca_path_and_sha256()
    assert res_cluster is not None
    assert res_cluster[0] == cluster_ca
    assert res_cluster[1] == _der_sha256_hex(cluster_ca.read_bytes())


def test_get_server_cert_spki_pin_b64_matches_x509_spki(tmp_path: Path) -> None:
    certs_dir = tmp_path / "certs"
    ensure_cluster_ca(certs_dir=certs_dir)
    router_cert_path, _, _ = ensure_router_cert(
        domains=["router.local"], ips=["127.0.0.1"], certs_dir=certs_dir
    )

    pin_b64 = get_server_cert_spki_pin_b64(router_cert_path)
    cert = x509.load_pem_x509_certificate(router_cert_path.read_bytes())
    spki_der = cert.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    expected = base64.b64encode(hashlib.sha256(spki_der).digest()).decode("ascii")

    assert pin_b64 == expected
    assert len(base64.b64decode(pin_b64)) == 32
    assert pin_b64 == pin_b64.strip()


def test_fetch_and_verify_cluster_ca_success_over_https(tmp_path: Path) -> None:
    server_certs = tmp_path / "server_certs"
    ca_cert_path, _, _ = ensure_cluster_ca(certs_dir=server_certs)
    router_cert_path, router_key_path, _ = ensure_router_cert(
        ips=["127.0.0.1"], certs_dir=server_certs
    )
    ca_bytes = ca_cert_path.read_bytes()
    expected_sha = _der_sha256_hex(ca_bytes)

    dest = tmp_path / "client" / "nested" / "cluster-ca.pem"
    with _loopback_ca_and_router_server(
        cert_path=router_cert_path,
        key_path=router_key_path,
        ca_pem_bytes=ca_bytes,
    ) as (router_url, _):
        out = fetch_and_verify_cluster_ca(router_url, expected_sha.upper(), dest)

    assert out == dest
    assert dest.is_file()
    assert dest.read_bytes() == ca_bytes


def test_fetch_and_verify_cluster_ca_rejects_bad_sha256_and_mismatch(tmp_path: Path) -> None:
    server_certs = tmp_path / "server_certs"
    ca_cert_path, _, _ = ensure_cluster_ca(certs_dir=server_certs)
    router_cert_path, router_key_path, _ = ensure_router_cert(
        ips=["127.0.0.1"], certs_dir=server_certs
    )
    ca_bytes = ca_cert_path.read_bytes()
    real_sha = _der_sha256_hex(ca_bytes)
    wrong_sha = ("0" if real_sha[0] != "0" else "1") + real_sha[1:]

    dest = tmp_path / "client" / "cluster-ca.pem"
    with _loopback_ca_and_router_server(
        cert_path=router_cert_path,
        key_path=router_key_path,
        ca_pem_bytes=ca_bytes,
    ) as (router_url, _):
        for bad_hex in ("", "abcd", "g" * 64, "a" * 63, "a" * 65):
            with pytest.raises(ValueError):
                fetch_and_verify_cluster_ca(router_url, bad_hex, dest)
            assert not dest.exists()

        with pytest.raises(ValueError):
            fetch_and_verify_cluster_ca(router_url, wrong_sha, dest)
        assert not dest.exists()


def test_fetch_and_verify_cluster_ca_rejects_private_key_and_garbage_pem(
    tmp_path: Path,
) -> None:
    server_certs = tmp_path / "server_certs"
    ca_cert_path, ca_key_path, _ = ensure_cluster_ca(certs_dir=server_certs)
    router_cert_path, router_key_path, _ = ensure_router_cert(
        ips=["127.0.0.1"], certs_dir=server_certs
    )
    ca_bytes = ca_cert_path.read_bytes()
    real_sha = _der_sha256_hex(ca_bytes)
    leaked_bundle = ca_bytes + b"\n" + ca_key_path.read_bytes()

    dest = tmp_path / "client" / "cluster-ca.pem"
    with _loopback_ca_and_router_server(
        cert_path=router_cert_path,
        key_path=router_key_path,
        ca_pem_bytes=leaked_bundle,
    ) as (router_url, _):
        with pytest.raises(ValueError):
            fetch_and_verify_cluster_ca(router_url, real_sha, dest)
        assert not dest.exists()

    with _loopback_ca_and_router_server(
        cert_path=router_cert_path,
        key_path=router_key_path,
        ca_pem_bytes=b"not-a-certificate",
    ) as (router_url, _):
        with pytest.raises(ValueError):
            fetch_and_verify_cluster_ca(router_url, real_sha, dest)
        assert not dest.exists()


# ── 2. backend/router/provision_api.py ──────────────────────────────────────


def test_get_ca_crt_auth_exempt_and_serves_public_pem(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))
    monkeypatch.setattr(router_mod, "API_KEY", "test-router-api-key")
    monkeypatch.setattr(router_mod, "API_KEY_HASH", "")

    ca_cert_path, _, _ = ensure_cluster_ca(certs_dir=tmp_path / "certs")
    expected_pem = ca_cert_path.read_text(encoding="utf-8")

    client = TestClient(router_mod.app)
    # Confirm auth IS enforced on protected provision endpoints.
    assert client.get("/api/provision/join-tokens").status_code == 401

    # Confirm GET /ca.crt is auth-exempt and serves exact public PEM.
    resp = client.get("/ca.crt")
    assert resp.status_code == 200
    assert "application/x-pem-file" in resp.headers.get("content-type", "")
    assert resp.text == expected_pem
    assert "PRIVATE KEY" not in resp.text


def test_get_ca_crt_404_when_missing_and_refuses_private_key_leak(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))
    monkeypatch.setattr(router_mod, "API_KEY", "test-router-api-key")
    monkeypatch.setattr(router_mod, "API_KEY_HASH", "")

    client = TestClient(router_mod.app)
    assert client.get("/ca.crt").status_code == 404

    certs_dir = tmp_path / "certs"
    ca_cert_path, ca_key_path, _ = ensure_cluster_ca(certs_dir=certs_dir)
    # Tamper cluster-ca.pem to include private key material.
    ca_cert_path.write_text(
        ca_cert_path.read_text(encoding="utf-8") + "\n" + ca_key_path.read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    resp = client.get("/ca.crt")
    assert resp.status_code in (404, 500)
    assert "PRIVATE KEY" not in resp.text


def test_join_token_includes_install_service_ca_sha256_and_spki_pin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))
    monkeypatch.setattr(router_mod, "API_KEY", "test-router-api-key")
    monkeypatch.setattr(router_mod, "API_KEY_HASH", "")

    certs_dir = tmp_path / "certs"
    ensure_cluster_ca(certs_dir=certs_dir)
    router_cert_path, _, _ = ensure_router_cert(ips=["127.0.0.1"], certs_dir=certs_dir)
    ca_info = get_cluster_ca_path_and_sha256(certs_dir)
    assert ca_info is not None
    _, expected_ca_sha = ca_info
    expected_spki_pin = get_server_cert_spki_pin_b64(router_cert_path)

    client = TestClient(router_mod.app)
    resp = client.post(
        "/api/provision/join-token",
        headers={"Authorization": "Bearer test-router-api-key"},
        json={"node_id": "worker-gpu", "router_url": "https://127.0.0.1:8443"},
    )
    assert resp.status_code == 200
    parsed = JoinTokenResponse.model_validate(resp.json())

    assert "-InstallService" in parsed.windows_ps_cmd
    assert f"-CaSha256 '{expected_ca_sha}'" in parsed.windows_ps_cmd
    assert "--install-service" in parsed.linux_macos_cmd
    assert f"--ca-sha256 {expected_ca_sha}" in parsed.linux_macos_cmd
    assert (
        f"--pinnedpubkey sha256//{expected_spki_pin}" in parsed.linux_macos_cmd
        or f"--pinnedpubkey 'sha256//{expected_spki_pin}'" in parsed.linux_macos_cmd
    )


def test_join_token_without_ca_retains_install_service_and_omits_ca_flags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))
    monkeypatch.setattr(router_mod, "API_KEY", "test-router-api-key")
    monkeypatch.setattr(router_mod, "API_KEY_HASH", "")

    client = TestClient(router_mod.app)
    resp = client.post(
        "/api/provision/join-token",
        headers={"Authorization": "Bearer test-router-api-key"},
        json={"node_id": "worker-cpu", "router_url": "https://127.0.0.1:8443"},
    )
    assert resp.status_code == 200
    parsed = JoinTokenResponse.model_validate(resp.json())

    assert "-InstallService" in parsed.windows_ps_cmd
    assert "--ca-sha256" not in parsed.linux_macos_cmd
    assert "--pinnedpubkey" not in parsed.linux_macos_cmd
    assert "-CaSha256" not in parsed.windows_ps_cmd


# ── 3. backend/shared/cluster_join.py ───────────────────────────────────────


def test_resolve_router_public_key_precedence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))
    monkeypatch.delenv("SPLITCH_ROUTER_PUBLIC_KEY", raising=False)

    assert resolve_router_public_key(tmp_path) == ""
    assert resolve_router_public_key() == ""

    meta_path = tmp_path / "install_meta.json"
    meta_path.write_text("{corrupt json", encoding="utf-8")
    assert resolve_router_public_key(tmp_path) == ""

    meta_path.write_text(
        json.dumps({"router_public_key": "ed25519:META_PUBKEY_1"}),
        encoding="utf-8",
    )
    assert resolve_router_public_key(tmp_path) == "ed25519:META_PUBKEY_1"
    assert resolve_router_public_key() == "ed25519:META_PUBKEY_1"

    # Whitespace-only env var must fall back to install_meta.json.
    monkeypatch.setenv("SPLITCH_ROUTER_PUBLIC_KEY", "   ")
    assert resolve_router_public_key(tmp_path) == "ed25519:META_PUBKEY_1"

    # Non-empty env var takes precedence over install_meta.json.
    monkeypatch.setenv("SPLITCH_ROUTER_PUBLIC_KEY", "ed25519:ENV_PUBKEY_2")
    assert resolve_router_public_key(tmp_path) == "ed25519:ENV_PUBKEY_2"


def test_convert_standalone_to_worker_signature_accepts_hardening_kwargs() -> None:
    sig = inspect.signature(convert_standalone_to_worker)
    for param_name, expected_default in (
        ("ca_sha256", ""),
        ("install_service", False),
        ("start_agent", False),
    ):
        assert param_name in sig.parameters
        assert sig.parameters[param_name].default is expected_default


def test_convert_dry_run_probes_health_and_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))
    meta_file = tmp_path / "install_meta.json"
    meta_file.write_text(json.dumps({"agent_only": False}), encoding="utf-8")

    # 1. Unreachable router fails closed on dry_run=True.
    dead_port = _unused_loopback_port()
    res_dead = convert_standalone_to_worker(
        f"http://127.0.0.1:{dead_port}",
        dry_run=True,
        data_root=tmp_path,
    )
    assert res_dead.ok is False

    # 2. Untrusted HTTPS certificate fails closed on dry_run=True.
    untrusted_dir = tmp_path / "untrusted"
    untrusted_dir.mkdir(parents=True, exist_ok=True)
    ss_cert, ss_key = generate_self_signed_cert(
        cert_path=untrusted_dir / "untrusted.crt",
        key_path=untrusted_dir / "untrusted.key",
    )
    with _loopback_ca_and_router_server(cert_path=ss_cert, key_path=ss_key) as (https_url, _):
        res_bad_tls = convert_standalone_to_worker(
            https_url,
            dry_run=True,
            data_root=tmp_path,
        )
        assert res_bad_tls.ok is False

    # 3. Trusted CA-signed HTTPS /health 200 succeeds on dry_run=True without mutating files.
    ca_dir = tmp_path / "router_ca"
    ca_cert, _, _ = ensure_cluster_ca(certs_dir=ca_dir)
    router_cert, router_key, _ = ensure_router_cert(ips=["127.0.0.1"], certs_dir=ca_dir)
    with _loopback_ca_and_router_server(
        cert_path=router_cert,
        key_path=router_key,
        health_status=200,
    ) as (https_url, recorded):
        res_ok = convert_standalone_to_worker(
            https_url,
            dry_run=True,
            ca_bundle=str(ca_cert),
            data_root=tmp_path,
        )
        assert res_ok.ok is True
        assert res_ok.dry_run is True
        assert any(r["method"] == "GET" and r["path"] == "/health" for r in recorded)
        assert not any(r["method"] == "POST" and r["path"] == "/api/nodes" for r in recorded)

    assert json.loads(meta_file.read_text(encoding="utf-8")) == {"agent_only": False}


def test_convert_creates_agent_launch_json_when_missing_and_persists_keys(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))
    assert not (tmp_path / "agent_launch.json").exists()
    assert not (tmp_path / "install_meta.json").exists()

    expected_pub = "ed25519:CREATEDLAUNCHKEY987654321"
    with _loopback_ca_and_router_server(
        expected_join_token="spj_test_token",
        router_public_key=expected_pub,
    ) as (router_url, recorded):
        res = convert_standalone_to_worker(
            router_url,
            join_token="spj_test_token",
            node_id="worker-fresh",
            data_root=tmp_path,
        )

    assert res.ok is True
    assert res.router_public_key_pinned is True
    assert any(r["method"] == "POST" and r["path"] == "/api/nodes" for r in recorded)

    launch_path = tmp_path / "agent_launch.json"
    assert launch_path.is_file()
    launch_data = json.loads(launch_path.read_text(encoding="utf-8"))
    assert launch_data.get("env", {}).get("SPLITCH_ROUTER_PUBLIC_KEY") == expected_pub
    argv_str = " ".join(str(x) for x in launch_data.get("argv", []))
    assert "--host" in argv_str and "0.0.0.0" in argv_str

    meta_data = json.loads((tmp_path / "install_meta.json").read_text(encoding="utf-8"))
    assert meta_data.get("agent_only") is True
    assert meta_data.get("router_public_key") == expected_pub


def test_convert_with_ca_sha256_pins_tls_and_fails_closed_on_mismatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    router_certs = tmp_path / "router_certs"
    ca_cert_path, _, _ = ensure_cluster_ca(certs_dir=router_certs)
    router_cert_path, router_key_path, _ = ensure_router_cert(
        ips=["127.0.0.1"], certs_dir=router_certs
    )
    ca_bytes = ca_cert_path.read_bytes()
    real_sha = _der_sha256_hex(ca_bytes)
    wrong_sha = ("0" if real_sha[0] != "0" else "1") + real_sha[1:]

    worker_root_bad = tmp_path / "worker_bad"
    worker_root_bad.mkdir()
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(worker_root_bad))

    with _loopback_ca_and_router_server(
        cert_path=router_cert_path,
        key_path=router_key_path,
        ca_pem_bytes=ca_bytes,
        expected_join_token="spj_tls_tok",
        router_public_key="ed25519:TLSPUBKEY",
    ) as (https_url, recorded):
        res_bad = convert_standalone_to_worker(
            https_url,
            join_token="spj_tls_tok",
            ca_sha256=wrong_sha,
            data_root=worker_root_bad,
        )
        assert res_bad.ok is False
        assert not (worker_root_bad / "agent_launch.json").exists()
        assert not (worker_root_bad / "install_meta.json").exists()
        assert not any(r["method"] == "POST" and r["path"] == "/api/nodes" for r in recorded)

        worker_root_ok = tmp_path / "worker_ok"
        worker_root_ok.mkdir()
        monkeypatch.setenv("SPLITCH_DATA_ROOT", str(worker_root_ok))
        res_ok = convert_standalone_to_worker(
            https_url,
            join_token="spj_tls_tok",
            ca_sha256=real_sha,
            data_root=worker_root_ok,
        )
        assert res_ok.ok is True
        assert (worker_root_ok / "certs" / "cluster-ca.pem").is_file()


def test_stop_and_disable_local_router_win32_schtasks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(shutil, "which", lambda name: "schtasks" if name == "schtasks" else None)
    calls: list[list[str]] = []

    def _fake_run(cmd: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append([str(c) for c in cmd])
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)

    stopped = _stop_and_disable_local_router(tmp_path)

    joined_cmds = [" ".join(c) for c in calls]
    assert any("schtasks" in c[0].lower() and "/Query" in c and "SplitchRouter" in c for c in calls)
    assert any("schtasks" in c[0].lower() and "/End" in c and "SplitchRouter" in c for c in calls)
    assert any(
        "schtasks" in c[0].lower() and "/Delete" in c and "SplitchRouter" in c and "/F" in c
        for c in calls
    ), f"Expected schtasks /Delete /TN SplitchRouter /F in {joined_cmds}"
    assert "SplitchRouter" in stopped


# ── 4. backend/agent/telemetry_poller.py & NodeTelemetry ────────────────────


def test_node_telemetry_engine_error_field() -> None:
    default_t = NodeTelemetry(node_id="n1", platform="linux", timestamp=1.0)
    assert default_t.engine_error == ""

    err_t = NodeTelemetry(
        node_id="n1",
        platform="linux",
        timestamp=1.0,
        engine="llama-server",
        engine_healthy=False,
        engine_error="llama-server /models HTTP 500: Operation not permitted",
    )
    assert err_t.engine_error == "llama-server /models HTTP 500: Operation not permitted"


@pytest.mark.asyncio
async def test_agent_surfaces_llama_server_engine_error_on_models_500(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server_state: dict[str, Any] = {
        "health_status": 200,
        "health_body": {"status": "ok"},
        "props_status": 200,
        "props_body": {"default_generation_settings": {"n_ctx": 8192}},
        "models_status": 500,
        "models_body": {"error": {"message": "Operation not permitted", "type": "server_error"}},
    }
    with _loopback_llama_server(server_state) as engine_url:
        monkeypatch.setattr(agent_mod, "ENGINE_URL", engine_url)
        monkeypatch.setattr(agent_mod, "STORAGE_PATH", str(tmp_path))
        monkeypatch.setattr(agent_mod, "AGENT_TOKEN", "")
        monkeypatch.setattr(agent_mod, "ROUTER_PUBLIC_KEY", None)

        prev_client = agent_mod.state.client
        async with httpx.AsyncClient(timeout=httpx.Timeout(3.0, connect=1.0)) as client:
            agent_mod.state.client = client
            try:
                await agent_mod.state.poll_once()
                snap = agent_mod.state.snapshot
                assert snap.engine == "llama-server"
                assert snap.engine_healthy is False
                assert "Operation not permitted" in snap.engine_error

                # Verify HTTP /metrics endpoint exposes the same engine_error field.
                metrics_client = TestClient(agent_mod.app)
                m_resp = metrics_client.get("/metrics")
                assert m_resp.status_code == 200
                m_json = m_resp.json()
                assert m_json["engine"] == "llama-server"
                assert m_json["engine_healthy"] is False
                assert "Operation not permitted" in m_json["engine_error"]

                # Verify recovery clears engine_error when /models returns 200.
                server_state["models_status"] = 200
                server_state["models_body"] = {
                    "data": [{"id": "qwen2.5-7b.gguf", "status": "loaded"}]
                }
                await agent_mod.state.poll_once()
                recovered = agent_mod.state.snapshot
                assert recovered.engine == "llama-server"
                assert recovered.engine_healthy is True
                assert recovered.engine_error == ""
            finally:
                agent_mod.state.client = prev_client


@pytest.mark.asyncio
async def test_agent_surfaces_llama_server_engine_error_when_only_props_200(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server_state: dict[str, Any] = {
        "health_status": 503,
        "health_body": {"error": {"message": "loading model"}},
        "props_status": 200,
        "props_body": {"default_generation_settings": {"n_ctx": 4096}},
        "models_status": 500,
        "models_body": "Operation not permitted",
    }
    with _loopback_llama_server(server_state) as engine_url:
        monkeypatch.setattr(agent_mod, "ENGINE_URL", engine_url)
        monkeypatch.setattr(agent_mod, "STORAGE_PATH", str(tmp_path))

        prev_client = agent_mod.state.client
        async with httpx.AsyncClient(timeout=httpx.Timeout(3.0, connect=1.0)) as client:
            agent_mod.state.client = client
            try:
                await agent_mod.state.poll_once()
                snap = agent_mod.state.snapshot
                assert snap.engine == "llama-server"
                assert snap.engine_healthy is False
                assert "Operation not permitted" in snap.engine_error
            finally:
                agent_mod.state.client = prev_client
