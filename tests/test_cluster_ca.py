"""Independent verification tests for Splitch v0.61.0 (Router-as-Cluster-CA & Worker CSR Signing)."""

from __future__ import annotations

import base64
import datetime
import json
import ssl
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
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from fastapi.testclient import TestClient

from backend.router import app as router_mod
from backend.shared.tls import (
    ensure_cluster_ca,
    ensure_router_cert,
    generate_agent_csr,
    generate_self_signed_cert,
    sign_agent_csr,
)


@contextmanager
def _loopback_https_server(
    cert_path: Path,
    key_path: Path,
) -> Iterator[str]:
    """Run a real loopback HTTPS ThreadingHTTPServer serving /health -> 200."""

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            body = json.dumps({"ok": True, "path": self.path}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"https://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3.0)


def _verify_signed_by(leaf_cert: x509.Certificate, ca_cert: x509.Certificate) -> None:
    pub = ca_cert.public_key()
    assert isinstance(pub, ec.EllipticCurvePublicKey)
    hash_alg = leaf_cert.signature_hash_algorithm
    assert hash_alg is not None
    pub.verify(leaf_cert.signature, leaf_cert.tbs_certificate_bytes, ec.ECDSA(hash_alg))


def _build_wildcard_csr() -> str:
    key = ec.generate_private_key(ec.SECP256R1())
    csr = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(
            x509.Name(
                [
                    x509.NameAttribute(NameOID.COMMON_NAME, "wildcard-node"),
                    x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Splitch Local AI"),
                ]
            )
        )
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName("*.example.com")]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    return csr.public_bytes(serialization.Encoding.PEM).decode("utf-8")


def _tamper_csr_signature(csr_pem: str) -> str:
    csr = x509.load_pem_x509_csr(csr_pem.encode("utf-8"))
    der = bytearray(csr.public_bytes(serialization.Encoding.DER))
    # Flip a byte near the end of the DER-encoded PKCS#10 signature BIT STRING
    der[-3] ^= 0xFF
    b64 = base64.encodebytes(bytes(der)).decode("ascii")
    return f"-----BEGIN CERTIFICATE REQUEST-----\n{b64}-----END CERTIFICATE REQUEST-----\n"


def test_ensure_cluster_ca_and_router_cert_chain(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))

    ca_cert_path, ca_key_path, ca_created = ensure_cluster_ca()
    assert ca_created is True
    assert ca_cert_path.is_file()
    assert ca_key_path.is_file()
    if sys.platform != "win32":
        assert (ca_key_path.stat().st_mode & 0o777) == 0o600

    ca_cert = x509.load_pem_x509_certificate(ca_cert_path.read_bytes())
    bc = ca_cert.extensions.get_extension_for_class(x509.BasicConstraints).value
    assert bc.ca is True
    ku = ca_cert.extensions.get_extension_for_class(x509.KeyUsage).value
    assert ku.key_cert_sign is True

    # Idempotent second call does not regenerate CA
    _, _, ca_created_again = ensure_cluster_ca()
    assert ca_created_again is False

    router_cert_path, router_key_path, leaf_created = ensure_router_cert(
        domains=["router.local"],
        ips=["127.0.0.1"],
    )
    assert leaf_created is True
    assert router_cert_path.is_file()
    assert router_key_path.is_file()
    if sys.platform != "win32":
        assert (router_key_path.stat().st_mode & 0o777) == 0o600

    router_cert = x509.load_pem_x509_certificate(router_cert_path.read_bytes())
    leaf_bc = router_cert.extensions.get_extension_for_class(x509.BasicConstraints).value
    assert leaf_bc.ca is False
    eku = router_cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    assert ExtendedKeyUsageOID.SERVER_AUTH in eku
    san = router_cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    dns_names = san.get_values_for_type(x509.DNSName)
    ip_addrs = [str(ip) for ip in san.get_values_for_type(x509.IPAddress)]
    assert "localhost" in dns_names
    assert "router.local" in dns_names
    assert "127.0.0.1" in ip_addrs
    assert "::1" in ip_addrs

    _verify_signed_by(router_cert, ca_cert)

    # Full TLS verification via ssl.create_default_context(cafile=ca_path)
    ssl_ctx = ssl.create_default_context(cafile=str(ca_cert_path))
    with _loopback_https_server(router_cert_path, router_key_path) as base_url:
        with httpx.Client(verify=ssl_ctx, timeout=5.0) as client:
            resp = client.get(f"{base_url}/health")
        assert resp.status_code == 200
        assert resp.json()["ok"] is True


