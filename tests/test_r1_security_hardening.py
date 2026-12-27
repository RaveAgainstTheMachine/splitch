"""Independent spec-first adversarial acceptance tests for Splitch R1 (v0.72.8).

Covers:
  - R1-1: Vault temp-file symlink escape (`vault_write_sync`, `vault_add_todo_sync`).
  - R1-2: `vault_write` / `vault_add_todo` always require approval under `auto_edits` & `turbo_safe`.
  - R1-3: Tainted `web_search` approval gate & `is_tainting_tool("web_search")`.
  - R1-4: Cross-OS sandbox env scrubbing (`build_scrubbed_sandbox_env`, live shell, Win32 env block).
  - R1-5: Node-bound agent certificate SANs (`build_node_san_list`, `sign_agent_csr`, router routes).
  - R1-6: Fail-closed KV import & cross-node `migrate_kv_snapshot` verification.
  - R1-7: Windows AppContainer fail-closed `icacls` ACL helper & Job Object / ResumeThread checks.

Zero internal mocks: uses real `os.symlink`, real `PATH` shims, real `cryptography.x509`,
real `TestClient`, real `backend.agent.main:app`, and real ephemeral loopback `uvicorn` servers.
"""

from __future__ import annotations

import ast
import base64
import ctypes
import hashlib
import inspect
import os
import socket
import stat
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.agent import kv_routes, win_sandbox
from backend.agent import main as agent_main
from backend.agent import tools as agent_tools
from backend.router import app as router_mod
from backend.router.chat_context import (
    is_tainting_tool,
    is_turn_tainted,
    requires_tool_approval,
)
from backend.router.config import RouterSettings, SplitchConfig
from backend.router.kv_api import migrate_kv_snapshot
from backend.router.telemetry import ClusterState
from backend.router.vault_kb import vault_add_todo_sync, vault_write_sync
from backend.shared.models import LoadedModel, NodeStatus, NodeTelemetry
from backend.shared.security import sign_tool_approval
from backend.shared.tls import ensure_cluster_ca, sign_agent_csr

# ── Shared Helpers ───────────────────────────────────────────────────────────


def _verify_signed_by(leaf_cert: x509.Certificate, ca_cert: x509.Certificate) -> None:
    pub = ca_cert.public_key()
    assert isinstance(pub, ec.EllipticCurvePublicKey)
    hash_alg = leaf_cert.signature_hash_algorithm
    assert hash_alg is not None
    pub.verify(leaf_cert.signature, leaf_cert.tbs_certificate_bytes, ec.ECDSA(hash_alg))


def _make_csr(
    *,
    cn: str = "worker-node",
    dns_names: list[str] | None = None,
    ips: list[str] | None = None,
) -> str:
    import ipaddress

    key = ec.generate_private_key(ec.SECP256R1())
    sans: list[x509.GeneralName] = [x509.DNSName(d) for d in (dns_names or [])]
    sans.extend(x509.IPAddress(ipaddress.ip_address(ip)) for ip in (ips or []))
    builder = x509.CertificateSigningRequestBuilder().subject_name(
        x509.Name(
            [
                x509.NameAttribute(NameOID.COMMON_NAME, cn),
                x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Splitch Local AI"),
            ]
        )
    )
    if sans:
        builder = builder.add_extension(x509.SubjectAlternativeName(sans), critical=False)
    csr = builder.sign(key, hashes.SHA256())
    return csr.public_bytes(serialization.Encoding.PEM).decode("utf-8")


def _tamper_csr_signature(csr_pem: str) -> str:
    csr = x509.load_pem_x509_csr(csr_pem.encode("utf-8"))
    der = bytearray(csr.public_bytes(serialization.Encoding.DER))
    der[-3] ^= 0xFF
    b64 = base64.encodebytes(bytes(der)).decode("ascii")
    return f"-----BEGIN CERTIFICATE REQUEST-----\n{b64}-----END CERTIFICATE REQUEST-----\n"


def _cert_san_sets(cert: x509.Certificate) -> tuple[set[str], set[str]]:
    ext = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    dns = set(ext.get_values_for_type(x509.DNSName))
    ips = {str(ip) for ip in ext.get_values_for_type(x509.IPAddress)}
    return dns, ips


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

        class _State:
            client = None
            kv_hits = 0
            kv_saves = 0
            kv_restores = 0
            kv_last_save_ms = None
            kv_last_restore_ms = None
            snapshot = NodeTelemetry(
                node_id=node_id,
                platform="linux",
                timestamp=time.time(),
                engine=engine,
                engine_healthy=True,
                engine_build=engine_build,
                context_length=context_length,
                kv_slots_total=2,
                storage_mounted=True,
            )

        self.state = _State()


class _HeaderFaultMiddleware:
    """ASGI wrapper injecting export-header faults on top of the real KV router."""

    def __init__(
        self,
        inner: Any,
        *,
        sha_override: str | None = None,
        drop_sha: bool = False,
    ) -> None:
        self.inner = inner
        self.sha_override = sha_override
        self.drop_sha = drop_sha

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or "/blob" not in scope.get("path", ""):
            await self.inner(scope, receive, send)
            return

        async def _send_wrapper(message: Any) -> None:
            if message["type"] == "http.response.start":
                raw_headers = list(message.get("headers") or [])
                filtered = [
                    (k, v)
                    for k, v in raw_headers
                    if k.lower() != b"x-splitch-kv-sha256"
                ]
                if not self.drop_sha and self.sha_override is not None:
                    filtered.append((b"x-splitch-kv-sha256", self.sha_override.encode("latin-1")))
                elif not self.drop_sha:
                    filtered = raw_headers
                message = {**message, "headers": filtered}
            await send(message)

        await self.inner(scope, receive, _send_wrapper)


