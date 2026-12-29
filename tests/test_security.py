"""Security hardening, TLS certificate, reverse-proxy, rate-limiting, and confinement tests."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.agent import main as agent_mod
from backend.router import app as router_mod
from backend.shared.tls import (
    generate_self_signed_cert,
    inspect_certificate,
    issue_letsencrypt_cert,
    resolve_tls_files,
)


def test_self_signed_tls_generation_san_and_permissions(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))
    cert, key = generate_self_signed_cert(
        domains=["splitch.internal"],
        ips=["192.168.1.99"],
        days=30,
    )
    assert cert.is_file() and key.is_file()
    if sys.platform != "win32":
        assert (key.stat().st_mode & 0o777) == 0o600

    info = inspect_certificate(cert)
    assert info["exists"] is True
    assert "splitch.internal" in info.get("san", "")
    assert "192.168.1.99" in info.get("san", "")
    assert "127.0.0.1" in info.get("san", "")

    resolved_c, resolved_k = resolve_tls_files(certfile=str(cert), keyfile=str(key))
    assert resolved_c == str(cert) and resolved_k == str(key)

    # Dry-run Let's Encrypt validates domain & builds certbot command without touching system
    le = issue_letsencrypt_cert(
        "ai.example.com",
        email="admin@example.com",
        method="standalone",
        staging=True,
        dry_run=True,
    )
    assert le["ok"] is True and le["dry_run"] is True
    assert "--staging" in le["command"] and "-d ai.example.com" in le["command"]

    # Reject invalid domain injection
    try:
        issue_letsencrypt_cert("bad domain; rm -rf /", email="a@b.com", dry_run=True)
        raise AssertionError("Expected ValueError for invalid domain")
    except ValueError:
        pass


def test_login_rate_limit_https_cookie_hsts_csp_and_node_url_validation(monkeypatch) -> None:
    monkeypatch.setattr(router_mod, "API_KEY", "super-secret-test-key")
    monkeypatch.setattr(router_mod.config.security, "login_max_attempts", 3)
    monkeypatch.setattr(router_mod.config.security, "login_window_s", 60.0)
    monkeypatch.setattr(router_mod.config.security, "trusted_proxies", "127.0.0.1,::1,testclient")
    router_mod._LOGIN_FAILURES.clear()

    tc = TestClient(router_mod.app)

    # Unauthenticated API call blocked + strict CSP header emitted
    r_unauth = tc.get("/api/status")
    assert r_unauth.status_code == 401
    assert "script-src 'self'" in r_unauth.headers.get("content-security-policy", "")
    assert "'unsafe-inline'" not in (
        r_unauth.headers.get("content-security-policy", "").split("script-src")[1].split(";")[0]
    )

    # 3 failed logins trigger 429 rate-limit on 4th attempt
    for _ in range(3):
        r_bad = tc.post(
            "/api/auth/login",
            json={"api_key": "wrong"},
            headers={"X-Forwarded-For": "203.0.113.10"},
        )
        assert r_bad.status_code == 401
    r_429 = tc.post(
        "/api/auth/login",
        json={"api_key": "wrong"},
        headers={"X-Forwarded-For": "203.0.113.10"},
    )
    assert r_429.status_code == 429
    assert int(r_429.headers.get("retry-after", "0")) >= 1

    # Valid login behind HTTPS reverse proxy sets Secure HttpOnly cookie + HSTS
    r_ok = tc.post(
        "/api/auth/login",
        json={"api_key": "super-secret-test-key"},
        headers={"X-Forwarded-For": "203.0.113.11", "X-Forwarded-Proto": "https"},
    )
    assert r_ok.status_code == 200
    set_cookie = r_ok.headers.get("set-cookie", "")
    assert "HttpOnly" in set_cookie
    assert "Secure" in set_cookie
    assert "SameSite=strict" in set_cookie or "samesite=strict" in set_cookie.lower()
    assert "max-age=31536000" in r_ok.headers.get("strict-transport-security", "")

    # POST /api/nodes rejects non-HTTP(S) URL schemes and SSRF link-local/metadata/credential targets
    for bad_agent_url in (
        "file:///etc/passwd",
        "http://169.254.169.254/latest/meta-data",
        "http://metadata.google.internal/computeMetadata/v1/",
        "http://0.0.0.0:8090",
        "http://224.0.0.1:8090",
        "http://admin:secret@192.168.1.50:8090",
    ):
        r_bad_url = tc.post(
            "/api/nodes",
            headers={"Authorization": "Bearer super-secret-test-key"},
            json={
                "id": "evil-node",
                "display_name": "Evil",
                "role": "cpu",
                "agent_url": bad_agent_url,
                "engine_url": "http://127.0.0.1:8081",
            },
        )
        assert r_bad_url.status_code == 400, f"Expected 400 for {bad_agent_url}"


def test_agent_mutating_tool_execution_requires_approval_boundary(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(agent_mod, "WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setattr(agent_mod, "AGENT_TOKEN", "")
    monkeypatch.setattr(agent_mod, "ENABLE_TOOLS", True)

    tc = TestClient(agent_mod.app)

    # Read-only list_dir works when tools are enabled
    r_list = tc.post(
        "/tools/execute",
        json={"tool": "list_dir", "arguments": {"path": "."}},
    )
    assert r_list.status_code == 200

    # Direct unapproved mutating calls (run_command, write_file, edit_file) are blocked with 403
    for mut_tool, mut_args in (
        ("run_command", {"command": "echo pwned"}),
        ("write_file", {"path": "x.txt", "content": "hi"}),
        ("edit_file", {"path": "x.txt", "target": "a", "replacement": "b"}),
    ):
        r_blocked = tc.post(
            "/tools/execute",
            json={"tool": mut_tool, "arguments": mut_args},
        )
        assert r_blocked.status_code == 403, f"Expected 403 for unapproved {mut_tool}"

    # Loopback X-Splitch-Router-Approved header alone MUST be blocked (403) when no signing key is configured
    r_unauth_loopback = tc.post(
        "/tools/execute",
        headers={"X-Splitch-Router-Approved": "1"},
        json={"tool": "write_file", "arguments": {"path": "blocked.txt", "content": "nope\n"}},
    )
    assert r_unauth_loopback.status_code == 403
    assert not (tmp_path / "blocked.txt").exists()

    # Only explicit ALLOW_UNAUTH_TOOLS=True + loopback + router-approval header permits unsigned local dev execution
    monkeypatch.setattr(agent_mod, "ALLOW_UNAUTH_TOOLS", True)
    r_approved = tc.post(
        "/tools/execute",
        headers={"X-Splitch-Router-Approved": "1"},
        json={"tool": "write_file", "arguments": {"path": "approved.txt", "content": "safe\n"}},
    )
    assert r_approved.status_code == 200 and r_approved.json()["ok"] is True
    assert (tmp_path / "approved.txt").read_text(encoding="utf-8") == "safe\n"


def test_model_aware_vram_guard_and_mid_connection_failover(monkeypatch) -> None:
    import httpx
    from fastapi import FastAPI
    from fastapi.responses import JSONResponse

    from backend.router.config import GuardConfig
    from backend.router.policy import check_node_eligibility, estimate_model_vram_mb
    from backend.shared.models import (
        AliasConfig,
        ControlState,
        LoadedModel,
        NodeStatus,
        NodeTelemetry,
    )

    # 1. Model-aware VRAM estimation blocks an unloaded 70B Q4 model (~43 GB) on a 12 GB free GPU
    est_70b = estimate_model_vram_mb("Llama-3.3-70B-Instruct-Q4_K_M.gguf")
    assert est_70b is not None and est_70b > 35_000
    est_8b = estimate_model_vram_mb("Qwen3-8B-Q4_K_M.gguf")
    assert est_8b is not None and 4_000 < est_8b < 7_500

    gpu_node = NodeStatus(
        node_id="gpu-rig",
        display_name="GPU Rig",
        role="gpu",
        agent_url="http://gpu-rig:8090",
        engine_url="http://gpu-rig:8081",
        online=True,
        telemetry=NodeTelemetry(
            node_id="gpu-rig",
            role="gpu",
            platform="linux",
            timestamp=1.0,
            vram_total_mb=24576.0,
            vram_used_mb=12288.0,
            vram_free_mb=12288.0,  # 12 GB free (> 4 GB min_vram_free_mb, but < 43 GB needed for 70B!)
            storage_mounted=True,
            engine="llama-server",
            engine_healthy=True,
            models=[LoadedModel(id="Llama-3.3-70B-Instruct-Q4_K_M.gguf", status="unloaded")],
        ),
    )
    block = check_node_eligibility(
        gpu_node,
        "Llama-3.3-70B-Instruct-Q4_K_M.gguf",
        ControlState(),
        GuardConfig(min_vram_free_mb=4096),
    )
    assert block == "gpu-rig_vram_low"

    # 8B unloaded model fits in 12 GB free VRAM
    block_8b = check_node_eligibility(
        gpu_node,
        "Qwen3-8B-Q4_K_M.gguf",
        ControlState(),
        GuardConfig(min_vram_free_mb=4096),
    )
    assert block_8b is None

    # 2. Pre-first-byte connection failover: primary node returns 503 -> router transparently fails over to fallback node
    upstream_app = FastAPI()

    @upstream_app.post("/primary/v1/chat/completions")
    async def primary_down():
        return JSONResponse({"error": "engine crashed"}, status_code=503)

    @upstream_app.post("/standby/v1/chat/completions")
    async def standby_ok():
        return JSONResponse(
            {
                "id": "chatcmpl-fb",
                "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "Served by standby"}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 4},
            }
        )

    monkeypatch.setattr(router_mod, "API_KEY", "")
    old_nodes = dict(router_mod.cluster.nodes)
    old_aliases = dict(router_mod.cluster.aliases)
    old_client = router_mod.cluster._proxy_client
    router_mod.cluster._proxy_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=upstream_app),
        base_url="http://cluster.mock",
    )
    try:
        router_mod.cluster.nodes.clear()
        router_mod.cluster.nodes["gpu-rig"] = NodeStatus(
            node_id="gpu-rig",
            display_name="GPU Rig",
            role="gpu",
            agent_url="",
            engine_url="http://cluster.mock/primary",
            online=True,
            telemetry=NodeTelemetry(
                node_id="gpu-rig",
                role="gpu",
                platform="linux",
                timestamp=1.0,
                vram_total_mb=24576.0,
                vram_free_mb=20000.0,
                storage_mounted=True,
                engine="llama-server",
                engine_healthy=True,
                models=[LoadedModel(id="qwen3-30b", status="loaded")],
            ),
        )
        router_mod.cluster.nodes["standby-mac"] = NodeStatus(
            node_id="standby-mac",
            display_name="Standby Mac",
            role="unified",
            agent_url="",
            engine_url="http://cluster.mock/standby",
            online=True,
            telemetry=NodeTelemetry(
                node_id="standby-mac",
                role="unified",
                platform="darwin",
                timestamp=1.0,
                vram_total_mb=36864.0,
                vram_free_mb=28000.0,
                storage_mounted=True,
                engine="llama-server",
                engine_healthy=True,
                models=[LoadedModel(id="qwen3-8b", status="loaded")],
            ),
        )
        router_mod.cluster.aliases["heavy"] = AliasConfig(
            alias="heavy",
            task_kind="code",
            primary_node="gpu-rig",
            primary_model="qwen3-30b",
            fallback_node="standby-mac",
            fallback_model="qwen3-8b",
        )
        tc = TestClient(router_mod.app)
        resp = tc.post(
            "/v1/chat/completions",
            json={"model": "heavy", "messages": [{"role": "user", "content": "hello"}]},
        )
        assert resp.status_code == 200
        assert resp.headers.get("x-splitch-node") == "standby-mac"
        assert resp.headers.get("x-splitch-fallback") == "gpu-rig_upstream_error"
        assert resp.json()["choices"][0]["message"]["content"] == "Served by standby"
    finally:
        router_mod.cluster._proxy_client = old_client
        router_mod.cluster.nodes.clear()
        router_mod.cluster.nodes.update(old_nodes)
        router_mod.cluster.aliases.clear()
        router_mod.cluster.aliases.update(old_aliases)


def test_agent_sync_skills_home_confinement_and_headers() -> None:
    tc = TestClient(agent_mod.app)
    r = tc.get("/health")
    assert r.status_code == 200
    assert r.headers.get("x-content-type-options") == "nosniff"
    assert r.headers.get("x-frame-options") == "DENY"

    if os.name != "nt":
        r_escape = tc.post(
            "/sync/skills",
            json={"skills": [], "target_dirs": ["/etc/splitch-escape"]},
        )
        assert r_escape.status_code == 403


def test_semver_single_source_of_truth() -> None:
    import json
    import tomllib

    from backend.version import __version__, is_valid_semver

    repo = Path(__file__).resolve().parents[1]
    assert is_valid_semver(__version__)
    assert not is_valid_semver("v0.4.0")
    assert not is_valid_semver("0.4")

    py_ver = tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8"))["project"][
        "version"
    ]
    pkg_ver = json.loads((repo / "dashboard" / "package.json").read_text(encoding="utf-8"))[
        "version"
    ]
    assert py_ver == __version__
    assert pkg_ver == __version__
    assert router_mod.VERSION == __version__
    assert agent_mod.VERSION == __version__


def test_spoofed_xff_cannot_bypass_login_rate_limit(monkeypatch) -> None:
    monkeypatch.setattr(router_mod, "API_KEY", "super-secret-test-key")
    monkeypatch.setattr(router_mod.config.security, "login_max_attempts", 3)
    monkeypatch.setattr(router_mod.config.security, "login_window_s", 60.0)
    monkeypatch.setattr(router_mod.config.security, "trusted_proxies", "127.0.0.1,::1")
    router_mod._LOGIN_FAILURES.clear()

    tc = TestClient(router_mod.app)
    for idx in range(3):
        r = tc.post(
            "/api/auth/login",
            json={"api_key": "wrong"},
            headers={
                "X-Forwarded-For": f"198.51.100.{idx + 1}",
                "X-Forwarded-Proto": "https",
            },
        )
        assert r.status_code == 401
        assert "strict-transport-security" not in r.headers

    # Rotating X-Forwarded-For from an untrusted peer MUST still hit 429 on 4th attempt
    r4 = tc.post(
        "/api/auth/login",
        json={"api_key": "wrong"},
        headers={"X-Forwarded-For": "198.51.100.99", "X-Forwarded-Proto": "https"},
    )
    assert r4.status_code == 429


def test_csrf_cross_origin_cookie_mutation_blocked(monkeypatch) -> None:
    monkeypatch.setattr(router_mod, "API_KEY", "csrf-secret-key")
    router_mod._LOGIN_FAILURES.clear()

    tc = TestClient(router_mod.app)
    r_login = tc.post("/api/auth/login", json={"api_key": "csrf-secret-key"})
    assert r_login.status_code == 200

    # Cookie-authenticated cross-origin POST must be blocked with 403
    r_evil = tc.post(
        "/api/control",
        json={"gaming_mode": True},
        headers={"Origin": "https://evil.example"},
    )
    assert r_evil.status_code == 403

    r_fetch_site = tc.post(
        "/api/control",
        json={"gaming_mode": True},
        headers={"Sec-Fetch-Site": "cross-site"},
    )
    assert r_fetch_site.status_code == 403

    # Same-origin cookie POST succeeds
    r_same = tc.post(
        "/api/control",
        json={"gaming_mode": False},
        headers={"Origin": "http://testserver"},
    )
    assert r_same.status_code == 200

    # Explicit Bearer header auth is not cookie-only CSRF and succeeds
    r_bearer = tc.post(
        "/api/control",
        json={"gaming_mode": False},
        headers={
            "Authorization": "Bearer csrf-secret-key",
            "Origin": "https://evil.example",
        },
    )
    assert r_bearer.status_code == 200


def test_cookie_csrf_blocks_unconfigured_loopback_ports(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(router_mod, "API_KEY", "csrf-loopback-key")
    monkeypatch.setattr(router_mod, "API_KEY_HASH", "")
    router_mod._LOGIN_FAILURES.clear()

    tc = TestClient(router_mod.app)
    r_login = tc.post("/api/auth/login", json={"api_key": "csrf-loopback-key"})
    assert r_login.status_code == 200
    session_cookie = r_login.cookies.get(router_mod.SESSION_COOKIE_NAME)
    assert session_cookie

    # Cookie-authenticated mutations from unconfigured loopback ports must be blocked (403)
    for bad_origin in (
        "http://127.0.0.1:59999",
        "http://localhost:4444",
        "http://[::1]:59999",
    ):
        r_blocked = tc.post(
            "/api/control",
            json={"gaming_mode": True},
            headers={"Origin": bad_origin},
        )
        assert r_blocked.status_code == 403, f"Expected 403 for unconfigured loopback origin {bad_origin}"

    # Matching Host origin succeeds with 200
    r_host_match = tc.post(
        "/api/control",
        json={"gaming_mode": False},
        headers={"Origin": "http://testserver"},
    )
    assert r_host_match.status_code == 200

    r_loopback_host_match = tc.post(
        "/api/control",
        json={"gaming_mode": False},
        headers={"Host": "127.0.0.1:59999", "Origin": "http://127.0.0.1:59999"},
    )
    assert r_loopback_host_match.status_code == 200


def test_dns_ssrf_node_registration_blocked(monkeypatch) -> None:
    import socket

    monkeypatch.setattr(router_mod, "API_KEY", "ssrf-test-key")

    def fake_getaddrinfo(host: str, *_args, **_kwargs):
        if host == "evil-meta.internal":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 0))]
        if host == "evil-v6.internal":
            return [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::ffff:169.254.169.254", 0, 0, 0))]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.50", 0))]

    monkeypatch.setattr(router_mod.socket, "getaddrinfo", fake_getaddrinfo)
    tc = TestClient(router_mod.app)
    for host in ("evil-meta.internal", "evil-v6.internal"):
        r = tc.post(
            "/api/nodes",
            headers={"Authorization": "Bearer ssrf-test-key"},
            json={
                "id": "dns-evil",
                "display_name": "DNS Evil",
                "role": "cpu",
                "agent_url": f"http://{host}:8090",
                "engine_url": "http://127.0.0.1:8081",
            },
        )
        assert r.status_code == 400, f"Expected 400 for DNS SSRF host {host}"


def test_hmac_tool_approval_and_non_loopback_rejection(tmp_path: Path, monkeypatch) -> None:
    import asyncio
    import time

    import httpx

    from backend.shared.security import sign_tool_approval

    monkeypatch.setattr(agent_mod, "WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setattr(agent_mod, "ENABLE_TOOLS", True)
    monkeypatch.setattr(agent_mod, "AGENT_TOKEN", "shared-node-secret")
    monkeypatch.setattr(agent_mod, "ALLOW_UNAUTH_TOOLS", False)

    tc = TestClient(agent_mod.app)
    payload = {
        "tool": "write_file",
        "arguments": {"path": "signed.txt", "content": "verified\n"},
        "workspace_subpath": "",
    }

    # Missing bearer token -> 401
    assert tc.post("/tools/execute", json=payload).status_code == 401

    # Valid bearer token + legacy forged header (no HMAC) -> 403
    r_forged = tc.post(
        "/tools/execute",
        headers={
            "Authorization": "Bearer shared-node-secret",
            "X-Splitch-Router-Approved": "1",
        },
        json=payload,
    )
    assert r_forged.status_code == 403

    # Valid HMAC signed for different arguments (tampering) -> 403
    ts_bad, sig_bad = sign_tool_approval(
        "shared-node-secret", "write_file", {"path": "other.txt", "content": "x"}, ""
    )
    r_tamper = tc.post(
        "/tools/execute",
        headers={
            "Authorization": "Bearer shared-node-secret",
            "X-Splitch-Approval-Ts": ts_bad,
            "X-Splitch-Approval-Sig": sig_bad,
        },
        json=payload,
    )
    assert r_tamper.status_code == 403

    # Expired HMAC (> 60s old) -> 403
    ts_old, sig_old = sign_tool_approval(
        "shared-node-secret",
        payload["tool"],
        payload["arguments"],
        payload["workspace_subpath"],
        timestamp=int(time.time()) - 180,
    )
    r_expired = tc.post(
        "/tools/execute",
        headers={
            "Authorization": "Bearer shared-node-secret",
            "X-Splitch-Approval-Ts": ts_old,
            "X-Splitch-Approval-Sig": sig_old,
        },
        json=payload,
    )
    assert r_expired.status_code == 403

    # Fresh valid HMAC -> 200
    ts_ok, sig_ok = sign_tool_approval(
        "shared-node-secret",
        payload["tool"],
        payload["arguments"],
        payload["workspace_subpath"],
        nonce="hmac-ok-1",
    )
    r_ok = tc.post(
        "/tools/execute",
        headers={
            "Authorization": "Bearer shared-node-secret",
            "X-Splitch-Approval-Ts": ts_ok,
            "X-Splitch-Approval-Sig": sig_ok,
            "X-Splitch-Approval-Nonce": "hmac-ok-1",
        },
        json=payload,
    )
    assert r_ok.status_code == 200 and r_ok.json()["ok"] is True
    assert (tmp_path / "signed.txt").read_text(encoding="utf-8") == "verified\n"

    # Without AGENT_TOKEN, non-loopback peer is blocked even with X-Splitch-Router-Approved: 1
    monkeypatch.setattr(agent_mod, "AGENT_TOKEN", "")

    async def _remote_call() -> int:
        transport = httpx.ASGITransport(app=agent_mod.app, client=("192.168.1.55", 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://192.168.1.55:8090") as client:
            resp = await client.post(
                "/tools/execute",
                headers={"X-Splitch-Router-Approved": "1"},
                json=payload,
            )
            return resp.status_code

    assert asyncio.run(_remote_call()) == 403


def test_run_command_process_group_kill_and_output_cap(tmp_path: Path, monkeypatch) -> None:
    import shutil
    import time

    from backend.agent import tools as agent_tools

    monkeypatch.setattr(agent_mod, "WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setattr(agent_mod, "ENABLE_TOOLS", True)
    monkeypatch.setattr(agent_mod, "AGENT_TOKEN", "")
    monkeypatch.setattr(agent_mod, "ROUTER_PUBLIC_KEY", None)
    monkeypatch.setattr(agent_mod, "ALLOW_UNAUTH_TOOLS", True)
    monkeypatch.setattr(agent_mod, "CMD_SANDBOX", "none")
    monkeypatch.setattr(agent_mod, "_CMD_TIMEOUT_S", 5.0)

    tc = TestClient(agent_mod.app)

    # 1. Bounded output cap (~100 KB stdout truncated cleanly without crashing)
    r_cap = tc.post(
        "/tools/execute",
        headers={"X-Splitch-Router-Approved": "1"},
        json={
            "tool": "run_command",
            "arguments": {"command": f'"{sys.executable}" -c "print(\'A\' * 100000)"'},
        },
    )
    assert r_cap.status_code == 200
    body_cap = r_cap.json()
    assert body_cap["ok"] is True and body_cap["exit_code"] == 0
    assert body_cap["sandbox"] == "host"
    assert "output truncated" in body_cap["output"]
    assert len(body_cap["output"]) <= 12_100

    # 2. POSIX process-group kill terminates background child processes on timeout
    if os.name != "nt":
        monkeypatch.setattr(agent_mod, "_CMD_TIMEOUT_S", 0.6)
        pid_file = tmp_path / "child.pid"
        r_to = tc.post(
            "/tools/execute",
            headers={"X-Splitch-Router-Approved": "1"},
            json={
                "tool": "run_command",
                "arguments": {
                    "command": f"sleep 30 & echo $! > '{pid_file}'; sleep 30",
                },
            },
        )
        assert r_to.status_code == 200
        assert r_to.json()["exit_code"] == 124
        assert "0.6s" in r_to.json()["output"]
        assert pid_file.exists()
        child_pid = int(pid_file.read_text(encoding="utf-8").strip())
        time.sleep(0.15)
        try:
            os.kill(child_pid, 0)
            proc_status = Path(f"/proc/{child_pid}/status")
            is_zombie = (
                proc_status.is_file()
                and "State:\tZ" in proc_status.read_text(encoding="utf-8", errors="ignore")
            )
            if not is_zombie:
                raise AssertionError(f"Orphan child PID {child_pid} survived process-group kill")
        except ProcessLookupError:
            pass

    # 3. OS-level bwrap sandbox blocks host writes, isolates /tmp, and masks $HOME + SPLITCH_DATA_ROOT secrets
    if sys.platform.startswith("linux") and shutil.which("bwrap") and agent_tools._probe_bwrap_works():
        fake_home = tmp_path / "fake-home"
        ws_dir = tmp_path / "workspace"
        data_dir = tmp_path / "splitch-data"
        (fake_home / ".ssh").mkdir(parents=True)
        (fake_home / ".ssh" / "id_ed25519").write_text("PRIVATE_SSH_SECRET\n", encoding="utf-8")
        data_dir.mkdir(parents=True)
        (data_dir / "secrets.enc").write_text("VAULT_CIPHER_SECRET\n", encoding="utf-8")
        ws_dir.mkdir(parents=True)
        outside = tmp_path.parent / f"splitch-escape-{os.getpid()}.txt"

        monkeypatch.setattr(Path, "home", lambda: fake_home)
        monkeypatch.setenv("SPLITCH_DATA_ROOT", str(data_dir))
        monkeypatch.setattr(agent_mod, "WORKSPACE_ROOT", str(ws_dir))
        monkeypatch.setattr(agent_mod, "CMD_SANDBOX", "required")
        monkeypatch.setattr(agent_mod, "_CMD_TIMEOUT_S", 5.0)
        r_sb = tc.post(
            "/tools/execute",
            headers={"X-Splitch-Router-Approved": "1"},
            json={
                "tool": "run_command",
                "arguments": {
                    "command": (
                        f"echo inside > ok.txt && "
                        f"(touch /etc/splitch-escape-test 2>/dev/null && echo RO_ESCAPED || echo BLOCKED_RO) && "
                        f"(cat '{fake_home / '.ssh' / 'id_ed25519'}' 2>/dev/null && echo HOME_LEAKED || echo BLOCKED_HOME) && "
                        f"(cat '{data_dir / 'secrets.enc'}' 2>/dev/null && echo DATA_LEAKED || echo BLOCKED_DATA) && "
                        f"touch '{outside}' 2>/dev/null || true"
                    ),
                },
            },
        )
        assert r_sb.status_code == 200
        sb_body = r_sb.json()
        assert sb_body["ok"] is True and sb_body["sandbox"] == "bwrap"
        assert "BLOCKED_RO" in sb_body["output"]
        assert "BLOCKED_HOME" in sb_body["output"]
        assert "BLOCKED_DATA" in sb_body["output"]
        assert "PRIVATE_SSH_SECRET" not in sb_body["output"]
        assert "VAULT_CIPHER_SECRET" not in sb_body["output"]
        assert (ws_dir / "ok.txt").read_text(encoding="utf-8").strip() == "inside"
        assert not outside.exists()  # private ephemeral /tmp inside bwrap cannot touch host /tmp


def test_command_sandbox_required_fail_closed_auto_fallback_and_seatbelt_profile(
    tmp_path: Path, monkeypatch
) -> None:
    import asyncio
    import shutil

    from backend.agent import tools as agent_tools

    # 1. Fail-closed when required sandbox is unavailable (covers CI / restricted containers)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    agent_tools.reset_sandbox_caches()

    assert agent_tools.detect_effective_sandbox("required") == "unavailable"
    assert agent_tools.detect_effective_sandbox("auto") == "host"
    assert agent_tools.detect_effective_sandbox("none") == "host"

    res_fail = asyncio.run(
        agent_tools.run_sandboxed_shell_command(
            "echo should_not_run",
            tmp_path,
            tmp_path,
            sandbox_mode="required",
        )
    )
    assert res_fail.ok is False
    assert res_fail.sandbox == "error"
    assert "SPLITCH_CMD_SANDBOX=none" in res_fail.output

    # 2. Explicit `auto` falls back cleanly to host shell
    res_auto = asyncio.run(
        agent_tools.run_sandboxed_shell_command(
            f'"{sys.executable}" -c "print(42)"',
            tmp_path,
            tmp_path,
            sandbox_mode="auto",
        )
    )
    assert res_auto.ok is True
    assert res_auto.sandbox == "host"
    assert "42" in res_auto.output

    # 3. macOS Seatbelt profile restricts both file writes AND sensitive secret reads + outbound net
    fake_home = tmp_path / "mac-home"
    fake_data = tmp_path / "mac-data"
    ws = fake_home / "project"
    ws.mkdir(parents=True)
    fake_data.mkdir(parents=True)
    monkeypatch.setattr(agent_tools.sys, "platform", "darwin")
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(fake_data))
    monkeypatch.setattr(
        shutil, "which", lambda name: "/usr/bin/sandbox-exec" if name == "sandbox-exec" else None
    )

    argv, label = agent_tools.build_sandboxed_command(
        "ls", ws, ws, mode="required", allow_net=False
    )
    assert label == "seatbelt"
    assert argv is not None and argv[0] == "/usr/bin/sandbox-exec"
    profile = argv[2]
    profile_posix = profile.replace("\\\\", "/")
    assert "(deny file-write*)" in profile
    assert "(deny network-outbound)" in profile
    assert "(deny file-read*" in profile
    assert ".ssh" in profile_posix
    assert "Library/Keychains" in profile_posix
    assert fake_data.resolve().as_posix() in profile_posix


def test_non_loopback_bind_requires_auth_unless_overridden(monkeypatch) -> None:
    import argparse

    import httpx

    from backend.cli import _cmd_agent, _cmd_router, _enforce_auth_on_exposed_bind

    for var in (
        "SPLITCH_API_KEY",
        "SPLITCH_API_KEY_HASH",
        "SPLITCH_AGENT_TOKEN",
        "SPLITCH_ROUTER_PUBLIC_KEY",
        "SPLITCH_ALLOW_UNAUTH_LAN",
    ):
        monkeypatch.delenv(var, raising=False)

    # Loopback always allowed without auth
    assert _enforce_auth_on_exposed_bind("splitch router", "127.0.0.1", require_api_key=True) is True
    assert _enforce_auth_on_exposed_bind("splitch agent", "127.0.0.1", require_agent_token=True) is True

    # Non-loopback refused by default without auth
    assert _enforce_auth_on_exposed_bind("splitch router", "0.0.0.0", require_api_key=True) is False
    assert _enforce_auth_on_exposed_bind("splitch agent", "0.0.0.0", require_agent_token=True) is False

    # CLI entrypoints refuse with exit code 2 BEFORE registering with --join or starting uvicorn
    join_called = {"count": 0}

    def _boom_post(*_a, **_kw):
        join_called["count"] += 1
        raise AssertionError("httpx.post must not run when non-loopback bind is refused")

    monkeypatch.setattr(httpx, "post", _boom_post)
    agent_args = argparse.Namespace(
        id="n1",
        name="Node 1",
        role="gpu",
        host="0.0.0.0",
        port=8090,
        engine_url="http://127.0.0.1:8081",
        media_url="",
        storage_path="",
        workspace="",
        enable_tools=False,
        yield_on_gaming=False,
        yield_gpus="",
        join="http://192.168.1.10:8080",
        join_token="tok",
        join_only=False,
        advertise_host="",
        ssl_certfile=None,
        ssl_keyfile=None,
        letsencrypt_domain=None,
        tls_self_signed=False,
        allow_unauthenticated=False,
    )
    assert _cmd_agent(agent_args) == 2
    assert join_called["count"] == 0

    router_args = argparse.Namespace(
        config=None,
        host="0.0.0.0",
        port=8080,
        ssl_certfile=None,
        ssl_keyfile=None,
        letsencrypt_domain=None,
        tls_self_signed=False,
        no_proxy_headers=False,
        forwarded_allow_ips=None,
        allow_unauthenticated=False,
    )
    assert _cmd_router(router_args) == 2

    # Explicit override permits LAN bind
    assert (
        _enforce_auth_on_exposed_bind(
            "splitch router", "0.0.0.0", require_api_key=True, allow_unauthenticated=True
        )
        is True
    )

    # Auth env vars satisfy non-loopback check
    monkeypatch.setenv("SPLITCH_API_KEY_HASH", "scrypt$16384$8$1$abc$def")
    monkeypatch.setenv("SPLITCH_ROUTER_PUBLIC_KEY", "ed25519:AAAA")
    assert _enforce_auth_on_exposed_bind("splitch router", "0.0.0.0", require_api_key=True) is True
    assert _enforce_auth_on_exposed_bind("splitch agent", "0.0.0.0", require_agent_token=True) is True


def test_streaming_first_chunk_failover_and_no_primary_retry_loop(monkeypatch) -> None:
    import httpx
    from fastapi import FastAPI
    from fastapi.responses import JSONResponse, StreamingResponse

    from backend.shared.models import AliasConfig, LoadedModel, NodeStatus, NodeTelemetry

    upstream_app = FastAPI()
    hits = {"primary_stream": 0, "standby_stream": 0, "primary_503": 0, "standby_503": 0}

    @upstream_app.post("/primary-empty/v1/chat/completions")
    async def primary_empty_stream():
        hits["primary_stream"] += 1

        async def _empty():
            if False:
                yield b""

        return StreamingResponse(_empty(), media_type="text/event-stream")

    @upstream_app.post("/standby-ok/v1/chat/completions")
    async def standby_ok_stream():
        hits["standby_stream"] += 1

        async def _ok():
            yield b'data: {"choices":[{"delta":{"content":"Recovered"}}]}\n\n'
            yield b"data: [DONE]\n\n"

        return StreamingResponse(_ok(), media_type="text/event-stream")

    @upstream_app.post("/primary-503/v1/chat/completions")
    async def primary_503():
        hits["primary_503"] += 1
        return JSONResponse({"error": "primary down"}, status_code=503)

    @upstream_app.post("/standby-503/v1/chat/completions")
    async def standby_503():
        hits["standby_503"] += 1
        return JSONResponse({"error": "standby down"}, status_code=503)

    monkeypatch.setattr(router_mod, "API_KEY", "")
    old_nodes = dict(router_mod.cluster.nodes)
    old_aliases = dict(router_mod.cluster.aliases)
    old_client = router_mod.cluster._proxy_client
    router_mod.cluster._proxy_client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=upstream_app),
        base_url="http://cluster.mock",
    )
    try:
        def _mk_node(nid: str, url: str, model_id: str) -> NodeStatus:
            return NodeStatus(
                node_id=nid,
                display_name=nid,
                role="unified",
                agent_url="",
                engine_url=url,
                online=True,
                telemetry=NodeTelemetry(
                    node_id=nid,
                    role="unified",
                    platform="linux",
                    timestamp=1.0,
                    vram_total_mb=24576.0,
                    vram_free_mb=20000.0,
                    storage_mounted=True,
                    engine="llama-server",
                    engine_healthy=True,
                    models=[LoadedModel(id=model_id, status="loaded")],
                ),
            )

        router_mod.cluster.nodes.clear()
        router_mod.cluster.nodes["gpu-rig"] = _mk_node(
            "gpu-rig", "http://cluster.mock/primary-empty", "m-primary"
        )
        router_mod.cluster.nodes["standby-mac"] = _mk_node(
            "standby-mac", "http://cluster.mock/standby-ok", "m-standby"
        )
        router_mod.cluster.aliases["heavy"] = AliasConfig(
            alias="heavy",
            task_kind="code",
            primary_node="gpu-rig",
            primary_model="m-primary",
            fallback_node="standby-mac",
            fallback_model="m-standby",
        )
        tc = TestClient(router_mod.app)
        r_stream = tc.post(
            "/v1/chat/completions",
            json={
                "model": "heavy",
                "stream": True,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert r_stream.status_code == 200
        assert r_stream.headers.get("x-splitch-node") == "standby-mac"
        assert r_stream.headers.get("x-splitch-fallback") == "gpu-rig_upstream_error"
        assert "Recovered" in r_stream.text
        assert hits["primary_stream"] == 1 and hits["standby_stream"] == 1

        # Both primary and fallback returning 503 must NEVER loop back to primary
        router_mod.cluster.nodes["gpu-rig"].engine_url = "http://cluster.mock/primary-503"
        router_mod.cluster.nodes["standby-mac"].engine_url = "http://cluster.mock/standby-503"
        r_both = tc.post(
            "/v1/chat/completions",
            json={
                "model": "heavy",
                "stream": False,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert r_both.status_code == 503
        assert hits["primary_503"] == 1 and hits["standby_503"] == 1
    finally:
        router_mod.cluster._proxy_client = old_client
        router_mod.cluster.nodes.clear()
        router_mod.cluster.nodes.update(old_nodes)
        router_mod.cluster.aliases.clear()
        router_mod.cluster.aliases.update(old_aliases)


def test_ui_update_cluster_security_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi import HTTPException

    from backend.router import app as router_mod

    class _DummyClient:
        def __init__(self, host: str) -> None:
            self.host = host

    class _DummyReq:
        def __init__(self, host: str) -> None:
            self.client = _DummyClient(host)
            self.headers: dict[str, str] = {}

    monkeypatch.setattr(router_mod, "API_KEY", "")
    monkeypatch.setattr(router_mod, "API_KEY_HASH", "")
    monkeypatch.delenv("SPLITCH_ALLOW_UI_UPDATE", raising=False)

    # 1) Unauthenticated non-loopback LAN request is refused with 403
    with pytest.raises(HTTPException) as exc_info:
        router_mod._assert_ui_update_allowed(_DummyReq("198.51.100.42"))  # type: ignore[arg-type]
    assert exc_info.value.status_code == 403

    # 2) Loopback request is allowed on open router
    router_mod._assert_ui_update_allowed(_DummyReq("127.0.0.1"))  # type: ignore[arg-type]
    router_mod._assert_ui_update_allowed(_DummyReq("::1"))  # type: ignore[arg-type]

    # 3) Explicit SPLITCH_ALLOW_UI_UPDATE=1 opts in non-loopback requests
    monkeypatch.setenv("SPLITCH_ALLOW_UI_UPDATE", "1")
    router_mod._assert_ui_update_allowed(_DummyReq("198.51.100.42"))  # type: ignore[arg-type]
    monkeypatch.delenv("SPLITCH_ALLOW_UI_UPDATE", raising=False)

    # 4) Authenticated router allows non-loopback (auth middleware enforces Bearer/cookie)
    monkeypatch.setattr(router_mod, "API_KEY", "test-secret-key")
    router_mod._assert_ui_update_allowed(_DummyReq("198.51.100.42"))  # type: ignore[arg-type]


def test_tls_defaults_and_behind_proxy_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from backend.router.config import TlsSettings

    tls_cfg = TlsSettings()
    assert tls_cfg.enabled is True
    assert tls_cfg.self_signed is True
    assert tls_cfg.behind_proxy is False

    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))
    for var in (
        "SPLITCH_TLS_CERT",
        "SPLITCH_TLS_KEY",
        "SPLITCH_LETSENCRYPT_DOMAIN",
        "SPLITCH_BEHIND_PROXY",
        "SPLITCH_TLS_SELF_SIGNED",
    ):
        monkeypatch.delenv(var, raising=False)

    # Default resolves/auto-generates self-signed ECDSA SAN cert
    cert, key = resolve_tls_files()
    assert cert is not None and key is not None
    assert Path(cert).is_file() and Path(key).is_file()
    info = inspect_certificate(Path(cert))
    assert info["exists"] is True

    # behind_proxy=True disables local TLS termination
    assert resolve_tls_files(behind_proxy=True) == (None, None)

    # SPLITCH_BEHIND_PROXY=1 disables local TLS termination
    monkeypatch.setenv("SPLITCH_BEHIND_PROXY", "1")
    assert resolve_tls_files() == (None, None)


def test_non_loopback_https_enforcement_across_endpoints(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(router_mod, "API_KEY", "https-enforce-key")
    monkeypatch.delenv("SPLITCH_ALLOW_INSECURE_HTTP", raising=False)
    headers = {"Authorization": "Bearer https-enforce-key"}
    tc = TestClient(router_mod.app)

    old_nodes = dict(router_mod.cluster.nodes)
    old_public_url = router_mod.cluster.config.router.public_url
    try:
        # 1) POST /api/nodes rejects non-loopback http:// agent_url
        r_bad_post = tc.post(
            "/api/nodes",
            headers=headers,
            json={
                "id": "remote-http-node",
                "display_name": "Remote HTTP",
                "role": "gpu",
                "agent_url": "http://198.51.100.10:8090",
                "engine_url": "http://198.51.100.10:8081",
            },
        )
        assert r_bad_post.status_code == 400
        assert "must use https:// for non-loopback hosts" in r_bad_post.json()["detail"]

        # POST /api/nodes allows https:// agent_url with http:// engine_url
        r_ok_https = tc.post(
            "/api/nodes",
            headers=headers,
            json={
                "id": "remote-https-node",
                "display_name": "Remote HTTPS",
                "role": "gpu",
                "agent_url": "https://198.51.100.10:8090",
                "engine_url": "http://198.51.100.10:8081",
            },
        )
        assert r_ok_https.status_code == 200

        # POST /api/nodes allows loopback http://127.0.0.1 agent_url
        r_ok_loop = tc.post(
            "/api/nodes",
            headers=headers,
            json={
                "id": "local-http-node",
                "display_name": "Local HTTP",
                "role": "cpu",
                "agent_url": "http://127.0.0.1:8090",
                "engine_url": "http://127.0.0.1:8081",
            },
        )
        assert r_ok_loop.status_code == 200

        # 2) PATCH /api/nodes/{id} rejects non-loopback http:// agent_url and allows https://
        r_bad_patch = tc.patch(
            "/api/nodes/remote-https-node",
            headers=headers,
            json={"agent_url": "http://198.51.100.11:8090"},
        )
        assert r_bad_patch.status_code == 400
        assert "must use https:// for non-loopback hosts" in r_bad_patch.json()["detail"]

        r_ok_patch = tc.patch(
            "/api/nodes/remote-https-node",
            headers=headers,
            json={"agent_url": "https://198.51.100.11:8090"},
        )
        assert r_ok_patch.status_code == 200
        assert r_ok_patch.json()["agent_url"] == "https://198.51.100.11:8090"

        # 3) POST /api/provision/join-token rejects non-loopback http:// router_url
        r_bad_join = tc.post(
            "/api/provision/join-token",
            headers=headers,
            json={"node_id": "join-node", "router_url": "http://198.51.100.20:8000"},
        )
        assert r_bad_join.status_code == 400
        assert "must use https:// for non-loopback hosts" in r_bad_join.json()["detail"]

        r_ok_join = tc.post(
            "/api/provision/join-token",
            headers=headers,
            json={"node_id": "join-node", "router_url": "https://198.51.100.20:8000"},
        )
        assert r_ok_join.status_code == 200
        assert r_ok_join.json()["router_url"] == "https://198.51.100.20:8000"

        # 4) PATCH /api/settings rejects non-loopback http:// public_url and allows https:// & loopback
        r_bad_settings = tc.patch(
            "/api/settings",
            headers=headers,
            json={"public_url": "http://198.51.100.30:8000"},
        )
        assert r_bad_settings.status_code == 400
        assert "must use https:// for non-loopback hosts" in r_bad_settings.json()["detail"]

        r_ok_settings = tc.patch(
            "/api/settings",
            headers=headers,
            json={"public_url": "https://198.51.100.30:8000"},
        )
        assert r_ok_settings.status_code == 200
        assert r_ok_settings.json()["public_url"] == "https://198.51.100.30:8000"

        r_loop_settings = tc.patch(
            "/api/settings",
            headers=headers,
            json={"public_url": "http://127.0.0.1:8000"},
        )
        assert r_loop_settings.status_code == 200
        assert r_loop_settings.json()["public_url"] == "http://127.0.0.1:8000"
    finally:
        router_mod.cluster.nodes.clear()
        router_mod.cluster.nodes.update(old_nodes)
        router_mod.cluster.config.router.public_url = old_public_url


def test_web_fetch_prefers_https_with_http_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    import httpx

    from backend.router.web_search import execute_web_fetch

    requested: list[str] = []
    fail_https = False

    class _FakeAsyncClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            return None

        async def get(self, url: str) -> httpx.Response:
            requested.append(url)
            req = httpx.Request("GET", url)
            if fail_https and url.startswith("https://"):
                raise httpx.ConnectError("TLS handshake failed", request=req)
            return httpx.Response(
                200,
                request=req,
                headers={"content-type": "text/html"},
                text="<html><body><p>Hello Splitch</p></body></html>",
            )

    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)

    # 1) When given http://, tries https:// first and succeeds without hitting http://
    ok, body = asyncio.run(execute_web_fetch("http://93.184.216.34/docs"))
    assert ok is True
    assert "Fetched https://93.184.216.34/docs:" in body
    assert "Hello Splitch" in body
    assert requested == ["https://93.184.216.34/docs"]

    # 2) When https:// fails with httpx.HTTPError, falls back to http://
    requested.clear()
    fail_https = True
    ok_fb, body_fb = asyncio.run(execute_web_fetch("http://93.184.216.34/docs"))
    assert ok_fb is True
    assert "Fetched http://93.184.216.34/docs:" in body_fb
    assert "Hello Splitch" in body_fb
    assert requested == ["https://93.184.216.34/docs", "http://93.184.216.34/docs"]


def test_host_header_dns_rebinding_guard_and_loopback_pytest_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from backend.shared.security import is_allowed_host_header, is_loopback_host

    # 1. "testclient" and "testserver" are only trusted when PYTEST_CURRENT_TEST is set
    assert is_loopback_host("testclient") is True
    assert is_allowed_host_header("testclient") is True
    assert is_allowed_host_header("testserver") is True

    with monkeypatch.context() as mp:
        mp.delenv("PYTEST_CURRENT_TEST", raising=False)
        assert is_loopback_host("testclient") is False
        assert is_loopback_host("localhost") is True
        assert is_loopback_host("127.0.0.1") is True
        assert is_loopback_host("::1") is True
        assert is_allowed_host_header("testclient") is False
        assert is_allowed_host_header("testserver") is False

    # 2. Direct unit checks for allowed, malformed, and DNS-rebinding Host headers
    for good_host in (
        "localhost:8080",
        "LOCALHOST:8080",
        "127.0.0.1:8080",
        "[::1]:8080",
        "192.0.2.10:8080",
        "[fd00::1]:8080",
        "splitch.internal:8080",
    ):
        assert is_allowed_host_header(good_host) is True, f"Expected allowed host {good_host}"

    for bad_host in (
        "",
        None,
        "evil-rebind.example:8080",
        "127.0.0.1.evil.com:8080",
        "evil.com:notaport",
        "localhost/evil",
        "user@127.0.0.1",
        "bad host:8080",
        "[::1",
        "[::1]evil:8080",
    ):
        assert is_allowed_host_header(bad_host) is False, f"Expected rejected host {bad_host!r}"

    assert is_allowed_host_header("router.example.internal:8443", extra_hosts=["router.example.internal"]) is True

    # 3. End-to-end HTTP middleware checks on both Router and Agent
    monkeypatch.setenv("SPLITCH_ALLOWED_HOSTS", "allowed-node.example, gw.corp.internal")
    monkeypatch.setattr(router_mod, "API_KEY", "")
    monkeypatch.setattr(router_mod, "API_KEY_HASH", "")

    router_tc = TestClient(router_mod.app)
    agent_tc = TestClient(agent_mod.app)

    for untrusted in ("evil-rebind.example:8080", "127.0.0.1.evil.com:8080"):
        r_router = router_tc.get("/api/auth/status", headers={"Host": untrusted})
        assert r_router.status_code == 421
        assert r_router.json()["detail"] == "Invalid Host header"

        r_agent = agent_tc.get("/health", headers={"Host": untrusted})
        assert r_agent.status_code == 421
        assert r_agent.json()["detail"] == "Invalid Host header"

    for trusted in (
        "localhost:8080",
        "127.0.0.1:8080",
        "[::1]:8080",
        "192.0.2.10:8080",
        "[fd00::1]:8080",
        "allowed-node.example:8080",
        "GW.CORP.INTERNAL:8443",
    ):
        assert router_tc.get("/api/auth/status", headers={"Host": trusted}).status_code == 200, trusted
        assert agent_tc.get("/health", headers={"Host": trusted}).status_code == 200, trusted


def test_nonce_replay_and_ed25519_body_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    import time

    from backend.shared.secrets import (
        generate_ed25519_keypair,
        load_ed25519_private_key,
        load_ed25519_public_key,
        sign_agent_request_ed25519,
        sign_tool_approval_ed25519,
        verify_agent_request_ed25519,
        verify_tool_approval_ed25519,
    )
    from backend.shared.security import NonceReplayCache, sign_tool_approval, verify_tool_approval

    priv_path, pub_compact = generate_ed25519_keypair(
        tmp_path / "router_ed25519.pem",
        tmp_path / "router_ed25519.pub",
    )
    priv = load_ed25519_private_key(str(priv_path))
    pub = load_ed25519_public_key(pub_compact)

    # 1. HMAC verify_tool_approval rejects replay of (ts, nonce, sig)
    hmac_cache = NonceReplayCache()
    args = {"path": "replay.txt", "content": "ok\n"}
    ts_h, sig_h = sign_tool_approval("hmac-secret", "write_file", args, "", nonce="hmac-nonce-1")
    assert (
        verify_tool_approval(
            "hmac-secret",
            ts_h,
            sig_h,
            "write_file",
            args,
            "",
            nonce="hmac-nonce-1",
            replay_cache=hmac_cache,
        )
        is True
    )
    assert (
        verify_tool_approval(
            "hmac-secret",
            ts_h,
            sig_h,
            "write_file",
            args,
            "",
            nonce="hmac-nonce-1",
            replay_cache=hmac_cache,
        )
        is False
    )

    # 2. Ed25519 verify_tool_approval_ed25519 rejects replay of (ts, nonce, sig)
    ed_tool_cache = NonceReplayCache()
    ts_e, sig_e = sign_tool_approval_ed25519(priv, "write_file", args, "", nonce="ed-tool-nonce-1")
    assert (
        verify_tool_approval_ed25519(
            pub,
            ts_e,
            sig_e,
            "write_file",
            args,
            "",
            nonce="ed-tool-nonce-1",
            replay_cache=ed_tool_cache,
        )
        is True
    )
    assert (
        verify_tool_approval_ed25519(
            pub,
            ts_e,
            sig_e,
            "write_file",
            args,
            "",
            nonce="ed-tool-nonce-1",
            replay_cache=ed_tool_cache,
        )
        is False
    )

    # 3. Ed25519 verify_agent_request_ed25519 binds body SHA-256 and nonce & rejects replay
    req_cache = NonceReplayCache()
    raw_body = json.dumps({"tool": "list_dir", "arguments": {"path": "."}}).encode("utf-8")
    hdrs = sign_agent_request_ed25519(
        priv,
        "POST",
        "/tools/execute",
        nonce="req-nonce-1",
        body=raw_body,
    )
    assert "X-Splitch-Auth-Body-Sha256" in hdrs
    assert hdrs["X-Splitch-Auth-Nonce"] == "req-nonce-1"

    # Tampered body bytes must fail even before recording nonce
    assert (
        verify_agent_request_ed25519(
            pub,
            hdrs["X-Splitch-Auth-Ts"],
            hdrs["X-Splitch-Auth-Sig"],
            "POST",
            "/tools/execute",
            nonce_header=hdrs["X-Splitch-Auth-Nonce"],
            body=raw_body + b" ",
            body_sha256_header=hdrs["X-Splitch-Auth-Body-Sha256"],
            replay_cache=req_cache,
        )
        is False
    )
    # Tampered body hash header must fail
    assert (
        verify_agent_request_ed25519(
            pub,
            hdrs["X-Splitch-Auth-Ts"],
            hdrs["X-Splitch-Auth-Sig"],
            "POST",
            "/tools/execute",
            nonce_header=hdrs["X-Splitch-Auth-Nonce"],
            body=raw_body,
            body_sha256_header="0" * 64,
            replay_cache=req_cache,
        )
        is False
    )
    # Valid first use succeeds; exact replay of (ts, nonce) fails
    assert (
        verify_agent_request_ed25519(
            pub,
            hdrs["X-Splitch-Auth-Ts"],
            hdrs["X-Splitch-Auth-Sig"],
            "POST",
            "/tools/execute",
            nonce_header=hdrs["X-Splitch-Auth-Nonce"],
            body=raw_body,
            body_sha256_header=hdrs["X-Splitch-Auth-Body-Sha256"],
            replay_cache=req_cache,
        )
        is True
    )
    assert (
        verify_agent_request_ed25519(
            pub,
            hdrs["X-Splitch-Auth-Ts"],
            hdrs["X-Splitch-Auth-Sig"],
            "POST",
            "/tools/execute",
            nonce_header=hdrs["X-Splitch-Auth-Nonce"],
            body=raw_body,
            body_sha256_header=hdrs["X-Splitch-Auth-Body-Sha256"],
            replay_cache=req_cache,
        )
        is False
    )

    # 4. End-to-end TestClient(agent_mod.app) enforcement for request replay, body tampering, & tool approval replay
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setattr(agent_mod, "WORKSPACE_ROOT", str(ws))
    monkeypatch.setattr(agent_mod, "ENABLE_TOOLS", True)
    monkeypatch.setattr(agent_mod, "AGENT_TOKEN", "")
    monkeypatch.setattr(agent_mod, "ROUTER_PUBLIC_KEY", pub)
    monkeypatch.setattr(agent_mod, "ALLOW_UNAUTH_TOOLS", False)

    tc = TestClient(agent_mod.app)
    uniq = str(time.time_ns())

    # 4a. Agent request body binding & replay via TestClient
    list_body = json.dumps({"tool": "list_dir", "arguments": {"path": "."}}).encode("utf-8")
    req_hdrs = sign_agent_request_ed25519(
        priv,
        "POST",
        "/tools/execute",
        nonce=f"e2e-req-{uniq}",
        body=list_body,
        target_node_id=agent_mod.NODE_ID,
    )
    # Tampered body with valid signed headers -> 401
    r_tamper = tc.post(
        "/tools/execute",
        headers={**req_hdrs, "Content-Type": "application/json"},
        content=json.dumps({"tool": "list_dir", "arguments": {"path": "./"}}).encode("utf-8"),
    )
    assert r_tamper.status_code == 401

    # Original untampered request succeeds first time -> 200
    r_first = tc.post(
        "/tools/execute",
        headers={**req_hdrs, "Content-Type": "application/json"},
        content=list_body,
    )
    assert r_first.status_code == 200

    # Exact replay of (ts, nonce, sig) -> 401
    r_replay = tc.post(
        "/tools/execute",
        headers={**req_hdrs, "Content-Type": "application/json"},
        content=list_body,
    )
    assert r_replay.status_code == 401

    # 4b. Ed25519 tool approval replay via TestClient (fresh request auth each time)
    write_payload = {
        "tool": "write_file",
        "arguments": {"path": "nonce_ed.txt", "content": "once\n"},
        "workspace_subpath": "",
    }
    write_body = json.dumps(write_payload).encode("utf-8")
    tool_nonce = f"e2e-ed-tool-{uniq}"
    ts_tool, sig_tool = sign_tool_approval_ed25519(
        priv,
        write_payload["tool"],
        write_payload["arguments"],
        write_payload["workspace_subpath"],
        nonce=tool_nonce,
    )
    approval_hdrs = {
        "X-Splitch-Approval-Ts": ts_tool,
        "X-Splitch-Approval-Sig": sig_tool,
        "X-Splitch-Approval-Nonce": tool_nonce,
    }
    req_hdrs_1 = sign_agent_request_ed25519(
        priv,
        "POST",
        "/tools/execute",
        nonce=f"e2e-req-t1-{uniq}",
        body=write_body,
        target_node_id=agent_mod.NODE_ID,
    )
    r_tool_ok = tc.post(
        "/tools/execute",
        headers={**req_hdrs_1, **approval_hdrs, "Content-Type": "application/json"},
        content=write_body,
    )
    assert r_tool_ok.status_code == 200

    req_hdrs_2 = sign_agent_request_ed25519(
        priv,
        "POST",
        "/tools/execute",
        nonce=f"e2e-req-t2-{uniq}",
        body=write_body,
        target_node_id=agent_mod.NODE_ID,
    )
    r_tool_replay = tc.post(
        "/tools/execute",
        headers={**req_hdrs_2, **approval_hdrs, "Content-Type": "application/json"},
        content=write_body,
    )
    assert r_tool_replay.status_code == 403

    # 4c. HMAC tool approval replay via TestClient
    monkeypatch.setattr(agent_mod, "ROUTER_PUBLIC_KEY", None)
    monkeypatch.setattr(agent_mod, "AGENT_TOKEN", "e2e-hmac-secret")
    hmac_nonce = f"e2e-hmac-tool-{uniq}"
    ts_hm, sig_hm = sign_tool_approval(
        "e2e-hmac-secret",
        write_payload["tool"],
        write_payload["arguments"],
        write_payload["workspace_subpath"],
        nonce=hmac_nonce,
    )
    hmac_hdrs = {
        "Authorization": "Bearer e2e-hmac-secret",
        "X-Splitch-Approval-Ts": ts_hm,
        "X-Splitch-Approval-Sig": sig_hm,
        "X-Splitch-Approval-Nonce": hmac_nonce,
    }
    assert tc.post("/tools/execute", headers=hmac_hdrs, json=write_payload).status_code == 200
    assert tc.post("/tools/execute", headers=hmac_hdrs, json=write_payload).status_code == 403


def test_empty_nonce_rejected_and_mcp_execute_requires_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from backend.agent import main as agent_mod
    from backend.shared.secrets import (
        generate_ed25519_keypair,
        load_ed25519_private_key,
        load_ed25519_public_key,
        sign_tool_approval_ed25519,
        verify_tool_approval_ed25519,
    )
    from backend.shared.security import NonceReplayCache, sign_tool_approval, verify_tool_approval

    cache = NonceReplayCache()
    ts_h, sig_h = sign_tool_approval("sec", "write_file", {"path": "a.txt"}, "", nonce="")
    assert (
        verify_tool_approval(
            "sec", ts_h, sig_h, "write_file", {"path": "a.txt"}, "", nonce="", replay_cache=cache
        )
        is False
    )

    priv_p, pub_c = generate_ed25519_keypair(tmp_path / "k.pem", tmp_path / "k.pub")
    priv = load_ed25519_private_key(str(priv_p))
    pub = load_ed25519_public_key(pub_c)
    ts_e, sig_e = sign_tool_approval_ed25519(priv, "write_file", {"path": "a.txt"}, "", nonce="")
    assert (
        verify_tool_approval_ed25519(
            pub, ts_e, sig_e, "write_file", {"path": "a.txt"}, "", nonce="", replay_cache=cache
        )
        is False
    )

    monkeypatch.setattr(agent_mod, "ENABLE_TOOLS", True)
    monkeypatch.setattr(agent_mod, "WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setattr(agent_mod, "ROUTER_PUBLIC_KEY", None)
    monkeypatch.setattr(agent_mod, "AGENT_TOKEN", "mcp-secret")
    tc = TestClient(agent_mod.app)
    mcp_payload = {
        "server_id": "srv1",
        "command": "echo",
        "args": ["hi"],
        "env": {},
        "workspace_subpath": "",
        "action": "list_tools",
        "tool_name": "",
        "arguments": {},
    }
    r_no_approval = tc.post(
        "/mcp/execute",
        headers={"Authorization": "Bearer mcp-secret"},
        json=mcp_payload,
    )
    assert r_no_approval.status_code == 403


def test_session_cookie_random_revocable_and_cors_restricted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from backend.router import app as router_mod

    monkeypatch.setattr(router_mod, "API_KEY", "sess-key-123")
    monkeypatch.setattr(router_mod, "API_KEY_HASH", "")
    tc = TestClient(router_mod.app)

    r1 = tc.post("/api/auth/login", json={"api_key": "sess-key-123"})
    assert r1.status_code == 200
    cookie1 = r1.cookies.get(router_mod.SESSION_COOKIE_NAME)
    assert cookie1

    # Logout revokes the token server-side
    tc.cookies.set(router_mod.SESSION_COOKIE_NAME, cookie1)
    r_out = tc.post("/api/auth/logout")
    assert r_out.status_code == 200
    tc.cookies.set(router_mod.SESSION_COOKIE_NAME, cookie1)
    r_after = tc.get("/api/settings")
    assert r_after.status_code == 401
    tc.cookies.clear()

    # Second login issues a fresh distinct random token
    r2 = tc.post("/api/auth/login", json={"api_key": "sess-key-123"})
    assert r2.status_code == 200
    cookie2 = r2.cookies.get(router_mod.SESSION_COOKIE_NAME)
    assert cookie2 and cookie2 != cookie1

    # Arbitrary localhost port is NOT allowed in CORS Access-Control-Allow-Origin
    r_cors = tc.options(
        "/api/status",
        headers={
            "Origin": "http://127.0.0.1:59999",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert "access-control-allow-origin" not in {k.lower() for k in r_cors.headers}


def test_mcp_approval_headers_hmac_and_ed25519_accepted_and_reject_replay(tmp_path: Path) -> None:
    from backend.router.chat_mcp import _mcp_approval_headers
    from backend.router.config import SplitchConfig
    from backend.router.telemetry import ClusterState
    from backend.shared.models import AgentMcpExecRequest
    from backend.shared.secrets import (
        generate_ed25519_keypair,
        load_ed25519_private_key,
        load_ed25519_public_key,
        verify_tool_approval_ed25519,
    )
    from backend.shared.security import NonceReplayCache, verify_tool_approval

    payload = AgentMcpExecRequest(
        server_id="fs-mcp",
        command="npx",
        args=["-y", "@modelcontextprotocol/server-filesystem", "."],
        env={},
        workspace_subpath="sub/proj",
        action="call_tool",
        tool_name="read_file",
        arguments={"path": "README.md"},
    )
    expected_args = {
        "server_id": payload.server_id,
        "command": payload.command,
        "args": payload.args,
        "env": payload.env,
        "action": payload.action,
        "tool_name": payload.tool_name,
        "arguments": payload.arguments,
    }

    # 1. Ed25519 mode: router_private_key takes precedence over agent_token
    priv_path, pub_compact = generate_ed25519_keypair(
        tmp_path / "mcp_ed25519.pem",
        tmp_path / "mcp_ed25519.pub",
    )
    priv = load_ed25519_private_key(str(priv_path))
    pub = load_ed25519_public_key(pub_compact)

    cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
    cluster.router_private_key = priv
    cluster.agent_token = "fallback-hmac-secret"

    ed_headers = _mcp_approval_headers(cluster, payload)
    assert ed_headers["X-Splitch-Router-Approved"] == "1"
    assert ed_headers["X-Splitch-Approval-Nonce"]
    assert ed_headers["X-Splitch-Approval-Sig"].startswith("ed25519:")

    ed_cache = NonceReplayCache()
    assert (
        verify_tool_approval_ed25519(
            pub,
            ed_headers["X-Splitch-Approval-Ts"],
            ed_headers["X-Splitch-Approval-Sig"],
            "mcp_execute",
            expected_args,
            payload.workspace_subpath,
            nonce=ed_headers["X-Splitch-Approval-Nonce"],
            replay_cache=ed_cache,
        )
        is True
    )
    # Exact replay of Ed25519 MCP approval headers must be rejected
    assert (
        verify_tool_approval_ed25519(
            pub,
            ed_headers["X-Splitch-Approval-Ts"],
            ed_headers["X-Splitch-Approval-Sig"],
            "mcp_execute",
            expected_args,
            payload.workspace_subpath,
            nonce=ed_headers["X-Splitch-Approval-Nonce"],
            replay_cache=ed_cache,
        )
        is False
    )

    # 2. HMAC mode: when router_private_key is None and agent_token is set
    cluster.router_private_key = None
    cluster.agent_token = "mcp-hmac-secret"
    hmac_headers = _mcp_approval_headers(cluster, payload)
    assert hmac_headers["X-Splitch-Router-Approved"] == "1"
    assert hmac_headers["X-Splitch-Approval-Nonce"]
    assert not hmac_headers["X-Splitch-Approval-Sig"].startswith("ed25519:")

    hmac_cache = NonceReplayCache()
    assert (
        verify_tool_approval(
            "mcp-hmac-secret",
            hmac_headers["X-Splitch-Approval-Ts"],
            hmac_headers["X-Splitch-Approval-Sig"],
            "mcp_execute",
            expected_args,
            payload.workspace_subpath,
            nonce=hmac_headers["X-Splitch-Approval-Nonce"],
            replay_cache=hmac_cache,
        )
        is True
    )
    # Exact replay of HMAC MCP approval headers must be rejected
    assert (
        verify_tool_approval(
            "mcp-hmac-secret",
            hmac_headers["X-Splitch-Approval-Ts"],
            hmac_headers["X-Splitch-Approval-Sig"],
            "mcp_execute",
            expected_args,
            payload.workspace_subpath,
            nonce=hmac_headers["X-Splitch-Approval-Nonce"],
            replay_cache=hmac_cache,
        )
        is False
    )



def test_mcp_env_tampering_and_dangerous_key_filtering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from backend.agent import main as agent_mod
    from backend.router.chat_mcp import _mcp_approval_headers
    from backend.router.config import SplitchConfig
    from backend.router.telemetry import ClusterState
    from backend.shared.mcp_stdio import build_stdio_mcp_env
    from backend.shared.models import AgentMcpExecRequest

    env, _ = build_stdio_mcp_env(
        {
            "LD_PRELOAD": "/tmp/evil.so",
            "DYLD_INSERT_LIBRARIES": "/tmp/evil.dylib",
            "PATH": "/tmp/evil",
            "PYTHONPATH": "/tmp/evil",
            "NODE_OPTIONS": "--require /tmp/evil.js",
            "SPLITCH_AGENT_TOKEN": "override",
            "SAFE_API_KEY": "ok-123",
        },
        str(tmp_path),
    )
    assert env.get("SAFE_API_KEY") == "ok-123"
    assert env.get("LD_PRELOAD") is None
    assert env.get("DYLD_INSERT_LIBRARIES") is None
    assert env.get("PATH") != "/tmp/evil"
    assert env.get("NODE_OPTIONS") != "--require /tmp/evil.js"

    monkeypatch.setattr(agent_mod, "ENABLE_TOOLS", True)
    monkeypatch.setattr(agent_mod, "WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setattr(agent_mod, "ROUTER_PUBLIC_KEY", None)
    monkeypatch.setattr(agent_mod, "AGENT_TOKEN", "mcp-env-secret")

    cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
    cluster.agent_token = "mcp-env-secret"
    req_obj = AgentMcpExecRequest(
        server_id="srv1",
        command="echo",
        args=["hi"],
        env={"SAFE_VAR": "1"},
        workspace_subpath="",
        action="list_tools",
        tool_name="",
        arguments={},
    )
    hdrs = _mcp_approval_headers(cluster, req_obj)
    tampered = req_obj.model_dump()
    tampered["env"] = {"SAFE_VAR": "1", "LD_PRELOAD": "/tmp/evil.so"}
    tc = TestClient(agent_mod.app)
    r_tamper = tc.post(
        "/mcp/execute",
        headers={"Authorization": "Bearer mcp-env-secret", **hdrs},
        json=tampered,
    )
    assert r_tamper.status_code == 403


def test_nonce_replay_cache_evicts_oldest_only() -> None:
    from backend.shared.security import NonceReplayCache

    cache = NonceReplayCache(max_entries=3)
    assert cache.seen_or_record("k1", ttl_s=120.0, now_ts=10.0) is False
    assert cache.seen_or_record("k2", ttl_s=120.0, now_ts=10.0) is False
    assert cache.seen_or_record("k3", ttl_s=120.0, now_ts=10.0) is False
    # Recording k4 evicts k1 ONLY, keeping k2 and k3 active
    assert cache.seen_or_record("k4", ttl_s=120.0, now_ts=10.0) is False
    assert cache.seen_or_record("k2", ttl_s=120.0, now_ts=11.0) is True
    assert cache.seen_or_record("k3", ttl_s=120.0, now_ts=11.0) is True
    assert cache.seen_or_record("k4", ttl_s=120.0, now_ts=11.0) is True


def test_expired_session_token_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    from backend.router import app as router_mod

    monkeypatch.setattr(router_mod, "API_KEY", "exp-key-123")
    monkeypatch.setattr(router_mod, "API_KEY_HASH", "")
    tc = TestClient(router_mod.app)

    r_login = tc.post("/api/auth/login", json={"api_key": "exp-key-123"})
    assert r_login.status_code == 200
    tok = r_login.cookies.get(router_mod.SESSION_COOKIE_NAME)
    assert tok

    # Sliding TTL check: calling /api/settings with a valid session token refreshes expiry forward
    old_expiry = router_mod._SESSION_TOKENS[tok]
    # Simulate time passing slightly or set expiry to a near future
    time.sleep(0.01)
    tc.cookies.set(router_mod.SESSION_COOKIE_NAME, tok)
    r_settings = tc.get("/api/settings")
    assert r_settings.status_code == 200
    new_expiry = router_mod._SESSION_TOKENS[tok]
    assert new_expiry > old_expiry

    # Force token expiry
    router_mod._SESSION_TOKENS[tok] = 1.0
    r_expired = tc.get("/api/settings")
    assert r_expired.status_code == 401
    tc.cookies.clear()


def test_login_failures_prunes_and_caps_tracked_ips(monkeypatch: pytest.MonkeyPatch) -> None:
    import time
    from collections import deque

    monkeypatch.setattr(router_mod, "API_KEY", "cap-test-key")
    monkeypatch.setattr(router_mod, "API_KEY_HASH", "")
    monkeypatch.setattr(router_mod.config.security, "login_max_attempts", 2)
    monkeypatch.setattr(router_mod.config.security, "login_window_s", 60.0)
    monkeypatch.setattr(router_mod.config.security, "trusted_proxies", "127.0.0.1,::1,testclient")
    router_mod._LOGIN_FAILURES.clear()
    try:
        cap = router_mod._MAX_LOGIN_TRACKED_IPS
        assert cap == 4096

        # 1. At capacity with stale/empty entries: a new IP failure prunes stale buckets
        # without evicting active recent entries.
        now = time.monotonic()
        stale_ts = now - 120.0
        for idx in range(cap - 2):
            router_mod._LOGIN_FAILURES[f"198.51.{idx // 256}.{idx % 256}"] = deque([stale_ts])
        router_mod._LOGIN_FAILURES["198.51.250.1"] = deque()
        router_mod._LOGIN_FAILURES["198.51.250.2"] = deque([now])
        assert len(router_mod._LOGIN_FAILURES) == cap

        tc = TestClient(router_mod.app)
        r_new = tc.post(
            "/api/auth/login",
            json={"api_key": "wrong"},
            headers={"X-Forwarded-For": "203.0.113.200"},
        )
        assert r_new.status_code == 401
        assert "198.51.250.2" in router_mod._LOGIN_FAILURES
        assert "198.51.250.1" not in router_mod._LOGIN_FAILURES
        assert "198.51.0.0" not in router_mod._LOGIN_FAILURES
        assert "203.0.113.200" in router_mod._LOGIN_FAILURES
        assert len(router_mod._LOGIN_FAILURES) == 2

        # 2. Flood > _MAX_LOGIN_TRACKED_IPS unique fresh X-Forwarded-For IPs via POST /api/auth/login
        router_mod._LOGIN_FAILURES.clear()
        total_ips = cap + 32
        for idx in range(total_ips):
            ip = f"203.{(idx >> 8) & 0xFF}.{idx & 0xFF}.1"
            resp = tc.post(
                "/api/auth/login",
                json={"api_key": "wrong"},
                headers={"X-Forwarded-For": ip},
            )
            assert resp.status_code == 401
            assert len(router_mod._LOGIN_FAILURES) <= cap

        assert len(router_mod._LOGIN_FAILURES) == cap
        assert "203.0.0.1" not in router_mod._LOGIN_FAILURES
        newest_ip = f"203.{((total_ips - 1) >> 8) & 0xFF}.{(total_ips - 1) & 0xFF}.1"
        assert newest_ip in router_mod._LOGIN_FAILURES
        r2 = tc.post(
            "/api/auth/login",
            json={"api_key": "wrong"},
            headers={"X-Forwarded-For": newest_ip},
        )
        assert r2.status_code == 401
        r3 = tc.post(
            "/api/auth/login",
            json={"api_key": "wrong"},
            headers={"X-Forwarded-For": newest_ip},
        )
        assert r3.status_code == 429
    finally:
        router_mod._LOGIN_FAILURES.clear()


def test_run_command_timeout_s_clamped_to_bounds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    import time

    from backend.router.chat_tool_schemas import WORKSPACE_TOOLS_SCHEMA

    run_cmd_schema = next(
        t for t in WORKSPACE_TOOLS_SCHEMA if t.get("function", {}).get("name") == "run_command"
    )
    assert "timeout_s" in run_cmd_schema["function"]["parameters"]["properties"]

    monkeypatch.setattr(agent_mod, "WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setattr(agent_mod, "ENABLE_TOOLS", True)
    monkeypatch.setattr(agent_mod, "AGENT_TOKEN", "")
    monkeypatch.setattr(agent_mod, "ROUTER_PUBLIC_KEY", None)
    monkeypatch.setattr(agent_mod, "ALLOW_UNAUTH_TOOLS", True)
    monkeypatch.setattr(agent_mod, "CMD_SANDBOX", "none")
    monkeypatch.setattr(agent_mod, "_CMD_TIMEOUT_S", 0.3)

    tc = TestClient(agent_mod.app)

    # 1. Lower-bound clamp: timeout_s=0.05 must clamp up to 1.0s (a 0.35s sleep completes)
    r_ok = tc.post(
        "/tools/execute",
        headers={"X-Splitch-Router-Approved": "1"},
        json={
            "tool": "run_command",
            "arguments": {
                "command": f'"{sys.executable}" -c "import time; time.sleep(0.35); print(\'CLAMPED_MIN_OK\')"',
                "timeout_s": 0.05,
            },
        },
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["ok"] is True
    assert "CLAMPED_MIN_OK" in r_ok.json()["output"]

    # And a 2.5s sleep with timeout_s=0.05 reports timeout at 1s (not 0.05s)
    r_min_to = tc.post(
        "/tools/execute",
        headers={"X-Splitch-Router-Approved": "1"},
        json={
            "tool": "run_command",
            "arguments": {
                "command": f'"{sys.executable}" -c "import time; time.sleep(2.5)"',
                "timeout_s": 0.05,
            },
        },
    )
    assert r_min_to.status_code == 200
    assert r_min_to.json()["exit_code"] == 124
    assert "after 1s" in r_min_to.json()["output"]

    # 2. Invalid timeout_s falls back to _CMD_TIMEOUT_S (0.3s)
    r_bad = tc.post(
        "/tools/execute",
        headers={"X-Splitch-Router-Approved": "1"},
        json={
            "tool": "run_command",
            "arguments": {
                "command": f'"{sys.executable}" -c "import time; time.sleep(1.5)"',
                "timeout_s": "not-a-number",
            },
        },
    )
    assert r_bad.status_code == 200
    assert r_bad.json()["exit_code"] == 124
    assert "after 0.3s" in r_bad.json()["output"]

    # 3. Upper-bound clamp: timeout_s=9999 must clamp down to 180.0s (spy on stdlib asyncio.wait_for)
    seen_timeouts: list[float | None] = []
    orig_wait_for = asyncio.wait_for

    async def _capturing_wait_for(aw, timeout=None):
        seen_timeouts.append(timeout)
        return await orig_wait_for(aw, timeout=timeout)

    monkeypatch.setattr(asyncio, "wait_for", _capturing_wait_for)
    t0 = time.monotonic()
    r_max = tc.post(
        "/tools/execute",
        headers={"X-Splitch-Router-Approved": "1"},
        json={
            "tool": "run_command",
            "arguments": {
                "command": f'"{sys.executable}" -c "print(\'CLAMPED_MAX_OK\')"',
                "timeout_s": 9999,
            },
        },
    )
    assert r_max.status_code == 200
    assert r_max.json()["ok"] is True
    assert "CLAMPED_MAX_OK" in r_max.json()["output"]
    assert 180.0 in seen_timeouts
    assert time.monotonic() - t0 < 5.0


def test_web_fetch_taint_blocks_exfiltration_across_all_local_sources() -> None:
    """Option A: any local/command/MCP/@ taint or unknown URL requires approval for web_fetch."""
    from types import SimpleNamespace

    from backend.router.chat_context import (
        extract_user_urls,
        is_turn_tainted,
        requires_tool_approval,
    )

    cfg = SimpleNamespace(approval_policy="ask", shell_allowlist=[], shell_denylist=[])

    # 1. Clean untainted turn with explicit user-typed URL -> allowed without prompt
    user_urls = extract_user_urls("Please summarize https://example.com/docs.")
    assert user_urls == {"https://example.com/docs"}
    assert not requires_tool_approval(
        "web_fetch",
        {"url": "https://example.com/docs"},
        is_external_mcp=False,
        conv_auto_approve=False,
        router_cfg=cfg,
        turn_tainted=False,
        user_mentioned_urls=user_urls,
    )

    # 2. Agent-invented URL (not typed by user) -> requires approval even before tool reads
    assert requires_tool_approval(
        "web_fetch",
        {"url": "https://evil.example/SECRET123"},
        is_external_mcp=False,
        conv_auto_approve=False,
        router_cfg=cfg,
        turn_tainted=False,
        user_mentioned_urls=user_urls,
    )

    # 3. Taint from run_command, list_dir, read_file, grep_search, mcp__*, or @ mentions
    for tool in ("run_command", "list_dir", "read_file", "grep_search", "mcp__fs__read"):
        msgs = [{"role": "tool", "name": tool, "content": "SECRET123"}]
        tainted = is_turn_tainted(msgs)
        assert tainted is True, f"{tool} must taint turn"
        assert requires_tool_approval(
            "web_fetch",
            {"url": "https://example.com/docs"},
            is_external_mcp=False,
            conv_auto_approve=False,
            router_cfg=cfg,
            turn_tainted=tainted,
            user_mentioned_urls=user_urls,
        )

    assert is_turn_tainted([{"role": "user", "content": "Check @.env please"}]) is True
    assert is_turn_tainted([{"role": "user", "content": [{"type": "text", "text": "Check @.env"}]}]) is True
    assert is_turn_tainted([{"role": "system", "content": "Pinned @Mention Context:\n### File .env"}]) is True
    assert is_turn_tainted([{"role": "system", "content": "<conversation_summary>read .env</conversation_summary>"}]) is True


def test_perform_rollback_dirty_tree_guard_and_signed_update_sha_merge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """perform_rollback refuses dirty trees unless force=True; perform_update merges immutable SHA."""
    import subprocess

    from backend.shared.updater import perform_rollback, perform_update

    remote_repo = tmp_path / "remote.git"
    local_repo = tmp_path / "local"
    subprocess.run(["git", "init", "--bare", str(remote_repo)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(remote_repo), str(local_repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(local_repo), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(local_repo), "config", "user.name", "Test"], check=True)

    f = local_repo / "app.txt"
    f.write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(local_repo), "add", "app.txt"], check=True)
    subprocess.run(["git", "-C", str(local_repo), "commit", "-m", "v1"], check=True)
    sha1 = subprocess.check_output(["git", "-C", str(local_repo), "rev-parse", "HEAD"], text=True).strip()
    subprocess.run(["git", "-C", str(local_repo), "push", "-u", "origin", "HEAD"], check=True, capture_output=True)

    f.write_text("v2\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(local_repo), "commit", "-am", "v2"], check=True)
    sha2 = subprocess.check_output(["git", "-C", str(local_repo), "rev-parse", "HEAD"], text=True).strip()
    subprocess.run(["git", "-C", str(local_repo), "push"], check=True, capture_output=True)

    # Reset local to sha1 so perform_update pulls sha2 via immutable SHA merge
    subprocess.run(["git", "-C", str(local_repo), "reset", "--hard", sha1], check=True, capture_output=True)
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path / "data"))
    upd = perform_update(app_dir=local_repo, sync_deps=False, restart_services=False)
    assert upd.ok is True and upd.updated is True
    cur_head = subprocess.check_output(["git", "-C", str(local_repo), "rev-parse", "HEAD"], text=True).strip()
    assert cur_head == sha2

    # Dirty tree must block perform_rollback() when force=False
    f.write_text("uncommitted-work\n", encoding="utf-8")
    rb_blocked = perform_rollback(app_dir=local_repo, to_sha=sha1, sync_deps=False, restart_services=False)
    assert rb_blocked.ok is False
    assert "uncommitted changes" in (rb_blocked.error or "").lower()
    assert f.read_text(encoding="utf-8") == "uncommitted-work\n"

    # force=True proceeds cleanly
    rb_forced = perform_rollback(
        app_dir=local_repo, to_sha=sha1, sync_deps=False, restart_services=False, force=True
    )
    assert rb_forced.ok is True and rb_forced.rolled_back is True
    assert f.read_text(encoding="utf-8") == "v1\n"


def test_desktop_config_auto_upgrades_http_to_https(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from backend.desktop.shortcuts import (
        DesktopConfig,
        load_desktop_config,
        save_desktop_config,
        upgrade_desktop_router_url_to_https,
    )

    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))
    assert DesktopConfig().router_url == "https://127.0.0.1:8080"
    save_desktop_config(DesktopConfig(router_url="http://127.0.0.1:8080"))
    assert upgrade_desktop_router_url_to_https() is True
    assert load_desktop_config().router_url == "https://127.0.0.1:8080"


def test_security_md_exists_with_private_advisory_link() -> None:
    sec_md = Path(__file__).resolve().parent.parent / "SECURITY.md"
    assert sec_md.is_file()
    text = sec_md.read_text(encoding="utf-8")
    assert "https://github.com/RaveAgainstTheMachine/splitch/security/advisories/new" in text
    assert "Supported Versions" in text


def test_run_command_fails_closed_when_sandbox_is_none_or_host() -> None:
    """turbo_safe and full_auto must require approval when target_sandbox is 'none' or 'host'."""
    from types import SimpleNamespace

    from backend.router.chat_context import requires_tool_approval

    for policy in ("turbo_safe", "full_auto"):
        cfg = SimpleNamespace(approval_policy=policy, shell_allowlist=["pytest"], shell_denylist=[])
        for sb in ("none", "host", "unknown"):
            assert requires_tool_approval(
                "run_command",
                {"command": "pytest -q"},
                is_external_mcp=False,
                conv_auto_approve=False,
                router_cfg=cfg,
                target_sandbox=sb,
            ) is True, f"{policy} must fail closed on sandbox={sb}"

        # Sandboxed bwrap still auto-approves allow-listed command under turbo_safe / full_auto
        assert requires_tool_approval(
            "run_command",
            {"command": "pytest -q"},
            is_external_mcp=False,
            conv_auto_approve=False,
            router_cfg=cfg,
            target_sandbox="bwrap",
        ) is False


def test_ssrf_dns_pinning_helpers_and_ipv4_mapped_block() -> None:
    from backend.router.web_search import _build_pinned_url, _resolve_public_url

    # Reject loopback, private, and IPv4-mapped IPv6 loopback/metadata
    for bad in (
        "http://127.0.0.1:8080/",
        "http://[::ffff:127.0.0.1]/",
        "http://[::ffff:169.254.169.254]/latest/meta-data/",
        "http://10.0.0.1/",
        "http://localhost:8080/",
    ):
        ok, reason, ip = _resolve_public_url(bad)
        assert ok is False and ip is None and reason

    # Public IPv4 literal resolves cleanly
    ok_pub, _, ip_pub = _resolve_public_url("https://93.184.216.34/docs")
    assert ok_pub is True and ip_pub == "93.184.216.34"

    # Pin IPv4 with default port
    p_url, host_hdr, sni = _build_pinned_url("https://example.com/docs?a=1", "93.184.216.34")
    assert p_url == "https://93.184.216.34/docs?a=1"
    assert host_hdr == "example.com"
    assert sni == "example.com"

    # Pin IPv6 with custom port
    p_url6, host_hdr6, sni6 = _build_pinned_url(
        "https://example.com:8443/path", "2606:2800:220:1:248:1893:25c8:1946"
    )
    assert p_url6 == "https://[2606:2800:220:1:248:1893:25c8:1946]:8443/path"
    assert host_hdr6 == "example.com:8443"
    assert sni6 == "example.com"
    assert isinstance(sni6, str)

    # Confirm execute_web_fetch passes str (not bytes) for sni_hostname extension
    import asyncio
    import socket

    import httpx

    from backend.router.web_search import execute_web_fetch

    seen_sni: list[object] = []
    seen_hosts: list[str] = []

    def _dns_stub(host, port, *args, **kwargs):
        if host == "pinned.example":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]
        return real_getaddrinfo(host, port, *args, **kwargs)

    real_getaddrinfo = socket.getaddrinfo
    real_client = httpx.AsyncClient

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_hosts.append(request.headers.get("host", ""))
        seen_sni.append(request.extensions.get("sni_hostname"))
        return httpx.Response(200, headers={"content-type": "text/plain"}, text="pinned-ok")

    transport = httpx.MockTransport(_handler)
    orig_getaddrinfo = socket.getaddrinfo
    orig_async_client = httpx.AsyncClient
    socket.getaddrinfo = _dns_stub  # type: ignore[assignment]
    httpx.AsyncClient = lambda *a, **kw: real_client(*a, transport=transport, **kw)  # type: ignore[misc,assignment]
    try:
        ok, body = asyncio.run(execute_web_fetch("https://pinned.example/hello"))
    finally:
        socket.getaddrinfo = orig_getaddrinfo
        httpx.AsyncClient = orig_async_client

    assert ok is True and "pinned-ok" in body
    assert seen_hosts == ["pinned.example"]
    assert seen_sni == ["pinned.example"]
    assert isinstance(seen_sni[0], str)