def test_legacy_ca_without_key_is_backed_up_and_upgraded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))

    certs_dir = tmp_path / "certs"
    certs_dir.mkdir(parents=True, exist_ok=True)
    legacy_cert, _ = generate_self_signed_cert(
        cert_path=tmp_path / "legacy-seed.crt",
        key_path=tmp_path / "legacy-seed.key",
    )
    legacy_pem = legacy_cert.read_text(encoding="utf-8")
    ca_cert_path = certs_dir / "cluster-ca.pem"
    ca_cert_path.write_text(legacy_pem, encoding="utf-8")
    assert not (certs_dir / "cluster-ca.key").exists()

    new_ca_cert_path, new_ca_key_path, created = ensure_cluster_ca()
    assert created is True
    assert new_ca_cert_path == ca_cert_path
    assert new_ca_key_path.is_file()
    if sys.platform != "win32":
        assert (new_ca_key_path.stat().st_mode & 0o777) == 0o600

    legacy_backup = certs_dir / "cluster-ca.legacy.pem"
    assert legacy_backup.is_file()
    assert legacy_backup.read_text(encoding="utf-8") == legacy_pem

    upgraded_pem = new_ca_cert_path.read_text(encoding="utf-8")
    assert upgraded_pem != legacy_pem
    upgraded_cert = x509.load_pem_x509_certificate(upgraded_pem.encode("utf-8"))
    assert upgraded_cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca is True


def test_generate_and_sign_agent_csr_valid_and_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))
    ca_cert_path, _, _ = ensure_cluster_ca()
    ca_cert = x509.load_pem_x509_certificate(ca_cert_path.read_bytes())

    key_path, csr_pem = generate_agent_csr(
        key_path=tmp_path / "worker" / "agent.key",
        node_id="gpu-worker-01",
        domains=["worker01.lan"],
        ips=["127.0.0.1"],
    )
    assert key_path.is_file()
    if sys.platform != "win32":
        assert (key_path.stat().st_mode & 0o777) == 0o600

    # Key reuse on subsequent CSR generation
    key_path_2, _ = generate_agent_csr(
        key_path=key_path,
        node_id="gpu-worker-01",
    )
    assert key_path_2 == key_path

    cert_pem, ca_bundle_pem, not_after_iso = sign_agent_csr(csr_pem)
    leaf = x509.load_pem_x509_certificate(cert_pem.encode("utf-8"))
    assert leaf.extensions.get_extension_for_class(x509.BasicConstraints).value.ca is False
    eku = leaf.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    assert ExtendedKeyUsageOID.SERVER_AUTH in eku
    san = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert "worker01.lan" in san.get_values_for_type(x509.DNSName)
    assert "127.0.0.1" in [str(ip) for ip in san.get_values_for_type(x509.IPAddress)]
    assert leaf.issuer == ca_cert.subject
    _verify_signed_by(leaf, ca_cert)

    agent_priv = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    assert leaf.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    ) == agent_priv.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    assert ca_bundle_pem.strip() == ca_cert_path.read_text(encoding="utf-8").strip()
    parsed_not_after = datetime.datetime.fromisoformat(not_after_iso)
    assert parsed_not_after > datetime.datetime.now(datetime.UTC)

    # Reject wildcard DNS SAN
    wildcard_csr = _build_wildcard_csr()
    with pytest.raises(ValueError, match="wildcard|invalid|DNS SAN"):
        sign_agent_csr(wildcard_csr)

    # Reject tampered CSR signature
    tampered_csr = _tamper_csr_signature(csr_pem)
    loaded_tampered = x509.load_pem_x509_csr(tampered_csr.encode("utf-8"))
    assert loaded_tampered.is_signature_valid is False
    with pytest.raises(ValueError, match="signature"):
        sign_agent_csr(tampered_csr)