@contextmanager
def _run_uvicorn_app(app: Any) -> Iterator[str]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 5.0
    while not server.started and time.time() < deadline:
        time.sleep(0.02)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)


def _make_kv_node(
    node_id: str,
    agent_url: str,
    *,
    models: list[LoadedModel],
    engine_build: str = "b13581",
    context_length: int = 32768,
) -> NodeStatus:
    return NodeStatus(
        node_id=node_id,
        display_name=node_id.upper(),
        role="gpu",
        agent_url=agent_url,
        engine_url="http://127.0.0.1:18080",
        online=True,
        telemetry=NodeTelemetry(
            node_id=node_id,
            platform="linux",
            timestamp=time.time(),
            engine="llama-server",
            engine_healthy=True,
            engine_build=engine_build,
            context_length=context_length,
            kv_slots_total=2,
            storage_mounted=True,
            vram_total_mb=24576,
            vram_free_mb=20000,
            models=models,
        ),
    )


def _write_kv_fixture(storage_dir: Path, key: str, data: bytes, *, model: str) -> None:
    import json

    cdir = storage_dir / ".splitch_kv_cache"
    cdir.mkdir(parents=True, exist_ok=True)
    (cdir / f"{key}.kv").write_bytes(data)
    idx_path = cdir / "kv_index.json"
    idx = json.loads(idx_path.read_text(encoding="utf-8")) if idx_path.is_file() else {}
    idx[key] = {
        "model": model,
        "n_tokens": 128,
        "updated_at": time.time(),
        "kind": "conv",
        "prefix_hash": "deadbeef",
    }
    idx_path.write_text(json.dumps(idx, indent=2), encoding="utf-8")


# ── R1-1: Vault Temp-File Symlink Escape ─────────────────────────────────────


def test_r1_1_vault_write_and_todo_ignore_preplanted_tmp_symlink(tmp_path: Path) -> None:
    vault_dir = tmp_path / "vault"
    outside_dir = tmp_path / "outside"
    vault_dir.mkdir()
    outside_dir.mkdir()

    victim = outside_dir / "victim.txt"
    sentinel = "DO-NOT-OVERWRITE-SENTINEL\n"
    victim.write_text(sentinel, encoding="utf-8")

    planted_tmp = vault_dir / "note.md.tmp"
    try:
        os.symlink(victim, planted_tmp)
    except (OSError, NotImplementedError):
        pytest.skip("OS does not permit creating symlinks in this environment")

    res_write = vault_write_sync(vault_dir, "note.md", "# Safe Note\n")
    assert res_write["ok"] is True
    assert (vault_dir / "note.md").read_text(encoding="utf-8") == "# Safe Note\n"
    assert victim.read_text(encoding="utf-8") == sentinel
    assert planted_tmp.is_symlink()
    leftover_tmps = [
        p.name for p in vault_dir.iterdir() if p.name != "note.md.tmp" and "tmp" in p.name.lower()
    ]
    assert leftover_tmps == [], f"Leftover temp files after vault_write_sync: {leftover_tmps}"

    res_todo = vault_add_todo_sync(vault_dir, "note.md", "verify atomic temp write")
    assert res_todo["ok"] is True
    note_text = (vault_dir / "note.md").read_text(encoding="utf-8")
    assert "# Safe Note" in note_text
    assert "- [ ] verify atomic temp write" in note_text
    assert victim.read_text(encoding="utf-8") == sentinel
    leftover_tmps = [
        p.name for p in vault_dir.iterdir() if p.name != "note.md.tmp" and "tmp" in p.name.lower()
    ]
    assert leftover_tmps == [], f"Leftover temp files after vault_add_todo_sync: {leftover_tmps}"


def test_r1_1_vault_blocks_target_and_parent_dir_symlinks(tmp_path: Path) -> None:
    vault_dir = tmp_path / "vault"
    outside_dir = tmp_path / "outside"
    vault_dir.mkdir()
    outside_dir.mkdir()

    victim = outside_dir / "victim.txt"
    sentinel = "OUTSIDE-VICTIM-INTACT"
    victim.write_text(sentinel, encoding="utf-8")

    try:
        os.symlink(victim, vault_dir / "evil.md")
        os.symlink(outside_dir, vault_dir / "sub")
    except (OSError, NotImplementedError):
        pytest.skip("OS does not permit creating symlinks in this environment")

    with pytest.raises(ValueError):
        vault_write_sync(vault_dir, "evil.md", "pwned")
    with pytest.raises(ValueError):
        vault_add_todo_sync(vault_dir, "evil.md", "pwned todo")
    assert victim.read_text(encoding="utf-8") == sentinel

    with pytest.raises(ValueError):
        vault_write_sync(vault_dir, "sub/escape.md", "pwned via dir symlink")
    with pytest.raises(ValueError):
        vault_add_todo_sync(vault_dir, "sub/escape.md", "pwned todo via dir symlink")
    assert not (outside_dir / "escape.md").exists()


# ── R1-2: `vault_write` / `vault_add_todo` Always Ask Except Full Auto ───────


