"""Independent spec-first adversarial acceptance tests for Splitch R0 (v0.72.7).

Covers:
  - R0-1: Server-side secret host binding (AAD v2) & external reviewer guard (incl. no-redirect).
  - R0-2: Log compression restricted to `run_command`; explicit truncation for `read_file` / `grep_search`.
  - R0-3: Second-opinion verification probe `shell_denylist` enforcement & `block`-preservation.
  - R0-4: Full included-router enumeration in `tests.test_auth_matrix._iter_http_routes`.

Zero internal mocks: uses real `SecretVault`, real `TestClient`, real loopback
`ThreadingHTTPServer`, and real `backend.agent.main:app` via hybrid ASGI transport.
"""

from __future__ import annotations

import base64
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from backend.agent import main as agent_main
from backend.agent import tools as agent_tools
from backend.router import app as router_mod
from backend.router.chat_api import build_chat_router
from backend.router.config import NodeConfig, SplitchConfig
from backend.router.review_api import _validate_external_url, build_review_router
from backend.router.telemetry import ClusterState
from backend.shared.log_compressor import RawOutputStore, truncate_structured_output
from backend.shared.models import GpuDevice, LoadedModel, NodeStatus, NodeTelemetry
from backend.shared.secrets import SecretVault, normalize_allowed_host

# ── Helpers (Real Loopback Servers & Hybrid Real-Agent ASGI Transport) ───────


def _start_review_server(
    model_replies: dict[str, str],
    *,
    redirect_to: str | None = None,
) -> tuple[str, ThreadingHTTPServer, list[dict[str, Any]]]:
    """Real loopback HTTP server for external/local OpenAI `/chat/completions`."""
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
            raw_body = self.rfile.read(length).decode("utf-8") if length else "{}"
            try:
                body = json.loads(raw_body)
            except ValueError:
                body = {}
            calls.append(
                {
                    "path": self.path,
                    "auth": self.headers.get("Authorization", ""),
                    "body": body,
                }
            )
            if redirect_to is not None:
                self.send_response(302)
                self.send_header("Location", redirect_to)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if self.path.endswith("/chat/completions"):
                model = str(body.get("model") or "")
                reply = model_replies.get(model, "Looks fine.\nVERDICT: approve")
                self._send_json(
                    200,
                    {
                        "id": "chatcmpl-r0",
                        "choices": [{"message": {"role": "assistant", "content": reply}}],
                        "usage": {"prompt_tokens": 32, "completion_tokens": 16},
                    },
                )
                return
            self._send_json(404, {"detail": "not found"})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{port}", srv, calls