def test_real_https_handshake_ca_signed_vs_unrelated_self_signed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))
    ca_cert_path, _, _ = ensure_cluster_ca()

    agent_key_path, csr_pem = generate_agent_csr(
        key_path=tmp_path / "certs" / "agent.key",
        node_id="https-worker",
        ips=["127.0.0.1"],
    )
    agent_cert_pem, _, _ = sign_agent_csr(csr_pem)
    agent_cert_path = tmp_path / "certs" / "agent.crt"
    agent_cert_path.write_text(agent_cert_pem, encoding="utf-8")

    unrelated_cert, unrelated_key = generate_self_signed_cert(
        cert_path=tmp_path / "unrelated.crt",
        key_path=tmp_path / "unrelated.key",
        ips=["127.0.0.1"],
    )

    ssl_ctx = ssl.create_default_context(cafile=str(ca_cert_path))

    with _loopback_https_server(agent_cert_path, agent_key_path) as ca_url:
        with httpx.Client(verify=ssl_ctx, timeout=5.0) as client:
            resp = client.get(f"{ca_url}/health")
        assert resp.status_code == 200
        assert resp.json() == {"ok": True, "path": "/health"}

    with (
        _loopback_https_server(unrelated_cert, unrelated_key) as bad_url,
        httpx.Client(verify=ssl_ctx, timeout=5.0) as client,
        pytest.raises(httpx.ConnectError),
    ):
        client.get(f"{bad_url}/health")


def test_register_node_csr_returns_cert_and_status_never_exposes_certs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))
    monkeypatch.setattr(router_mod.cluster, "data_dir", tmp_path / "data")
    monkeypatch.setattr(router_mod, "API_KEY", "cluster-ca-route-secret")
    monkeypatch.setattr(router_mod, "API_KEY_HASH", "")

    _, csr_pem = generate_agent_csr(
        key_path=tmp_path / "worker-node" / "agent.key",
        node_id="ca-test-node",
        ips=["127.0.0.1"],
    )
    headers = {"Authorization": "Bearer cluster-ca-route-secret"}

    with TestClient(router_mod.app, base_url="http://127.0.0.1:8080") as client:
        try:
            reg = client.post(
                "/api/nodes",
                headers=headers,
                json={
                    "id": "ca-test-node",
                    "display_name": "CA Test Node",
                    "role": "gpu",
                    "agent_url": "http://127.0.0.1:18090",
                    "engine_url": "http://127.0.0.1:18081",
                    "csr_pem": csr_pem,
                },
            )
            assert reg.status_code == 200, reg.text
            payload = reg.json()
            assert payload["node_id"] == "ca-test-node"
            assert payload["agent_cert_pem"]
            assert payload["ca_bundle_pem"]

            ca_cert = x509.load_pem_x509_certificate(payload["ca_bundle_pem"].encode("utf-8"))
            leaf_cert = x509.load_pem_x509_certificate(payload["agent_cert_pem"].encode("utf-8"))
            _verify_signed_by(leaf_cert, ca_cert)

            status_resp = client.get("/api/status", headers=headers)
            assert status_resp.status_code == 200
            assert "agent_cert_pem" not in status_resp.text
            assert "ca_bundle_pem" not in status_resp.text

            bad_reg = client.post(
                "/api/nodes",
                headers=headers,
                json={
                    "id": "ca-bad-node",
                    "display_name": "CA Bad Node",
                    "role": "gpu",
                    "agent_url": "http://127.0.0.1:18091",
                    "engine_url": "http://127.0.0.1:18082",
                    "csr_pem": _build_wildcard_csr(),
                },
            )
            assert bad_reg.status_code == 400
        finally:
            client.delete("/api/nodes/ca-test-node", headers=headers)