@pytest.mark.parametrize("tool_name", ["vault_write", "vault_add_todo"])
@pytest.mark.parametrize("turn_tainted", [False, True])
@pytest.mark.parametrize("has_local_file_reads", [False, True])
def test_r1_2_vault_mutating_tools_always_ask_under_auto_edits_and_turbo_safe(
    tool_name: str,
    turn_tainted: bool,
    has_local_file_reads: bool,
) -> None:
    args = (
        {"path": "notes.md", "content": "hi"}
        if tool_name == "vault_write"
        else {"path": "notes.md", "item": "do thing"}
    )

    for policy in ("ask", "auto_edits", "turbo_safe"):
        cfg = RouterSettings(approval_policy=policy)  # type: ignore[arg-type]
        assert (
            requires_tool_approval(
                tool_name,
                args,
                is_external_mcp=False,
                conv_auto_approve=False,
                router_cfg=cfg,
                has_local_file_reads=has_local_file_reads,
                turn_tainted=turn_tainted,
            )
            is True
        ), f"{tool_name} must require approval under policy={policy} (tainted={turn_tainted})"
        assert (
            requires_tool_approval(
                tool_name,
                args,
                is_external_mcp=False,
                conv_auto_approve=True,
                router_cfg=cfg,
                has_local_file_reads=has_local_file_reads,
                turn_tainted=turn_tainted,
            )
            is False
        )

    full_auto_cfg = RouterSettings(approval_policy="full_auto")
    assert (
        requires_tool_approval(
            tool_name,
            args,
            is_external_mcp=False,
            conv_auto_approve=False,
            router_cfg=full_auto_cfg,
            has_local_file_reads=has_local_file_reads,
            turn_tainted=turn_tainted,
        )
        is False
    )


# ── R1-3: Tainted `web_search` Approval Gate ─────────────────────────────────


def test_r1_3_web_search_is_tainting_tool() -> None:
    assert is_tainting_tool("web_search") is True
    assert (
        is_turn_tainted([{"role": "tool", "name": "web_search", "content": "results"}]) is True
    )


@pytest.mark.parametrize("policy", ["ask", "auto_edits", "turbo_safe"])
def test_r1_3_web_search_approval_gate_clean_vs_tainted(policy: str) -> None:
    cfg = RouterSettings(approval_policy=policy)  # type: ignore[arg-type]
    args = {"query": "splitch release notes"}

    # Clean turn: allowed without approval
    assert (
        requires_tool_approval(
            "web_search",
            args,
            is_external_mcp=False,
            conv_auto_approve=False,
            router_cfg=cfg,
            has_local_file_reads=False,
            turn_tainted=False,
        )
        is False
    )

    # Tainted turn (either flag): requires approval
    assert (
        requires_tool_approval(
            "web_search",
            args,
            is_external_mcp=False,
            conv_auto_approve=False,
            router_cfg=cfg,
            has_local_file_reads=False,
            turn_tainted=True,
        )
        is True
    )
    assert (
        requires_tool_approval(
            "web_search",
            args,
            is_external_mcp=False,
            conv_auto_approve=False,
            router_cfg=cfg,
            has_local_file_reads=True,
            turn_tainted=False,
        )
        is True
    )

    # Explicitly auto-approved conversation overrides taint
    assert (
        requires_tool_approval(
            "web_search",
            args,
            is_external_mcp=False,
            conv_auto_approve=True,
            router_cfg=cfg,
            has_local_file_reads=True,
            turn_tainted=True,
        )
        is False
    )


def test_r1_3_web_search_allowed_under_full_auto_even_when_tainted() -> None:
    cfg = RouterSettings(approval_policy="full_auto")
    assert (
        requires_tool_approval(
            "web_search",
            {"query": "anything"},
            is_external_mcp=False,
            conv_auto_approve=False,
            router_cfg=cfg,
            has_local_file_reads=True,
            turn_tainted=True,
        )
        is False
    )


# ── R1-4: Cross-OS Sandbox Environment Scrubbing ─────────────────────────────

_R1_ENV_DENYLIST = (
    "SPLITCH_API_KEY",
    "SPLITCH_API_KEY_HASH",
    "SPLITCH_AGENT_TOKEN",
    "SPLITCH_MASTER_KEY",
    "SPLITCH_MASTER_KEY_FILE",
    "SPLITCH_SESSION_SECRET",
    "SPLITCH_ROUTER_PUBLIC_KEY",
    "SPLITCH_VAULT_PATH",
    "CREDENTIALS_DIRECTORY",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "GH_TOKEN",
    "NPM_TOKEN",
    "WSLENV",
)

_R1_RUNTIME_KEEP = {
    "PATH": "/usr/local/bin:/usr/bin:/bin",
    "HOME": "/tmp/sandbox-home",
    "USER": "tester",
    "LANG": "C.UTF-8",
    "TMPDIR": "/tmp",
    "TEMP": "/tmp",
    "TMP": "/tmp",
    "SystemRoot": r"C:\Windows",
    "COMSPEC": r"C:\Windows\System32\cmd.exe",
    "PATHEXT": ".COM;.EXE;.BAT;.CMD",
    "WINDIR": r"C:\Windows",
    "VIRTUAL_ENV": "/opt/venv",
    "PYTHONPATH": "/workspace",
}