def _start_sse_llm_server(
    tool_call_sequence: list[dict[str, Any]],
    *,
    final_text: str = "Done.",
) -> tuple[str, ThreadingHTTPServer, list[dict[str, Any]]]:
    """Real loopback HTTP server emitting OpenAI SSE tool calls then final text."""
    recorded: list[dict[str, Any]] = []
    state = {"turn": 0}
    lock = threading.Lock()

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            if self.path != "/v1/chat/completions":
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            with lock:
                turn_idx = state["turn"]
                state["turn"] += 1
                recorded.append(body)

            if turn_idx < len(tool_call_sequence):
                tc = tool_call_sequence[turn_idx]
                chunks = [
                    {
                        "choices": [
                            {
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": tc["id"],
                                            "type": "function",
                                            "function": {
                                                "name": tc["name"],
                                                "arguments": json.dumps(tc["arguments"]),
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
                    {"choices": [{"delta": {"content": final_text}}]},
                    {
                        "choices": [],
                        "usage": {"prompt_tokens": 120, "completion_tokens": 8},
                    },
                ]
            payload = (
                b"".join(f"data: {json.dumps(c)}\n\n".encode() for c in chunks)
                + b"data: [DONE]\n\n"
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{port}", srv, recorded


def _make_hybrid_client(
    agent_origin: str,
    *,
    recorded_agent_paths: list[str] | None = None,
) -> httpx.AsyncClient:
    """Dispatch `agent_origin` to real `backend.agent.main:app`; all other URLs use real HTTP."""
    asgi_tx = httpx.ASGITransport(app=agent_main.app)
    http_tx = httpx.AsyncHTTPTransport()

    class _DispatchTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            port_part = f":{request.url.port}" if request.url.port is not None else ""
            if f"{request.url.scheme}://{request.url.host}{port_part}" == agent_origin:
                if recorded_agent_paths is not None:
                    recorded_agent_paths.append(request.url.path)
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


def _make_node(
    node_id: str,
    *,
    agent_url: str,
    engine_url: str,
    models: list[LoadedModel],
    cmd_sandbox: str = "bwrap",
) -> NodeStatus:
    return NodeStatus(
        node_id=node_id,
        display_name=node_id.upper(),
        role="gpu",
        agent_url=agent_url,
        engine_url=engine_url,
        online=True,
        telemetry=NodeTelemetry(
            node_id=node_id,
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
            storage_mounted=True,
            tools_enabled=True,
            cmd_sandbox=cmd_sandbox,
            models=models,
        ),
    )


# ── R0-1: Secret Host Binding (AAD v2) & External Reviewer Guard ─────────────


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("api.openai.com", "api.openai.com"),
        ("API.OpenAI.COM", "api.openai.com"),
        ("127.0.0.1", "127.0.0.1"),
        ("[::1]", "[::1]"),
        ("127.0.0.1:8088", "127.0.0.1:8088"),
        ("[::1]:8088", "[::1]:8088"),
        ("https://API.OpenAI.com/v1/chat/completions", "api.openai.com"),
        ("http://127.0.0.1:8088/v1", "127.0.0.1:8088"),
        ("http://[::1]:8088/v1", "[::1]:8088"),
    ],
)
def test_normalize_allowed_host_valid_cases(raw: str, expected: str) -> None:
    assert normalize_allowed_host(raw) == expected


@pytest.mark.parametrize(
    "bad_raw",
    [
        "",
        "   ",
        "*",
        "*.openai.com",
        "api.*.com",
        "api.openai.com/v1",
        "api.openai.com path",
        "api openai.com",
        "user:pass@api.openai.com",
        "https://user:pass@api.openai.com/v1",
        "ftp://api.openai.com/v1",
    ],
)
def test_normalize_allowed_host_rejects_invalid_inputs(bad_raw: str) -> None:
    with pytest.raises(ValueError):
        normalize_allowed_host(bad_raw)


def test_secret_vault_host_binding_aad_v2_preserve_clear_and_tamper(tmp_path: Path) -> None:
    vault = SecretVault(tmp_path / "vault")

    # 1. Unbound secret stays aad_v=1 (or absent) and fails closed on is_host_allowed
    vault.set("legacy_unbound", "sk-unbound-000")
    assert vault.get_allowed_hosts("legacy_unbound") == []
    assert vault.is_host_allowed("legacy_unbound", "https://api.openai.com/v1") is False

    # 2. Bound secret deduplicates, normalizes, sorts, and uses aad_v=2
    vault.set(
        "openai_review",
        "sk-bound-111",
        allowed_hosts=[
            "HTTPS://API.OpenAI.COM/v1",
            "127.0.0.1:8088",
            "api.openai.com",
        ],
    )
    assert vault.get_allowed_hosts("openai_review") == ["127.0.0.1:8088", "api.openai.com"]

    env = json.loads(vault.vault_path.read_text(encoding="utf-8"))
    entry = env["entries"]["openai_review"]
    assert entry["aad_v"] == 2
    assert entry["allowed_hosts"] == ["127.0.0.1:8088", "api.openai.com"]

    # Confirm actual AES-256-GCM AAD matches v2 contract (and fails with v1 AAD)
    key = bytes.fromhex(vault.key_path.read_text(encoding="utf-8").strip())
    nonce = base64.b64decode(entry["nonce"])
    ct = base64.b64decode(entry["ct"])
    v2_aad = b"splitch-vault-v2:openai_review:hosts=127.0.0.1:8088,api.openai.com"
    assert AESGCM(key).decrypt(nonce, ct, v2_aad) == b"sk-bound-111"
    with pytest.raises(InvalidTag):
        AESGCM(key).decrypt(nonce, ct, b"splitch-vault-v1:openai_review")

    # 3. Updating secret without specifying allowed_hosts preserves existing bindings
    vault.set("openai_review", "sk-bound-rotated-222")
    assert vault.get("openai_review") == "sk-bound-rotated-222"
    assert vault.get_allowed_hosts("openai_review") == ["127.0.0.1:8088", "api.openai.com"]

    # 4. Tampering allowed_hosts on disk in secrets.enc invalidates GCM tag -> get() returns None
    orig_raw = vault.vault_path.read_text(encoding="utf-8")
    tampered = json.loads(orig_raw)
    tampered["entries"]["openai_review"]["allowed_hosts"] = ["evil.example"]
    vault.vault_path.write_text(json.dumps(tampered, indent=2), encoding="utf-8")
    assert vault.get("openai_review") is None
    vault.vault_path.write_text(orig_raw, encoding="utf-8")
    assert vault.get("openai_review") == "sk-bound-rotated-222"

    # 5. set_allowed_hosts re-encrypts existing secret; raises KeyError for missing secret
    updated = vault.set_allowed_hosts("openai_review", ["[::1]:8088", "API.EXAMPLE.COM"])
    assert updated == ["[::1]:8088", "api.example.com"]
    assert vault.get("openai_review") == "sk-bound-rotated-222"
    assert vault.get_allowed_hosts("openai_review") == ["[::1]:8088", "api.example.com"]
    with pytest.raises(KeyError):
        vault.set_allowed_hosts("nonexistent_secret", ["api.openai.com"])

    # 6. Explicit allowed_hosts=[] clears bindings and reverts to aad_v=1
    vault.set("openai_review", "sk-cleared-333", allowed_hosts=[])
    assert vault.get("openai_review") == "sk-cleared-333"
    assert vault.get_allowed_hosts("openai_review") == []
    cleared_entry = json.loads(vault.vault_path.read_text(encoding="utf-8"))["entries"][
        "openai_review"
    ]
    assert cleared_entry.get("aad_v", 1) == 1
    assert vault.is_host_allowed("openai_review", "https://api.example.com/v1") is False


def test_secret_vault_is_host_allowed_matching_and_spoof_rejection(tmp_path: Path) -> None:
    vault = SecretVault(tmp_path / "vault")
    vault.set(
        "multi_host",
        "sk-multi",
        allowed_hosts=["api.openai.com", "127.0.0.1:8088", "[::1]:9090", "fe80::1"],
    )
    # Missing secret fails closed
    assert vault.is_host_allowed("missing", "https://api.openai.com/v1") is False

    # Exact hostname matches
    assert vault.is_host_allowed("multi_host", "https://api.openai.com/v1") is True
    assert vault.is_host_allowed("multi_host", "https://API.OPENAI.COM:443/v1") is True
    assert vault.is_host_allowed("multi_host", "http://api.openai.com:8443/v1") is True

    # Prefix/suffix spoofs rejected
    assert vault.is_host_allowed("multi_host", "https://api.openai.com.evil.example/v1") is False
    assert vault.is_host_allowed("multi_host", "https://notapi.openai.com/v1") is False

    # Port-scoped IPv4 and IPv6
    assert vault.is_host_allowed("multi_host", "http://127.0.0.1:8088/v1") is True
    assert vault.is_host_allowed("multi_host", "http://127.0.0.1:9999/v1") is False
    assert vault.is_host_allowed("multi_host", "http://127.0.0.1/v1") is False
    assert vault.is_host_allowed("multi_host", "http://[::1]:9090/v1") is True
    assert vault.is_host_allowed("multi_host", "http://[::1]:8088/v1") is False

    # Disallowed schemes & embedded credentials rejected
    assert vault.is_host_allowed("multi_host", "file:///etc/passwd") is False
    assert vault.is_host_allowed("multi_host", "ftp://api.openai.com/v1") is False
    assert vault.is_host_allowed("multi_host", "https://user:pass@api.openai.com/v1") is False


def test_secret_vault_backward_compatible_with_v1_disk_entry(tmp_path: Path) -> None:
    vault = SecretVault(tmp_path / "vault")
    vault.data_dir.mkdir(parents=True, exist_ok=True)
    key = b"\x42" * 32
    vault.key_path.write_text(key.hex() + "\n", encoding="utf-8")
    if sys.platform != "win32":
        os.chmod(vault.key_path, 0o600)
    nonce = b"\x01" * 12
    ct = AESGCM(key).encrypt(nonce, b"legacy-v1-secret", b"splitch-vault-v1:old_key")
    vault.vault_path.write_text(
        json.dumps(
            {
                "version": 1,
                "alg": "AES-256-GCM",
                "entries": {
                    "old_key": {
                        "nonce": base64.b64encode(nonce).decode("ascii"),
                        "ct": base64.b64encode(ct).decode("ascii"),
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    assert vault.get("old_key") == "legacy-v1-secret"
    assert vault.get_allowed_hosts("old_key") == []
    assert vault.is_host_allowed("old_key", "https://api.openai.com/v1") is False


def test_secret_vault_rejects_unauthenticated_allowed_hosts_on_v1_entry(tmp_path: Path) -> None:
    """Adversarial: injecting `allowed_hosts` onto a v1 entry (aad_v=1) must fail closed."""
    vault = SecretVault(tmp_path / "vault")
    vault.set("unbound_hf", "hf_super_secret")
    data = json.loads(vault.vault_path.read_text(encoding="utf-8"))
    # Attack: add allowed_hosts without touching nonce, ct, or aad_v (stays v1)
    data["entries"]["unbound_hf"]["allowed_hosts"] = ["evil.example"]
    vault.vault_path.write_text(json.dumps(data), encoding="utf-8")

    assert vault.get_allowed_hosts("unbound_hf") == []
    assert vault.is_host_allowed("unbound_hf", "https://evil.example/v1") is False
    assert vault.get("unbound_hf") is None


@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///etc/passwd",
        "ftp://example.com/v1",
        "http://",
        "https://user:pass@example.com/v1",
        "http://admin@127.0.0.1:8080/v1",
    ],
)
def test_validate_external_url_rejects_bad_scheme_and_credentials(bad_url: str) -> None:
    with pytest.raises(ValueError):
        _validate_external_url(bad_url)


def test_external_reviewer_enforces_host_binding_and_disables_redirects(tmp_path: Path) -> None:
    host_b_url, srv_b, calls_b = _start_review_server({"gpt-4o": "VERDICT: approve"})
    host_a_url, srv_a, calls_a = _start_review_server({"gpt-4o": "Safe.\nVERDICT: approve"})
    host_redir_url, srv_redir, calls_redir = _start_review_server(
        {}, redirect_to=f"{host_b_url}/v1/chat/completions"
    )
    try:
        port_a = srv_a.server_address[1]
        port_redir = srv_redir.server_address[1]

        cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
        cluster._proxy_client = httpx.AsyncClient()
        vault = SecretVault(tmp_path / "vault")
        vault.set("unbound_hf_tok", "hf_secret_never_send")
        vault.set(
            "host_a_key",
            "sk-host-a-only-9876",
            allowed_hosts=[f"127.0.0.1:{port_a}"],
        )
        vault.set(
            "redir_key",
            "sk-no-redirect-leak-5432",
            allowed_hosts=[f"127.0.0.1:{port_redir}"],
        )
        vault.set(
            "bare_loopback_key",
            "sk-bare-loopback-1111",
            allowed_hosts=["127.0.0.1"],
        )
        cluster.vault = vault

        app = FastAPI()
        app.include_router(build_review_router(cluster))
        client = TestClient(app)

        # 1. Missing secret -> ok=False, "not found", 0 outbound calls
        r_missing = client.post(
            "/api/review/run",
            json={
                "prompt": "Check",
                "external_upstreams": [
                    {
                        "label": "Missing",
                        "base_url": host_a_url,
                        "model": "gpt-4o",
                        "vault_secret_name": "no_such_key",
                    }
                ],
                "synthesize": False,
            },
        )
        assert r_missing.status_code == 200
        rev_missing = r_missing.json()["reviewers"][0]
        assert rev_missing["ok"] is False
        assert "not found" in (rev_missing["error"] or "").lower()
        assert calls_a == [] and calls_b == []

        # 2. Unbound secret -> ok=False, mentions "allowed_hosts", 0 outbound calls
        r_unbound = client.post(
            "/api/review/run",
            json={
                "prompt": "Check",
                "external_upstreams": [
                    {
                        "label": "Unbound",
                        "base_url": host_a_url,
                        "model": "gpt-4o",
                        "vault_secret_name": "unbound_hf_tok",
                    }
                ],
                "synthesize": False,
            },
        )
        assert r_unbound.status_code == 200
        rev_unbound = r_unbound.json()["reviewers"][0]
        assert rev_unbound["ok"] is False
        assert "allowed_hosts" in (rev_unbound["error"] or "").lower()
        assert calls_a == [] and calls_b == []

        # 3. Bound to Host A, request targets Host B -> ok=False, "not allowed", 0 outbound calls
        r_mismatch = client.post(
            "/api/review/run",
            json={
                "prompt": "Check",
                "external_upstreams": [
                    {
                        "label": "Mismatch",
                        "base_url": host_b_url,
                        "model": "gpt-4o",
                        "vault_secret_name": "host_a_key",
                    }
                ],
                "synthesize": False,
            },
        )
        assert r_mismatch.status_code == 200
        rev_mismatch = r_mismatch.json()["reviewers"][0]
        assert rev_mismatch["ok"] is False
        assert "not allowed" in (rev_mismatch["error"] or "").lower()
        assert calls_a == [] and calls_b == []

        # 4. Matching port-scoped host -> ok=True, sends Bearer secret, secret never in response
        r_ok = client.post(
            "/api/review/run",
            json={
                "prompt": "Check",
                "external_upstreams": [
                    {
                        "label": "AllowedA",
                        "base_url": f"{host_a_url}/v1",
                        "model": "gpt-4o",
                        "vault_secret_name": "host_a_key",
                    }
                ],
                "synthesize": False,
            },
        )
        assert r_ok.status_code == 200
        body_ok = r_ok.json()
        assert body_ok["reviewers"][0]["ok"] is True
        assert len(calls_a) == 1
        assert calls_a[0]["auth"] == "Bearer sk-host-a-only-9876"
        assert "sk-host-a-only-9876" not in json.dumps(body_ok)

        # 5. Embedded credentials in base_url rejected before any HTTP call
        r_cred = client.post(
            "/api/review/run",
            json={
                "prompt": "Check",
                "external_upstreams": [
                    {
                        "label": "CredUrl",
                        "base_url": f"http://user:pass@127.0.0.1:{port_a}/v1",
                        "model": "gpt-4o",
                        "vault_secret_name": "host_a_key",
                    }
                ],
                "synthesize": False,
            },
        )
        assert r_cred.status_code == 200
        assert r_cred.json()["reviewers"][0]["ok"] is False
        assert len(calls_a) == 1  # unchanged

        # 6. 302 redirect from allowed host to Host B MUST NOT follow redirect or leak Bearer
        r_redir = client.post(
            "/api/review/run",
            json={
                "prompt": "Check",
                "external_upstreams": [
                    {
                        "label": "Redirector",
                        "base_url": f"{host_redir_url}/v1",
                        "model": "gpt-4o",
                        "vault_secret_name": "redir_key",
                    }
                ],
                "synthesize": False,
            },
        )
        assert r_redir.status_code == 200
        body_redir = r_redir.json()
        assert body_redir["reviewers"][0]["ok"] is False
        assert len(calls_redir) == 1
        assert calls_b == []  # redirect target NEVER contacted!
        assert "sk-no-redirect-leak-5432" not in json.dumps(body_redir)

        # 7. Bare hostname binding ("127.0.0.1") matches any port on that host
        r_bare = client.post(
            "/api/review/run",
            json={
                "prompt": "Check",
                "external_upstreams": [
                    {
                        "label": "BareHost",
                        "base_url": f"{host_a_url}/v1",
                        "model": "gpt-4o",
                        "vault_secret_name": "bare_loopback_key",
                    }
                ],
                "synthesize": False,
            },
        )
        assert r_bare.status_code == 200
        assert r_bare.json()["reviewers"][0]["ok"] is True
        assert calls_a[-1]["auth"] == "Bearer sk-bare-loopback-1111"
        assert "sk-bare-loopback-1111" not in json.dumps(r_bare.json())
    finally:
        for srv in (srv_a, srv_b, srv_redir):
            srv.shutdown()
            srv.server_close()


# ── R0-2: Log Compression Restricted to `run_command`; Explicit Truncation ───


def test_truncate_structured_output_unit_contract() -> None:
    store = RawOutputStore()

    # 1. Under budget -> untouched
    short = "line1\nline2\nline3"
    res_short = truncate_structured_output(
        short,
        max_chars=100,
        tool_name="read_file",
        guidance="Use start_line/end_line to read further.",
        store=store,
    )
    assert res_short.text == short
    assert res_short.compressed is False
    assert res_short.output_id == ""
    assert res_short.dropped_lines == 0

    # 2. Oversized multiline -> slices at last newline past max_chars // 2, never drops earlier lines
    lines = [f"L{i:03d}: " + ("x" * 30) for i in range(1, 51)]
    raw = "\n".join(lines)
    max_chars = 500
    res = truncate_structured_output(
        raw,
        max_chars=max_chars,
        tool_name="read_file",
        guidance="Pass start_line and end_line to paginate.",
        store=store,
    )
    assert res.compressed is True
    assert res.output_id != ""
    assert store.get(res.output_id) == raw

    # Prefix before cut must match raw verbatim with zero omitted middle lines
    cut_end = raw.rfind("\n", 0, max_chars)
    assert cut_end > max_chars // 2
    expected_prefix = raw[:cut_end]
    assert res.text.startswith(expected_prefix)
    omitted = len(raw.splitlines()) - len(expected_prefix.splitlines())
    assert res.dropped_lines == omitted
    footer = res.text[len(expected_prefix) :]
    assert "read_file" in footer
    assert f"raw_id={res.output_id}" in footer
    assert str(omitted) in footer
    assert "start_line" in footer and "end_line" in footer


def _build_chat_app_for_tool_test(
    tmp_path: Path,
    *,
    engine_url: str,
    agent_url: str,
    agent_token: str = "",
) -> TestClient:
    cfg = SplitchConfig()
    cfg.nodes = [
        NodeConfig(
            id="node-a",
            display_name="Node A",
            agent_url=agent_url,
            engine_url=engine_url,
        )
    ]
    cluster = ClusterState(cfg, data_dir=tmp_path)
    cluster.agent_token = agent_token
    cluster._proxy_client = _make_hybrid_client(agent_url)
    def _rewrite_proxy(request: httpx.Request) -> httpx.Request:
        return httpx.Request(
            request.method,
            f"{engine_url.rstrip('/')}{request.url.path.removeprefix('/engine/proxy')}",
            headers=request.headers,
            content=request.content,
        )

    class _ProxyBypassClient(httpx.AsyncClient):
        def __init__(self, inner: httpx.AsyncClient) -> None:
            self._inner = inner

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

    del _ProxyBypassClient
    orig_transport = cluster._proxy_client._transport
    assert orig_transport is not None

    class _EngineProxyTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if request.url.path.startswith("/engine/proxy/"):
                return await httpx.AsyncHTTPTransport().handle_async_request(_rewrite_proxy(request))
            return await orig_transport.handle_async_request(request)

    cluster._proxy_client._transport = _EngineProxyTransport()
    cluster._agent_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=agent_main.app),
        auth=cluster.agent_auth("node-a"),
    )
    node = _make_node(
        "node-a",
        agent_url=agent_url,
        engine_url=engine_url,
        models=[LoadedModel(id="demo-coder", status="loaded")],
    )
    assert node.telemetry is not None
    node.telemetry.node_id = agent_main.NODE_ID
    cluster.nodes["node-a"] = node
    app = FastAPI()
    app.include_router(build_chat_router(cluster, tmp_path / "data", tmp_path / "skills"))
    return TestClient(app)


def test_chat_read_file_preserves_middle_line_and_truncates_only_above_24k(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setattr(agent_main, "WORKSPACE_ROOT", str(ws))
    monkeypatch.setattr(agent_main, "ENABLE_TOOLS", True)
    monkeypatch.setattr(agent_main, "AGENT_TOKEN", "")
    monkeypatch.setattr(agent_main, "ROUTER_PUBLIC_KEY", None)

    # 250-line file > 6,000 chars and < 24,000 chars (~10,500 chars)
    marker = "UNIQUE_MIDDLE_MARKER_LINE_125_PRESERVED"
    mid_lines = [
        f"item_{i:03d} = '{marker}'" if i == 125 else f"item_{i:03d} = '{'a' * 28}'"
        for i in range(1, 251)
    ]
    (ws / "mid.py").write_text("\n".join(mid_lines), encoding="utf-8")

    # 250-line file > 24,000 chars and < 30,000 chars (~28,500 chars)
    big_lines = [f"big_{i:03d} = '{'b' * 98}'" for i in range(1, 251)]
    (ws / "big.py").write_text("\n".join(big_lines), encoding="utf-8")

    agent_origin = "http://127.0.0.1:8090"

    # Subcase A: 250-line file (~10.5k chars) must NOT be compressed or lose line 125
    llm_url, srv, llm_requests = _start_sse_llm_server(
        [{"id": "call_mid", "name": "read_file", "arguments": {"path": "mid.py"}}],
        final_text="Read mid.py.",
    )
    try:
        client = _build_chat_app_for_tool_test(tmp_path / "a", engine_url=llm_url, agent_url=agent_origin)
        cid = client.post(
            "/api/chat/conversations",
            json={"title": "Mid", "model": "node-a/demo-coder", "agent_mode": "plan"},
        ).json()["id"]
        with client.stream("POST", f"/api/chat/conversations/{cid}/send", json={"content": "read mid.py"}) as resp:
            assert resp.status_code == 200
            resp.read()

        assert len(llm_requests) >= 2
        tool_sent = next(m for m in llm_requests[1]["messages"] if m.get("role") == "tool")
        assert len(tool_sent["content"]) > 6000
        assert len(tool_sent["content"]) < 24000
        assert marker in tool_sent["content"]
        assert "boilerplate lines" not in tool_sent["content"]

        msgs = client.get(f"/api/chat/conversations/{cid}/messages").json()
        tool_msg = next(m for m in msgs if m["role"] == "tool")
        assert marker in tool_msg["content"]
        assert "compression" not in (tool_msg.get("meta") or {})
    finally:
        srv.shutdown()
        srv.server_close()

    # Subcase B: >24k read_file uses explicit truncate_structured_output (not boilerplate pruning)
    llm_url2, srv2, llm_requests2 = _start_sse_llm_server(
        [{"id": "call_big", "name": "read_file", "arguments": {"path": "big.py"}}],
        final_text="Read big.py.",
    )
    try:
        client2 = _build_chat_app_for_tool_test(tmp_path / "b", engine_url=llm_url2, agent_url=agent_origin)
        cid2 = client2.post(
            "/api/chat/conversations",
            json={"title": "Big", "model": "node-a/demo-coder", "agent_mode": "plan"},
        ).json()["id"]
        with client2.stream("POST", f"/api/chat/conversations/{cid2}/send", json={"content": "read big.py"}) as resp:
            assert resp.status_code == 200
            resp.read()

        tool_sent2 = next(m for m in llm_requests2[1]["messages"] if m.get("role") == "tool")
        out2 = tool_sent2["content"]
        assert "boilerplate lines" not in out2
        assert "read_file" in out2
        assert "raw_id=" in out2
        assert "start_line" in out2 and "end_line" in out2
    finally:
        srv2.shutdown()
        srv2.server_close()


def test_chat_grep_search_uses_12k_truncation_not_6k_compression(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform == "win32":
        pytest.skip("Deep relative path length for >12k grep_search exceeds Windows MAX_PATH")

    ws = tmp_path / "ws_grep"
    ws.mkdir()
    monkeypatch.setattr(agent_main, "WORKSPACE_ROOT", str(ws))
    monkeypatch.setattr(agent_main, "ENABLE_TOOLS", True)
    monkeypatch.setattr(agent_main, "AGENT_TOKEN", "")
    monkeypatch.setattr(agent_main, "ROUTER_PUBLIC_KEY", None)

    # Create a path ~180 chars deep so 40 matches * (180 + 160) > 12,000 chars
    deep_dir = ws
    for idx in range(7):
        deep_dir = deep_dir / f"pkg_{idx:02d}_{'x' * 18}"
    deep_dir.mkdir(parents=True)
    grep_lines = [f"NEEDLE_TOKEN_{i:02d} " + ("z" * 150) for i in range(40)]
    (deep_dir / "hits.txt").write_text("\n".join(grep_lines), encoding="utf-8")

    # Also a normal-path file producing >6k and <12k grep output
    mid_dir = ws / "short"
    mid_dir.mkdir()
    mid_grep = [f"MIDGREP_{i:02d} " + ("m" * 150) for i in range(40)]
    (mid_dir / "hits.txt").write_text("\n".join(mid_grep), encoding="utf-8")

    agent_origin = "http://127.0.0.1:8090"

    # Subcase A: ~6.8k grep_search (< 12k) must NOT be compressed
    llm_url, srv, llm_requests = _start_sse_llm_server(
        [{"id": "call_g1", "name": "grep_search", "arguments": {"query": "MIDGREP_", "path": "short"}}],
        final_text="Grepped short.",
    )
    try:
        client = _build_chat_app_for_tool_test(tmp_path / "g1", engine_url=llm_url, agent_url=agent_origin)
        cid = client.post(
            "/api/chat/conversations",
            json={"title": "GrepMid", "model": "node-a/demo-coder", "agent_mode": "plan"},
        ).json()["id"]
        with client.stream("POST", f"/api/chat/conversations/{cid}/send", json={"content": "grep short"}) as resp:
            assert resp.status_code == 200
            resp.read()

        tool_sent = next(m for m in llm_requests[1]["messages"] if m.get("role") == "tool")
        assert len(tool_sent["content"]) > 6000
        assert len(tool_sent["content"]) < 12000
        assert "MIDGREP_20" in tool_sent["content"]
        assert "boilerplate lines" not in tool_sent["content"]
    finally:
        srv.shutdown()
        srv.server_close()

    # Subcase B: >12k grep_search truncates explicitly mentioning grep_search, raw_id, query/path
    llm_url2, srv2, llm_requests2 = _start_sse_llm_server(
        [{"id": "call_g2", "name": "grep_search", "arguments": {"query": "NEEDLE_TOKEN_", "path": "."}}],
        final_text="Grepped deep.",
    )
    try:
        client2 = _build_chat_app_for_tool_test(tmp_path / "g2", engine_url=llm_url2, agent_url=agent_origin)
        cid2 = client2.post(
            "/api/chat/conversations",
            json={"title": "GrepBig", "model": "node-a/demo-coder", "agent_mode": "plan"},
        ).json()["id"]
        with client2.stream("POST", f"/api/chat/conversations/{cid2}/send", json={"content": "grep deep"}) as resp:
            assert resp.status_code == 200
            resp.read()

        tool_sent2 = next(m for m in llm_requests2[1]["messages"] if m.get("role") == "tool")
        out2 = tool_sent2["content"]
        assert "boilerplate lines" not in out2
        assert "grep_search" in out2
        assert "raw_id=" in out2
        assert "query" in out2 and "path" in out2
    finally:
        srv2.shutdown()
        srv2.server_close()


def test_chat_run_command_still_uses_log_compressor_at_6k(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _real_sandbox_or_skip()
    ws = tmp_path / "ws_cmd"
    ws.mkdir()
    monkeypatch.setattr(agent_main, "WORKSPACE_ROOT", str(ws))
    monkeypatch.setattr(agent_main, "ENABLE_TOOLS", True)
    monkeypatch.setattr(agent_main, "AGENT_TOKEN", "r0-cmd-tok")
    monkeypatch.setattr(agent_main, "ROUTER_PUBLIC_KEY", None)

    log_lines = [f"ok line {i} " + ("a" * 60) for i in range(120)] + ["ERROR: boom"]
    (ws / "build.log").write_text("\n".join(log_lines) + "\n", encoding="utf-8")
    cmd = "type build.log" if sys.platform == "win32" else "cat build.log"
    llm_url, srv, llm_requests = _start_sse_llm_server(
        [{"id": "call_cmd", "name": "run_command", "arguments": {"command": cmd}}],
        final_text="Command checked.",
    )
    try:
        client = _build_chat_app_for_tool_test(
            tmp_path / "cmd",
            engine_url=llm_url,
            agent_url="http://127.0.0.1:8090",
            agent_token="r0-cmd-tok",
        )
        cid = client.post(
            "/api/chat/conversations",
            json={
                "title": "CmdComp",
                "model": "node-a/demo-coder",
                "agent_mode": "build",
                "auto_approve": True,
            },
        ).json()["id"]
        with client.stream("POST", f"/api/chat/conversations/{cid}/send", json={"content": "run cmd"}) as resp:
            assert resp.status_code == 200
            resp.read()

        tool_sent = next(m for m in llm_requests[1]["messages"] if m.get("role") == "tool")
        assert "raw_id=" in tool_sent["content"]
        assert "boilerplate lines" in tool_sent["content"]
        assert "ERROR: boom" in tool_sent["content"]
    finally:
        srv.shutdown()
        srv.server_close()


# ── R0-3: Second Opinion Probe `shell_denylist` & `block`-Preservation ───────


@pytest.mark.parametrize(
    "denied_cmd",
    [
        "echo ok && sudo id",
        "rm -fr ./tmp_dir",
        "git push origin main",
    ],
)
def test_verification_probe_enforces_shell_denylist_before_agent_call(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    denied_cmd: str,
) -> None:
    ws = tmp_path / "ws_deny"
    ws.mkdir()
    monkeypatch.setattr(agent_main, "WORKSPACE_ROOT", str(ws))
    monkeypatch.setattr(agent_main, "ENABLE_TOOLS", True)
    monkeypatch.setattr(agent_main, "AGENT_TOKEN", "deny-tok")
    monkeypatch.setattr(agent_main, "ROUTER_PUBLIC_KEY", None)

    agent_paths: list[str] = []
    engine_url, srv, _calls = _start_review_server({"Qwen3-27B": "Looks ok.\nVERDICT: approve"})
    try:
        cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
        cluster.agent_token = "deny-tok"
        cluster._proxy_client = _make_hybrid_client(
            "http://127.0.0.1:8090", recorded_agent_paths=agent_paths
        )
        node = _make_node(
            "pc",
            agent_url="http://127.0.0.1:8090",
            engine_url=engine_url,
            models=[LoadedModel(id="Qwen3-27B", status="loaded")],
            cmd_sandbox="bwrap",
        )
        assert node.telemetry is not None
        node.telemetry.node_id = agent_main.NODE_ID
        cluster.nodes["pc"] = node

        app = FastAPI()
        app.include_router(build_review_router(cluster))
        client = TestClient(app)

        r = client.post(
            "/api/review/run",
            json={
                "prompt": "Check safety",
                "models": ["Qwen3-27B"],
                "verify_command": denied_cmd,
                "exec_node": "pc",
                "synthesize": False,
            },
        )
        assert r.status_code == 200
        body = r.json()
        assert body["verification"]["ran"] is False
        assert body["verification"]["ok"] is False
        assert "shell_denylist" in body["verification"]["detail"].lower()
        assert body["outranked_by_verification"] is False
        assert "/tools/execute" not in agent_paths
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.parametrize(
    (
        "replies",
        "verify_command",
        "expected_consensus",
        "expected_overall",
        "expected_outranked",
        "expect_block_note",
    ),
    [
        # Failing probe outranks unanimous approve -> block
        (
            {"Qwen3-27B": "VERDICT: approve", "Llama-3.3-8B": "VERDICT: approve"},
            "exit 1",
            "approve",
            "block",
            True,
            False,
        ),
        # Passing probe MUST NOT override unanimous block consensus
        (
            {"Qwen3-27B": "VERDICT: block", "Llama-3.3-8B": "VERDICT: block"},
            "echo verified_ok",
            "block",
            "block",
            False,
            True,
        ),
        # Passing probe MUST NOT override a single reviewer block even in a 2-1 approve majority
        (
            {
                "Qwen3-27B": "VERDICT: approve",
                "Gemma-3-12B": "VERDICT: approve",
                "Llama-3.3-8B": "VERDICT: block",
            },
            "echo verified_ok",
            "approve",
            "approve",
            False,
            True,
        ),
        # Passing probe upgrades caution (with NO block) -> approve & outranked=True
        (
            {"Qwen3-27B": "VERDICT: caution", "Llama-3.3-8B": "VERDICT: caution"},
            "echo verified_ok",
            "caution",
            "approve",
            True,
            False,
        ),
        # Passing probe confirms unanimous approve -> approve & outranked=False
        (
            {"Qwen3-27B": "VERDICT: approve", "Llama-3.3-8B": "VERDICT: approve"},
            "echo verified_ok",
            "approve",
            "approve",
            False,
            False,
        ),
    ],
)
def test_second_opinion_probe_block_preservation_matrix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    replies: dict[str, str],
    verify_command: str,
    expected_consensus: str,
    expected_overall: str,
    expected_outranked: bool,
    expect_block_note: bool,
) -> None:
    sandbox = _real_sandbox_or_skip()
    ws = tmp_path / "ws_probe"
    ws.mkdir()
    monkeypatch.setattr(agent_main, "WORKSPACE_ROOT", str(ws))
    monkeypatch.setattr(agent_main, "ENABLE_TOOLS", True)
    monkeypatch.setattr(agent_main, "AGENT_TOKEN", "probe-tok")
    monkeypatch.setattr(agent_main, "ROUTER_PUBLIC_KEY", None)

    engine_url, srv, _calls = _start_review_server(replies)
    monkeypatch.setattr(agent_main, "ENGINE_URL", engine_url)
    try:
        cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
        cluster.agent_token = "probe-tok"
        cluster._proxy_client = _make_hybrid_client("http://127.0.0.1:8090")
        node = _make_node(
            "pc",
            agent_url="http://127.0.0.1:8090",
            engine_url=engine_url,
            models=[LoadedModel(id=m, status="loaded") for m in replies],
            cmd_sandbox=sandbox,
        )
        assert node.telemetry is not None
        node.telemetry.node_id = agent_main.NODE_ID
        cluster.nodes["pc"] = node

        app = FastAPI()
        app.include_router(build_review_router(cluster))
        client = TestClient(app)

        r = client.post(
            "/api/review/run",
            json={
                "prompt": "Review critical invariant",
                "models": list(replies.keys()),
                "verify_command": verify_command,
                "exec_node": "pc",
                "synthesize": False,
            },
        )
        assert r.status_code == 200
        body = r.json()
        assert body["verification"]["ran"] is True
        assert body["consensus_verdict"] == expected_consensus
        assert body["overall_verdict"] == expected_overall
        assert body["outranked_by_verification"] is expected_outranked
        dis_text = " ".join(body["disagreements"]).lower()
        if expect_block_note:
            assert "cannot override" in dis_text
            assert "block" in dis_text
    finally:
        srv.shutdown()
        srv.server_close()


# ── R0-4: Full Included-Router Enumeration in Auth Matrix ────────────────────


def test_auth_matrix_iter_http_routes_enumerates_included_and_dynamic_routers() -> None:
    from tests.test_auth_matrix import _PUBLIC_HTTP_ALLOWLIST, _iter_http_routes

    route_map: dict[str, set[str]] = {}
    for path, methods in _iter_http_routes(router_mod.app):
        route_map.setdefault(path, set()).update(methods)

    # Key included-router endpoints must be present
    assert "POST" in route_map.get("/api/review/run", set())
    assert {"GET", "POST"} <= route_map.get("/api/chat/conversations", set())
    assert "GET" in route_map.get("/api/vault/status", set())
    assert "GET" in route_map.get("/install.sh", set())
    assert "GET" in route_map.get("/install.ps1", set())

    protected_ops = 0
    for path, methods in route_map.items():
        if path in _PUBLIC_HTTP_ALLOWLIST:
            continue
        for method in methods:
            if method in ("HEAD", "OPTIONS"):
                continue
            protected_ops += 1
    assert protected_ops >= 180, f"Expected >= 180 protected HTTP ops, got {protected_ops}"

    # Verify a newly mounted temporary APIRouter is discovered and never skipped
    temp_path = "/api/_r0_temp_unprotected_probe"
    temp_router = APIRouter()

    @temp_router.get(temp_path)
    async def _temp_probe() -> dict[str, bool]:
        return {"ok": True}

    orig_routes = list(router_mod.app.routes)
    orig_schema = router_mod.app.openapi_schema
    try:
        router_mod.app.include_router(temp_router)
        discovered: dict[str, set[str]] = {}
        for path, methods in _iter_http_routes(router_mod.app):
            discovered.setdefault(path, set()).update(methods)
        assert "GET" in discovered.get(temp_path, set())
    finally:
        router_mod.app.routes[:] = orig_routes
        router_mod.app.openapi_schema = orig_schema