def test_sign_csr_and_ca_bundle_routes_auth_and_hygiene(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))
    monkeypatch.setattr(router_mod, "API_KEY", "cluster-ca-route-secret")
    monkeypatch.setattr(router_mod, "API_KEY_HASH", "")

    ca_cert_path, _, _ = ensure_cluster_ca()
    _, csr_pem = generate_agent_csr(
        key_path=tmp_path / "worker-csr" / "agent.key",
        node_id="csr-endpoint-node",
    )
    headers = {"Authorization": "Bearer cluster-ca-route-secret"}

    with TestClient(router_mod.app, base_url="http://127.0.0.1:8080") as client:
        unauth = client.post("/api/system/tls/sign-csr", json={"csr_pem": csr_pem})
        assert unauth.status_code == 401

        signed = client.post(
            "/api/system/tls/sign-csr",
            headers=headers,
            json={"csr_pem": csr_pem, "node_id": "csr-endpoint-node"},
        )
        assert signed.status_code == 200, signed.text
        body = signed.json()
        assert body["ok"] is True
        assert body["cert_pem"]
        assert body["ca_bundle_pem"].strip() == ca_cert_path.read_text(encoding="utf-8").strip()
        assert body["not_after"]
        leaf = x509.load_pem_x509_certificate(body["cert_pem"].encode("utf-8"))
        ca_cert = x509.load_pem_x509_certificate(ca_cert_path.read_bytes())
        _verify_signed_by(leaf, ca_cert)

        invalid = client.post(
            "/api/system/tls/sign-csr",
            headers=headers,
            json={"csr_pem": _build_wildcard_csr()},
        )
        assert invalid.status_code == 400

        tampered = client.post(
            "/api/system/tls/sign-csr",
            headers=headers,
            json={"csr_pem": _tamper_csr_signature(csr_pem)},
        )
        assert tampered.status_code == 400

        bundle_unauth = client.get("/api/system/tls/ca-bundle")
        assert bundle_unauth.status_code == 401

        bundle = client.get("/api/system/tls/ca-bundle", headers=headers)
        assert bundle.status_code == 200, bundle.text
        bundle_data = bundle.json()
        assert bundle_data["filename"] == "cluster-ca.pem"
        assert bundle_data["pem"].strip() == ca_cert_path.read_text(encoding="utf-8").strip()
        assert "PRIVATE KEY" not in bundle.text


def test_rotate_tls_preserves_ca_by_default_and_rotates_ca_when_requested(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))
    monkeypatch.setattr(router_mod, "API_KEY", "cluster-ca-route-secret")
    monkeypatch.setattr(router_mod, "API_KEY_HASH", "")

    router_cert_path, _, _ = ensure_router_cert()
    ca_cert_path = tmp_path / "certs" / "cluster-ca.pem"
    ca_pem_initial = ca_cert_path.read_text(encoding="utf-8")
    router_pem_initial = router_cert_path.read_text(encoding="utf-8")
    ca_cert_initial = x509.load_pem_x509_certificate(ca_pem_initial.encode("utf-8"))

    headers = {"Authorization": "Bearer cluster-ca-route-secret"}

    with TestClient(router_mod.app, base_url="http://127.0.0.1:8080") as client:
        rot_leaf = client.post("/api/auth/rotate-tls", headers=headers)
        assert rot_leaf.status_code == 200, rot_leaf.text

        ca_pem_after_leaf = ca_cert_path.read_text(encoding="utf-8")
        router_pem_after_leaf = router_cert_path.read_text(encoding="utf-8")
        assert ca_pem_after_leaf == ca_pem_initial
        assert router_pem_after_leaf != router_pem_initial

        leaf_cert_after_leaf = x509.load_pem_x509_certificate(
            router_pem_after_leaf.encode("utf-8")
        )
        _verify_signed_by(leaf_cert_after_leaf, ca_cert_initial)

        rot_ca = client.post(
            "/api/auth/rotate-tls",
            headers=headers,
            json={"rotate_ca": True},
        )
        assert rot_ca.status_code == 200, rot_ca.text

        ca_pem_after_ca = ca_cert_path.read_text(encoding="utf-8")
        router_pem_after_ca = router_cert_path.read_text(encoding="utf-8")
        assert ca_pem_after_ca != ca_pem_initial
        assert router_pem_after_ca != router_pem_after_leaf

        ca_cert_new = x509.load_pem_x509_certificate(ca_pem_after_ca.encode("utf-8"))
        leaf_cert_new = x509.load_pem_x509_certificate(router_pem_after_ca.encode("utf-8"))
        _verify_signed_by(leaf_cert_new, ca_cert_new)
        with pytest.raises(InvalidSignature):
            _verify_signed_by(leaf_cert_new, ca_cert_initial)