def test_r1_4_build_scrubbed_sandbox_env_strips_secrets_and_url_creds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from backend.agent.tools import build_scrubbed_sandbox_env

    raw_env: dict[str, str] = dict(_R1_RUNTIME_KEEP)
    for k in _R1_ENV_DENYLIST:
        raw_env[k] = f"secret_val_for_{k}"
    raw_env.update(
        {
            "OPENAI_API_KEY": "sk-proj-test-secret",
            "HF_TOKEN": "hf_test_token_value",
            "ANTHROPIC_API_KEY": "sk-ant-test-secret",
            "CUSTOM_SERVICE_PASSWORD": "super-secret-password",
            "HTTP_PROXY": "http://proxyu:proxyp@proxy.local:8080",
            "HTTPS_PROXY": "https://secu:secp@proxy.local:8443",
            "PIP_INDEX_URL": "https://alice:hunter2@pypi.internal/simple",
            "SAFE_PROXY": "http://proxy.local:8080",
        }
    )

    scrubbed = build_scrubbed_sandbox_env(raw_env)

    for k in _R1_ENV_DENYLIST:
        assert k not in scrubbed, f"Denylisted env var leaked: {k}"
    for k in (
        "OPENAI_API_KEY",
        "HF_TOKEN",
        "ANTHROPIC_API_KEY",
        "CUSTOM_SERVICE_PASSWORD",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "PIP_INDEX_URL",
    ):
        assert k not in scrubbed, f"Sensitive/URL-cred env var leaked: {k}"

    for k, expected in _R1_RUNTIME_KEEP.items():
        assert scrubbed.get(k) == expected, f"Runtime env var missing/altered: {k}"
    assert scrubbed.get("SAFE_PROXY") == "http://proxy.local:8080"

    # Default base_env=None reads os.environ
    monkeypatch.setenv("SPLITCH_API_KEY", "sp_default_base_env_secret")
    monkeypatch.setenv("PIP_INDEX_URL", "https://bot:pw@pypi.example/simple")
    default_scrubbed = build_scrubbed_sandbox_env()
    assert "SPLITCH_API_KEY" not in default_scrubbed
    assert "PIP_INDEX_URL" not in default_scrubbed
    assert "PATH" in default_scrubbed


@pytest.mark.asyncio
async def test_r1_4_sandboxed_shell_and_tools_execute_scrub_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if agent_tools.detect_effective_sandbox("required") == "unavailable":
        pytest.skip("No working OS command sandbox in this environment")

    secrets = {
        "SPLITCH_API_KEY": "sp_r1_live_leak_check_111",
        "SPLITCH_AGENT_TOKEN": "tok_r1_live_leak_check_222",
        "HF_TOKEN": "hf_r1_live_leak_check_333",
        "OPENAI_API_KEY": "sk-r1-live-leak-check-444",
        "HTTP_PROXY": "http://u_r1:p_r1_555@proxy.local:8080",
        "PIP_INDEX_URL": "https://pipu:pipp_666@pypi.local/simple",
    }
    for k, v in secrets.items():
        monkeypatch.setenv(k, v)

    cmd = "set" if sys.platform == "win32" else "env"
    res = await agent_tools.run_sandboxed_shell_command(
        cmd, tmp_path, tmp_path, sandbox_mode="required"
    )
    assert res.ok is True, res.output
    for k, v in secrets.items():
        assert k not in res.output, f"Secret env name {k} leaked via run_sandboxed_shell_command"
        assert v not in res.output, f"Secret env value for {k} leaked via run_sandboxed_shell_command"

    # End-to-end through real backend.agent.main:app POST /tools/execute
    agent_token = "r1-env-scrub-agent-token"
    monkeypatch.setattr(agent_main, "ENABLE_TOOLS", True)
    monkeypatch.setattr(agent_main, "WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setattr(agent_main, "CMD_SANDBOX", "required")
    monkeypatch.setattr(agent_main, "AGENT_TOKEN", agent_token)
    monkeypatch.setattr(agent_main, "ROUTER_PUBLIC_KEY", None)

    args = {"command": cmd, "cwd": "."}
    nonce = uuid.uuid4().hex
    ts_hdr, sig_hdr = sign_tool_approval(
        agent_token, "run_command", args, "", nonce=nonce
    )
    with TestClient(agent_main.app) as client:
        resp = client.post(
            "/tools/execute",
            json={"tool": "run_command", "arguments": args, "workspace_subpath": ""},
            headers={
                "Authorization": f"Bearer {agent_token}",
                "X-Splitch-Approval-Ts": ts_hdr,
                "X-Splitch-Approval-Sig": sig_hdr,
                "X-Splitch-Approval-Nonce": nonce,
            },
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True, body
    for k, v in secrets.items():
        assert k not in body["output"], f"Secret env name {k} leaked via /tools/execute"
        assert v not in body["output"], f"Secret env value for {k} leaked via /tools/execute"


def test_r1_4_win32_env_block_helper_sorted_double_null_and_scrubbed() -> None:
    from backend.agent.win_sandbox import _build_win32_env_block

    block = _build_win32_env_block(
        {
            "Z_VAR": "zeta",
            "a_var": "alpha",
            "PATH": "/usr/bin",
            "SPLITCH_API_KEY": "sp_must_not_appear",
            "HF_TOKEN": "hf_must_not_appear",
            "HTTP_PROXY": "http://u:p@proxy.local:8080",
            "WSLENV": "SPLITCH_API_KEY/u",
        }
    )
    assert isinstance(block, ctypes.Array)
    assert block._type_ is ctypes.c_wchar

    raw_text = (
        bytes(block).decode("utf-16-le")
        if sys.platform == "win32"
        else "".join(block[:])
    )
    assert raw_text.endswith("\x00\x00"), "Win32 env block must be double-null terminated"
    entries = [e for e in raw_text[:-2].split("\x00") if e]
    keys = [e.split("=", 1)[0] for e in entries]
    assert keys == sorted(keys, key=str.casefold), f"Env block keys not sorted: {keys}"
    assert "Z_VAR=zeta" in entries
    assert "a_var=alpha" in entries
    assert "PATH=/usr/bin" in entries

    for forbidden in (
        "SPLITCH_API_KEY",
        "sp_must_not_appear",
        "HF_TOKEN",
        "hf_must_not_appear",
        "HTTP_PROXY",
        "WSLENV",
    ):
        assert forbidden not in raw_text, f"Forbidden secret leaked in Win32 env block: {forbidden}"


# ── R1-5: Node-Bound Agent Certificate SANs ──────────────────────────────────


def test_r1_5_build_node_san_list_loopback_and_validation() -> None:
    from backend.shared.tls import build_node_san_list

    cn_lan, sans_lan = build_node_san_list(
        node_id="worker-lan",
        urls=("https://192.168.50.10:8090",),
    )
    dns_lan = {n.value for n in sans_lan if isinstance(n, x509.DNSName)}
    ips_lan = {str(n.value) for n in sans_lan if isinstance(n, x509.IPAddress)}
    assert cn_lan
    assert "192.168.50.10" in ips_lan
    assert "worker-lan" in dns_lan
    assert "localhost" not in dns_lan
    assert "127.0.0.1" not in ips_lan
    assert "::1" not in ips_lan

    _, sans_extra = build_node_san_list(
        node_id="worker-lan",
        urls=("https://192.168.50.10:8090",),
        extra_hosts=("worker-lan.internal",),
    )
    dns_extra = {n.value for n in sans_extra if isinstance(n, x509.DNSName)}
    assert "worker-lan.internal" in dns_extra
    assert "localhost" not in dns_extra

    _, sans_loop = build_node_san_list(
        node_id="local-worker",
        urls=("http://127.0.0.1:8090",),
    )
    dns_loop = {n.value for n in sans_loop if isinstance(n, x509.DNSName)}
    ips_loop = {str(n.value) for n in sans_loop if isinstance(n, x509.IPAddress)}
    assert "local-worker" in dns_loop
    assert "localhost" in dns_loop
    assert "127.0.0.1" in ips_loop
    assert "::1" in ips_loop

    _, sans_loop_host = build_node_san_list(
        node_id="local-worker",
        urls=("https://localhost:8090",),
    )
    ips_loop_host = {str(n.value) for n in sans_loop_host if isinstance(n, x509.IPAddress)}
    assert "127.0.0.1" in ips_loop_host
    assert "::1" in ips_loop_host

    with pytest.raises(ValueError):
        build_node_san_list()
    with pytest.raises(ValueError):
        build_node_san_list(urls=("https://*.example.com:8090",))
    with pytest.raises(ValueError):
        build_node_san_list(extra_hosts=("*.evil.local",))
    with pytest.raises(ValueError):
        build_node_san_list(node_id="*.bad-node")


def test_r1_5_sign_agent_csr_enforces_authoritative_sans_and_validates_csr(
    tmp_path: Path,
) -> None:
    foreign_csr = _make_csr(
        cn="router.internal",
        dns_names=["router.internal"],
        ips=["10.99.99.99"],
    )
    cert_pem, ca_pem, _ = sign_agent_csr(
        foreign_csr,
        certs_dir=tmp_path,
        node_id="worker-lan",
        allowed_urls=["https://192.168.50.10:8090"],
    )
    leaf = x509.load_pem_x509_certificate(cert_pem.encode("utf-8"))
    ca = x509.load_pem_x509_certificate(ca_pem.encode("utf-8"))
    _verify_signed_by(leaf, ca)

    dns, ips = _cert_san_sets(leaf)
    assert "192.168.50.10" in ips
    assert "worker-lan" in dns
    assert "router.internal" not in dns
    assert "10.99.99.99" not in ips
    assert "localhost" not in dns
    assert "127.0.0.1" not in ips
    assert "::1" not in ips
    cns = [str(a.value) for a in leaf.subject.get_attributes_for_oid(NameOID.COMMON_NAME)]
    assert "router.internal" not in cns

    # Tampered CSR signature must fail even when allowed_urls is provided
    with pytest.raises(ValueError):
        sign_agent_csr(
            _tamper_csr_signature(foreign_csr),
            certs_dir=tmp_path,
            node_id="worker-lan",
            allowed_urls=["https://192.168.50.10:8090"],
        )

    # Malformed CSR
    with pytest.raises(ValueError):
        sign_agent_csr("not-a-valid-csr", certs_dir=tmp_path)

    # Wildcard CSR rejected without allowed_urls
    wildcard_csr = _make_csr(cn="wild", dns_names=["*.example.com"])
    with pytest.raises(ValueError):
        sign_agent_csr(wildcard_csr, certs_dir=tmp_path)

    # Wildcard in allowed_hosts rejected
    with pytest.raises(ValueError):
        sign_agent_csr(
            foreign_csr,
            certs_dir=tmp_path,
            node_id="worker-lan",
            allowed_hosts=["*.example.com"],
        )


def test_r1_5_router_nodes_and_sign_csr_bind_cert_to_registered_node(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))
    monkeypatch.setattr(router_mod.cluster, "data_dir", tmp_path / "data")
    monkeypatch.setattr(router_mod, "API_KEY", "r1-tls-router-secret")
    monkeypatch.setattr(router_mod, "API_KEY_HASH", "")

    ca_cert_path, _, _ = ensure_cluster_ca()
    ca_cert = x509.load_pem_x509_certificate(ca_cert_path.read_bytes())

    foreign_csr = _make_csr(
        cn="router.internal",
        dns_names=["router.internal"],
        ips=["10.99.99.99"],
    )
    headers = {"Authorization": "Bearer r1-tls-router-secret"}

    with TestClient(router_mod.app, base_url="http://127.0.0.1:8080") as client:
        try:
            reg = client.post(
                "/api/nodes",
                headers=headers,
                json={
                    "id": "worker-lan",
                    "display_name": "Worker LAN",
                    "role": "gpu",
                    "agent_url": "https://192.168.50.10:8090",
                    "engine_url": "http://192.168.50.10:18080",
                    "csr_pem": foreign_csr,
                },
            )
            assert reg.status_code == 200, reg.text
            reg_body = reg.json()
            leaf_reg = x509.load_pem_x509_certificate(reg_body["agent_cert_pem"].encode("utf-8"))
            _verify_signed_by(leaf_reg, ca_cert)
            dns_reg, ips_reg = _cert_san_sets(leaf_reg)
            assert "192.168.50.10" in ips_reg
            assert "worker-lan" in dns_reg
            assert "router.internal" not in dns_reg
            assert "10.99.99.99" not in ips_reg
            assert "127.0.0.1" not in ips_reg
            assert "localhost" not in dns_reg
            assert "::1" not in ips_reg

            # Unknown node_id rejected
            unknown = client.post(
                "/api/system/tls/sign-csr",
                headers=headers,
                json={"csr_pem": foreign_csr, "node_id": "unregistered-node"},
            )
            assert unknown.status_code == 400, unknown.text
            assert (
                "unknown node_id" in unknown.text.lower()
                or "register" in unknown.text.lower()
            )

            # Empty node_id rejected
            empty_id = client.post(
                "/api/system/tls/sign-csr",
                headers=headers,
                json={"csr_pem": foreign_csr, "node_id": ""},
            )
            assert empty_id.status_code == 400, empty_id.text

            # Registered node_id binds cert to registered URLs + node_id, stripping foreign SANs
            signed = client.post(
                "/api/system/tls/sign-csr",
                headers=headers,
                json={"csr_pem": foreign_csr, "node_id": "worker-lan"},
            )
            assert signed.status_code == 200, signed.text
            leaf_re = x509.load_pem_x509_certificate(signed.json()["cert_pem"].encode("utf-8"))
            _verify_signed_by(leaf_re, ca_cert)
            dns_re, ips_re = _cert_san_sets(leaf_re)
            assert "192.168.50.10" in ips_re
            assert "worker-lan" in dns_re
            assert "router.internal" not in dns_re
            assert "10.99.99.99" not in ips_re
            assert "127.0.0.1" not in ips_re
            assert "localhost" not in dns_re
            assert "::1" not in ips_re
        finally:
            client.delete("/api/nodes/worker-lan", headers=headers)


# ── R1-6: Fail-Closed KV Import & Migration Verification ─────────────────────


def test_r1_6_kv_import_fails_closed_on_missing_or_invalid_headers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SPLITCH_KV_CACHE_DIR", raising=False)
    monkeypatch.delenv("SPLITCH_ENGINE_BUILD", raising=False)
    monkeypatch.setattr(agent_main, "STORAGE_PATH", str(tmp_path))
    monkeypatch.setattr(agent_main, "AGENT_TOKEN", "")
    monkeypatch.setattr(agent_main, "ROUTER_PUBLIC_KEY", None)

    orig_snap = agent_main.state.snapshot
    payload = b"LLAMA-KV-R1-PAYLOAD-" * 64
    valid_sha = hashlib.sha256(payload).hexdigest()

    def _base_headers() -> dict[str, str]:
        return {
            "X-Splitch-KV-Key": "conv_r1_test",
            "X-Splitch-KV-Model": "qwen-test.gguf",
            "X-Splitch-KV-Build": "b13581",
            "X-Splitch-KV-Context": "32768",
            "X-Splitch-KV-Sha256": valid_sha,
        }

    def _set_snap(*, build: str = "b13581", ctx: int = 32768) -> None:
        agent_main.state.snapshot = NodeTelemetry(
            node_id="r1-kv-agent",
            platform="linux",
            timestamp=time.time(),
            engine="llama-server",
            engine_healthy=True,
            engine_build=build,
            context_length=ctx,
            storage_mounted=True,
        )

    try:
        _set_snap()
        with TestClient(agent_main.app) as client:
            # Missing sha256 -> HTTP 400
            h = _base_headers()
            h.pop("X-Splitch-KV-Sha256")
            r = client.post("/kv/import", content=payload, headers=h)
            assert r.status_code == 400, r.text

            # Malformed sha256 -> HTTP 400
            for bad_sha in ("not-hex", "a" * 32, "g" * 64):
                h = _base_headers()
                h["X-Splitch-KV-Sha256"] = bad_sha
                r = client.post("/kv/import", content=payload, headers=h)
                assert r.status_code == 400, f"bad_sha={bad_sha}: {r.status_code} {r.text}"

            # Mismatched valid-length sha256 -> HTTP 400
            h = _base_headers()
            h["X-Splitch-KV-Sha256"] = "0" * 64
            r = client.post("/kv/import", content=payload, headers=h)
            assert r.status_code == 400, r.text

            # Missing model -> HTTP 400
            h = _base_headers()
            h.pop("X-Splitch-KV-Model")
            r = client.post("/kv/import", content=payload, headers=h)
            assert r.status_code == 400, r.text

            # Missing source build -> ok=False or HTTP 400
            h = _base_headers()
            h.pop("X-Splitch-KV-Build")
            r = client.post("/kv/import", content=payload, headers=h)
            assert r.status_code == 400 or (r.status_code == 200 and r.json()["ok"] is False), r.text

            # Missing source context (absent and 0) -> ok=False or HTTP 400
            for ctx_val in (None, "0"):
                h = _base_headers()
                if ctx_val is None:
                    h.pop("X-Splitch-KV-Context")
                else:
                    h["X-Splitch-KV-Context"] = ctx_val
                r = client.post("/kv/import", content=payload, headers=h)
                assert (
                    r.status_code == 400 or (r.status_code == 200 and r.json()["ok"] is False)
                ), f"ctx_val={ctx_val}: {r.status_code} {r.text}"

            # Missing local engine_build -> ok=False or HTTP 400
            _set_snap(build="", ctx=32768)
            r = client.post("/kv/import", content=payload, headers=_base_headers())
            assert r.status_code == 400 or (r.status_code == 200 and r.json()["ok"] is False), r.text

            # Missing local context_length -> ok=False or HTTP 400
            _set_snap(build="b13581", ctx=0)
            r = client.post("/kv/import", content=payload, headers=_base_headers())
            assert r.status_code == 400 or (r.status_code == 200 and r.json()["ok"] is False), r.text

            # Ensure no partial KV file was persisted during any failed check
            assert not (tmp_path / ".splitch_kv_cache" / "conv_r1_test.kv").exists()

            # Valid matching import succeeds
            _set_snap(build="b13581", ctx=32768)
            r_ok = client.post("/kv/import", content=payload, headers=_base_headers())
            assert r_ok.status_code == 200, r_ok.text
            assert r_ok.json()["ok"] is True
            assert (tmp_path / ".splitch_kv_cache" / "conv_r1_test.kv").read_bytes() == payload
    finally:
        agent_main.state.snapshot = orig_snap


@pytest.mark.asyncio
async def test_r1_6_migrate_kv_snapshot_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SPLITCH_KV_CACHE_DIR", raising=False)
    monkeypatch.delenv("SPLITCH_ENGINE_BUILD", raising=False)

    src_dir = tmp_path / "src"
    dst_dir = tmp_path / "dst"
    src_host = _KvAgentHost("src", src_dir, engine_build="b13581", context_length=32768)
    dst_host = _KvAgentHost("dst", dst_dir, engine_build="b13581", context_length=32768)

    model_id = "qwen-mig.gguf"
    payload = b"KV-MIGRATE-R1-DATA-" * 64
    _write_kv_fixture(src_dir, "conv_mig_ok", payload, model=model_id)
    _write_kv_fixture(src_dir, "conv_no_model", payload, model="")

    src_app = FastAPI()
    src_app.include_router(kv_routes.build_kv_agent_router(lambda: src_host))
    dst_app = FastAPI()
    dst_app.include_router(kv_routes.build_kv_agent_router(lambda: dst_host))

    drop_sha_app = _HeaderFaultMiddleware(src_app, drop_sha=True)
    bad_sha_app = _HeaderFaultMiddleware(src_app, sha_override="deadbeef")

    models = [LoadedModel(id=model_id, status="loaded")]

    with (
        _run_uvicorn_app(src_app) as src_url,
        _run_uvicorn_app(dst_app) as dst_url,
        _run_uvicorn_app(drop_sha_app) as drop_sha_url,
        _run_uvicorn_app(bad_sha_app) as bad_sha_url,
    ):
        def _make_cluster(
            *,
            s_url: str = src_url,
            s_build: str = "b13581",
            d_build: str = "b13581",
            s_ctx: int = 32768,
            d_ctx: int = 32768,
        ) -> ClusterState:
            c = ClusterState(SplitchConfig())
            c.nodes = {
                "src": _make_kv_node(
                    "src", s_url, models=models, engine_build=s_build, context_length=s_ctx
                ),
                "dst": _make_kv_node(
                    "dst", dst_url, models=models, engine_build=d_build, context_length=d_ctx
                ),
            }
            return c

        # Missing engine_build on source
        r = await migrate_kv_snapshot(
            _make_cluster(s_build=""),
            source_node_id="src",
            target_node_id="dst",
            key="conv_mig_ok",
            model=model_id,
        )
        assert r.ok is False

        # Missing engine_build on target
        r = await migrate_kv_snapshot(
            _make_cluster(d_build=""),
            source_node_id="src",
            target_node_id="dst",
            key="conv_mig_ok",
            model=model_id,
        )
        assert r.ok is False

        # Missing context_length on source
        r = await migrate_kv_snapshot(
            _make_cluster(s_ctx=0),
            source_node_id="src",
            target_node_id="dst",
            key="conv_mig_ok",
            model=model_id,
        )
        assert r.ok is False

        # Missing context_length on target
        r = await migrate_kv_snapshot(
            _make_cluster(d_ctx=0),
            source_node_id="src",
            target_node_id="dst",
            key="conv_mig_ok",
            model=model_id,
        )
        assert r.ok is False

        # Missing model (header and argument)
        r = await migrate_kv_snapshot(
            _make_cluster(),
            source_node_id="src",
            target_node_id="dst",
            key="conv_no_model",
            model="",
        )
        assert r.ok is False

        # Source export missing x-splitch-kv-sha256 header
        r = await migrate_kv_snapshot(
            _make_cluster(s_url=drop_sha_url),
            source_node_id="src",
            target_node_id="dst",
            key="conv_mig_ok",
            model=model_id,
        )
        assert r.ok is False

        # Source export malformed x-splitch-kv-sha256 header
        r = await migrate_kv_snapshot(
            _make_cluster(s_url=bad_sha_url),
            source_node_id="src",
            target_node_id="dst",
            key="conv_mig_ok",
            model=model_id,
        )
        assert r.ok is False

        # Valid migration succeeds
        r_ok = await migrate_kv_snapshot(
            _make_cluster(),
            source_node_id="src",
            target_node_id="dst",
            key="conv_mig_ok",
            model=model_id,
        )
        assert r_ok.ok is True, r_ok.detail
        assert (dst_dir / ".splitch_kv_cache" / "conv_mig_ok.kv").read_bytes() == payload


# ── R1-7: Windows AppContainer Fail-Closed `icacls` & Job Object Setup ───────


def _create_icacls_shim(shim_dir: Path, mode_file: Path, log_file: Path) -> None:
    shim_dir.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        script = shim_dir / "icacls.cmd"
        script.write_text(
            "@echo off\r\n"
            f'echo %* >> "{log_file}"\r\n'
            f'set /p MODE=<"{mode_file}"\r\n'
            'if "%MODE%"=="fail_grant" exit /b 5\r\n'
            'echo %* | findstr /C:"/deny" >nul && if "%MODE%"=="fail_deny" exit /b 5\r\n'
            "exit /b 0\r\n",
            encoding="utf-8",
        )
    else:
        script = shim_dir / "icacls"
        script.write_text(
            "#!/bin/sh\n"
            f'printf "%s\\n" "$*" >> "{log_file}"\n'
            f'mode="$(cat "{mode_file}")"\n'
            'if [ "$mode" = "fail_grant" ]; then exit 5; fi\n'
            'if [ "$mode" = "fail_deny" ]; then\n'
            '  case " $* " in\n'
            '    *" /deny "*) exit 5 ;;\n'
            "  esac\n"
            "fi\n"
            "exit 0\n",
            encoding="utf-8",
        )
        script.chmod(script.stat().st_mode | stat.S_IEXEC)


def test_r1_7_ensure_workspace_acl_fails_closed_and_caches_only_on_success(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws_dir = tmp_path / "ws"
    (ws_dir / ".git").mkdir(parents=True)
    shim_dir = tmp_path / "shim"
    mode_file = tmp_path / "icacls_mode.txt"
    log_file = tmp_path / "icacls_calls.log"
    _create_icacls_shim(shim_dir, mode_file, log_file)

    monkeypatch.setenv("PATH", f"{shim_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    sid = "S-1-15-2-1-2-3-4-5-6-7"

    win_sandbox.reset_win_sandbox_caches()
    try:
        # 1. Failing /grant raises OSError and is NOT cached
        mode_file.write_text("fail_grant", encoding="utf-8")
        with pytest.raises(OSError):
            win_sandbox._ensure_workspace_acl(ws_dir, sid)
        first_count = len(log_file.read_text(encoding="utf-8").splitlines())
        assert first_count == 1
        with pytest.raises(OSError):
            win_sandbox._ensure_workspace_acl(ws_dir, sid)
        second_count = len(log_file.read_text(encoding="utf-8").splitlines())
        assert second_count == 2, "Failed /grant must not be cached"

        # 2. Succeeding /grant + failing .git /deny raises OSError and is NOT cached
        mode_file.write_text("fail_deny", encoding="utf-8")
        with pytest.raises(OSError):
            win_sandbox._ensure_workspace_acl(ws_dir, sid)
        after_fail_deny = log_file.read_text(encoding="utf-8").splitlines()
        new_lines = after_fail_deny[second_count:]
        assert any("/grant" in ln and str(ws_dir.resolve()) in ln for ln in new_lines)
        assert any("/deny" in ln and ".git" in ln for ln in new_lines)

        with pytest.raises(OSError):
            win_sandbox._ensure_workspace_acl(ws_dir, sid)
        after_second_fail = log_file.read_text(encoding="utf-8").splitlines()
        assert len(after_second_fail) > len(after_fail_deny), (
            "Failed .git /deny must not be cached"
        )

        # 3. Both succeeding caches entry and skips re-invoking icacls
        mode_file.write_text("ok", encoding="utf-8")
        win_sandbox._ensure_workspace_acl(ws_dir, sid)
        after_ok = log_file.read_text(encoding="utf-8").splitlines()
        assert len(after_ok) > len(after_second_fail)
        win_sandbox._ensure_workspace_acl(ws_dir, sid)
        assert len(log_file.read_text(encoding="utf-8").splitlines()) == len(after_ok), (
            "Succeeded ACL grant+deny should be cached"
        )
    finally:
        win_sandbox.reset_win_sandbox_caches()


def test_r1_7_run_in_appcontainer_checks_job_and_resume_return_values() -> None:
    source = inspect.getsource(win_sandbox.run_in_appcontainer)
    tree = ast.parse(source)
    required_apis = (
        "SetInformationJobObject",
        "AssignProcessToJobObject",
        "TerminateProcess",
        "ResumeThread",
    )

    def _call_api_name(node: ast.AST) -> str | None:
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            return node.func.attr
        return None

    bare_expr_apis: set[str] = set()
    found_apis: set[str] = set()
    checked_vars: set[str] = set()
    checked_direct_apis: set[str] = set()
    assigned_api_vars: dict[str, set[str]] = {}

    for node in ast.walk(tree):
        if isinstance(node, ast.Expr):
            name = _call_api_name(node.value)
            if name in required_apis:
                bare_expr_apis.add(name)
        elif isinstance(node, ast.Assign):
            name = _call_api_name(node.value)
            if name in required_apis:
                found_apis.add(name)
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name):
                        assigned_api_vars.setdefault(tgt.id, set()).add(name)
        elif isinstance(node, ast.If):
            for sub in ast.walk(node.test):
                name = _call_api_name(sub)
                if name in required_apis:
                    found_apis.add(name)
                    checked_direct_apis.add(name)
                if isinstance(sub, ast.Name):
                    checked_vars.add(sub.id)
        elif isinstance(node, ast.Call):
            name = _call_api_name(node)
            if name in required_apis:
                found_apis.add(name)

    for api in required_apis:
        assert api in found_apis, f"run_in_appcontainer must call {api}"
        assert api not in bare_expr_apis, f"{api} return value is ignored (bare statement)"
        var_checked = any(
            api in assigned_api_vars.get(v, set()) for v in checked_vars
        )
        assert api in checked_direct_apis or var_checked, (
            f"{api} return value must be checked inside an `if` guard to fail closed"
        )
