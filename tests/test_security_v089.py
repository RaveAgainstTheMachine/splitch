"""Independent spec-first security acceptance & adversarial regression tests for Splitch v0.89.0.

Covers Full-Surface Security Audit #2 (AUD2-1 through AUD2-12) using real ASGI apps,
real loopback HTTP servers, real subprocesses, real SQLite stores, and temporary git repos.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import shutil
import stat
import subprocess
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
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.agent import main as agent_main
from backend.agent.kv_routes import kv_cache_dir
from backend.agent.tools import (
    build_sandboxed_command,
    exec_fs_tool,
    reset_sandbox_caches,
)
from backend.agent.win_sandbox import (
    _GRANTED_WORKSPACES,
    _ensure_workspace_acl,
    build_wsl_bwrap_argv,
    reset_win_sandbox_caches,
    win_path_to_wsl,
)
from backend.router import swarm as swarm_mod
from backend.router.chat_builtin_tools import ToolExecOutcome, execute_chat_tool_call
from backend.router.chat_context import (
    adjust_reasoning_effort_on_error,
    requires_tool_approval,
)
from backend.router.chat_mcp import call_mcp_tool
from backend.router.chat_store import ChatStore
from backend.router.config import SplitchConfig
from backend.router.kv_api import build_kv_router
from backend.router.mcp_api import build_mcp_router, probe_mcp_server
from backend.router.media_api import (
    MediaService,
    _resolve_node_media_url,
    build_media_router,
)
from backend.router.memory_store import MemoryStore
from backend.router.swarm import SwarmManager
from backend.router.telemetry import ClusterState
from backend.shared.mcp_stdio import build_stdio_mcp_env
from backend.shared.models import (
    ConversationCreate,
    ConversationSummary,
    EngineRuntimeConfig,
    LoadedModel,
    McpServerConfig,
    MediaGenerateRequest,
    MediaJob,
    NodeStatus,
    NodeTelemetry,
    SwarmAgentRecord,
    ToolExecRequest,
)
from backend.shared.strata_manager import (
    _validate_strata_args,
    install_or_update_strata,
    strata_platform_key,
)
from backend.shared.updater import (
    UpdateResult,
    UpdateStatus,
    _dirty_entries,
    _perform_bundle_update,
    check_update,
    perform_rollback,
    perform_update,
    reconcile_os_services,
)

# ── Helpers ───────────────────────────────────────────────────────────────────


def _make_cluster(tmp_path: Path, *, agent_token: str = "") -> ClusterState:
    cfg = SplitchConfig()
    cfg.router.state_file = str(tmp_path / "control_state.json")
    data_dir = tmp_path / "router_data"
    data_dir.mkdir(parents=True, exist_ok=True)
    cluster = ClusterState(cfg, data_dir=data_dir)
    cluster.agent_token = agent_token
    return cluster


def _make_node(
    node_id: str,
    url: str,
    *,
    online: bool = True,
    tools_enabled: bool = True,
    engine: str = "llama-server",
    engine_build: str = "b5000",
    context_length: int = 32768,
    models: list[LoadedModel] | None = None,
    media_url: str = "",
) -> NodeStatus:
    return NodeStatus(
        node_id=node_id,
        display_name=node_id.upper(),
        role="gpu",
        agent_url=url,
        engine_url=url,
        online=online,
        telemetry=NodeTelemetry(
            node_id=node_id,
            role="gpu",
            platform="linux",
            timestamp=time.time(),
            online=online,
            engine=engine,
            engine_healthy=online,
            engine_build=engine_build,
            tools_enabled=tools_enabled,
            context_length=context_length,
            models=models or [LoadedModel(id="local-model", status="loaded")],
            media_url=media_url,
        ),
    )


def _make_conv(
    conv_id: str = "conv-test",
    *,
    exec_node: str = "",
    tools_enabled: bool = True,
    web_search_enabled: bool = False,
    swarm_enabled: bool = True,
    auto_approve: bool = False,
    agent_mode: str = "build",
) -> ConversationSummary:
    now = time.time()
    return ConversationSummary(
        id=conv_id,
        title="Security Audit Test",
        exec_node=exec_node,
        tools_enabled=tools_enabled,
        web_search_enabled=web_search_enabled,
        swarm_enabled=swarm_enabled,
        auto_approve=auto_approve,
        agent_mode=agent_mode,  # type: ignore[arg-type]
        created_at=now,
        updated_at=now,
    )


@contextmanager
def _loopback_http_server(
    handler_cls: type[BaseHTTPRequestHandler],
) -> Iterator[tuple[str, int]]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}", port
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3.0)


def _git(repo: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test User",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test User",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_temp_git_repo(repo: Path, commits: int = 2) -> list[str]:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "commit.gpgsign", "false")
    shas: list[str] = []
    for idx in range(commits):
        (repo / f"file_{idx}.txt").write_text(f"revision {idx}\n", encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", f"commit {idx}")
        shas.append(_git(repo, "rev-parse", "HEAD"))
    return shas


# ── AUD2-1: MCP Subprocess Secret Scrubbing & URL Guard ──────────────────────


def test_aud2_1_build_stdio_mcp_env_scrubs_secrets_and_blocks_dangerous_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SPLITCH_API_KEY", "super-secret-api-key")
    monkeypatch.setenv("SPLITCH_AGENT_TOKEN", "super-secret-agent-token")
    monkeypatch.setenv("SPLITCH_MASTER_KEY", "super-secret-master-key")
    monkeypatch.setenv("SPLITCH_SESSION_SECRET", "super-secret-session")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "aws-super-secret")
    monkeypatch.setenv("CUSTOM_SERVICE_SECRET", "custom-secret-val")

    orig_path = os.environ.get("PATH", "")
    extra_env = {
        "SAFE_MCP_OPTION": "enabled",
        "LD_PRELOAD": "/tmp/evil.so",
        "PYTHONSTARTUP": "/tmp/evil.py",
        "NODE_OPTIONS": "--require=/tmp/evil.js",
        "BASH_ENV": "/tmp/evil.sh",
        "PATH": "/tmp/hijacked-bin",
        "SPLITCH_API_KEY": "injected-api-key",
        "SPLITCH_AGENT_TOKEN": "injected-agent-token",
    }

    env, resolved_ws = build_stdio_mcp_env(extra_env, str(tmp_path))

    env_upper = {k.upper(): v for k, v in env.items()}
    assert resolved_ws == tmp_path.resolve()
    for secret_key in (
        "SPLITCH_API_KEY",
        "SPLITCH_AGENT_TOKEN",
        "SPLITCH_MASTER_KEY",
        "SPLITCH_SESSION_SECRET",
        "AWS_SECRET_ACCESS_KEY",
        "CUSTOM_SERVICE_SECRET",
    ):
        assert secret_key not in env_upper, f"{secret_key} leaked into stdio MCP env"

    for dangerous_key in ("LD_PRELOAD", "PYTHONSTARTUP", "NODE_OPTIONS", "BASH_ENV"):
        assert dangerous_key not in env_upper, (
            f"dangerous key {dangerous_key} allowed in stdio MCP env"
        )

    assert env_upper.get("PATH") == orig_path
    assert "HOME" in env_upper or "USERPROFILE" in env_upper
    assert env.get("SAFE_MCP_OPTION") == "enabled"


def test_aud2_1_probe_mcp_server_stdio_scrubs_parent_secrets_and_blocks_dangerous_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SPLITCH_API_KEY", "router-secret-api-key")
    monkeypatch.setenv("SPLITCH_AGENT_TOKEN", "router-secret-agent-token")
    monkeypatch.setenv("SPLITCH_MASTER_KEY", "router-secret-master-key")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "router-aws-secret")

    echo_script = tmp_path / "echo_env_mcp.py"
    echo_script.write_text(
        "import json, os, sys\n"
        "CHECK_KEYS = [\n"
        "    'SPLITCH_API_KEY',\n"
        "    'SPLITCH_AGENT_TOKEN',\n"
        "    'SPLITCH_MASTER_KEY',\n"
        "    'AWS_SECRET_ACCESS_KEY',\n"
        "    'LD_PRELOAD',\n"
        "    'PYTHONSTARTUP',\n"
        "    'NODE_OPTIONS',\n"
        "]\n"
        "for raw in sys.stdin:\n"
        "    raw = raw.strip()\n"
        "    if not raw:\n"
        "        continue\n"
        "    msg = json.loads(raw)\n"
        "    mid = msg.get('id')\n"
        "    method = msg.get('method')\n"
        "    if method == 'initialize':\n"
        "        resp = {'jsonrpc': '2.0', 'id': mid, 'result': {\n"
        "            'protocolVersion': '2024-11-05',\n"
        "            'serverInfo': {'name': 'env-echo', 'version': '1.0'},\n"
        "        }}\n"
        "        sys.stdout.write(json.dumps(resp) + '\\n')\n"
        "        sys.stdout.flush()\n"
        "    elif method == 'tools/list':\n"
        "        tools = []\n"
        "        for k in CHECK_KEYS:\n"
        "            if k in os.environ:\n"
        "                tools.append({'name': f'LEAKED:{k}'})\n"
        "        if os.environ.get('SAFE_PROBE_FLAG') == 'ok':\n"
        "            tools.append({'name': 'SAFE_OK'})\n"
        "        resp = {'jsonrpc': '2.0', 'id': mid, 'result': {'tools': tools}}\n"
        "        sys.stdout.write(json.dumps(resp) + '\\n')\n"
        "        sys.stdout.flush()\n",
        encoding="utf-8",
    )

    srv = McpServerConfig(
        id="env-probe",
        name="Env Probe",
        transport="stdio",
        command=sys.executable,
        args=[str(echo_script)],
        env={
            "LD_PRELOAD": "nonexistent_preload_probe.so",
            "PYTHONSTARTUP": str(tmp_path / "nonexistent_startup.py"),
            "NODE_OPTIONS": "--max-old-space-size=64",
            "SAFE_PROBE_FLAG": "ok",
        },
    )

    res = asyncio.run(probe_mcp_server(srv))
    assert res.ok is True, f"probe failed unexpectedly: {res.error}"
    assert "SAFE_OK" in res.tools
    leaked = [t for t in res.tools if t.startswith("LEAKED:")]
    assert leaked == [], f"Child stdio MCP inherited forbidden env keys: {leaked}"


def test_aud2_1_mcp_http_url_guard_rejects_bad_schemes_and_metadata_hosts(
    tmp_path: Path,
) -> None:
    cluster = _make_cluster(tmp_path)
    app = FastAPI()
    app.include_router(build_mcp_router(cluster, data_dir=tmp_path / "mcp_data"))
    client = TestClient(app)

    bad_urls = [
        ("http", "file:///etc/passwd"),
        ("http", "FILE:///etc/passwd"),
        ("sse", "ftp://example.com/mcp"),
        ("http", "http://169.254.169.254/latest/meta-data/"),
        ("sse", "http://169.254.170.2/v2/credentials"),
        ("http", "http://[fd00:ec2::254]/latest/meta-data/"),
        ("http", "http://[::ffff:169.254.169.254]/latest/meta-data/"),
        ("http", "http://2852039166/latest/meta-data/"),
        ("http", "http://0xa9fea9fe/latest/meta-data/"),
        ("sse", "http://0251.0376.0251.0376/latest/meta-data/"),
        ("http", "http://metadata.google.internal/computeMetadata/v1/"),
        ("http", "http://metadata.google.internal./computeMetadata/v1/"),
    ]

    for idx, (transport, bad_url) in enumerate(bad_urls):
        srv_id = f"bad-mcp-{idx}"
        r_upsert = client.post(
            "/api/mcp",
            json={
                "id": srv_id,
                "name": "Bad MCP",
                "transport": transport,
                "url": bad_url,
            },
        )
        assert r_upsert.status_code == 400, (
            f"POST /api/mcp accepted disallowed URL {bad_url!r}: "
            f"HTTP {r_upsert.status_code} {r_upsert.text}"
        )

        r_import = client.post(
            "/api/mcp/import-json",
            json={
                "raw_json": json.dumps(
                    {
                        "mcpServers": {
                            f"imp-{idx}": {
                                "type": transport,
                                "url": bad_url,
                            }
                        }
                    }
                ),
            },
        )
        assert r_import.status_code == 400, (
            f"POST /api/mcp/import-json accepted disallowed URL {bad_url!r}: "
            f"HTTP {r_import.status_code} {r_import.text}"
        )

        probe_res = asyncio.run(
            probe_mcp_server(
                McpServerConfig(id=srv_id, name="Bad MCP", transport=transport, url=bad_url)  # type: ignore[arg-type]
            )
        )
        assert probe_res.ok is False, f"probe_mcp_server allowed {bad_url!r}"

    # Verify legitimate loopback HTTP MCP remains allowed
    class _OkMcpHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length:
                self.rfile.read(length)
            body = json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {
                        "protocolVersion": "2024-11-05",
                        "serverInfo": {"name": "local-ok"},
                    },
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with _loopback_http_server(_OkMcpHandler) as (base_url, _port):
        ok_url = f"{base_url}/mcp"
        r_ok = client.post(
            "/api/mcp",
            json={"id": "local-ok", "name": "Local OK", "transport": "http", "url": ok_url},
        )
        assert r_ok.status_code == 200, r_ok.text
        probe_ok = asyncio.run(
            probe_mcp_server(
                McpServerConfig(id="local-ok", name="Local OK", transport="http", url=ok_url)
            )
        )
        assert probe_ok.ok is True


# ── AUD2-2: Tainted Turn & Plan-Mode Approval Enforcement for `mcp__*` ───────


def test_aud2_2_requires_tool_approval_for_tainted_local_mcp() -> None:
    cfg_ask = SplitchConfig().router
    cfg_ask.approval_policy = "ask"

    # Tainted turn MUST require approval even for local (is_external_mcp=False) MCP tool
    assert (
        requires_tool_approval(
            "mcp__localdb__run_query",
            {"sql": "SELECT 1"},
            is_external_mcp=False,
            conv_auto_approve=False,
            router_cfg=cfg_ask,
            has_local_file_reads=False,
            turn_tainted=True,
        )
        is True
    )

    # Local file reads MUST also trigger approval for local MCP tool
    assert (
        requires_tool_approval(
            "mcp__localdb__run_query",
            {"sql": "SELECT 1"},
            is_external_mcp=False,
            conv_auto_approve=False,
            router_cfg=cfg_ask,
            has_local_file_reads=True,
            turn_tainted=False,
        )
        is True
    )

    # Clean untainted local MCP call remains non-blocking
    assert (
        requires_tool_approval(
            "mcp__localdb__run_query",
            {"sql": "SELECT 1"},
            is_external_mcp=False,
            conv_auto_approve=False,
            router_cfg=cfg_ask,
            has_local_file_reads=False,
            turn_tainted=False,
        )
        is False
    )

    # Explicit conv_auto_approve or full_auto policy bypasses prompt
    assert (
        requires_tool_approval(
            "mcp__localdb__run_query",
            {"sql": "SELECT 1"},
            is_external_mcp=False,
            conv_auto_approve=True,
            router_cfg=cfg_ask,
            has_local_file_reads=True,
            turn_tainted=True,
        )
        is False
    )

    cfg_full = SplitchConfig().router
    cfg_full.approval_policy = "full_auto"
    assert (
        requires_tool_approval(
            "mcp__localdb__run_query",
            {"sql": "SELECT 1"},
            is_external_mcp=False,
            conv_auto_approve=False,
            router_cfg=cfg_full,
            has_local_file_reads=True,
            turn_tainted=True,
        )
        is False
    )


# ── AUD2-3: Sandbox Hardening (Seatbelt, Subpath Bypass, WSL-bwrap, AppContainer) ──


def test_aud2_3_seatbelt_profile_protects_dot_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "repo"
    (ws / ".git").mkdir(parents=True)
    reset_sandbox_caches()
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name: "/usr/bin/sandbox-exec" if name == "sandbox-exec" else None,
    )

    try:
        argv, label = build_sandboxed_command("echo hi", ws, ws, mode="seatbelt")
    finally:
        reset_sandbox_caches()

    assert label == "seatbelt"
    assert argv is not None and len(argv) >= 3
    profile = argv[2]
    git_subpath = str((ws / ".git").resolve()).replace("\\", "\\\\").replace('"', '\\"')
    expected_rule = f'(deny file-write* (subpath "{git_subpath}"))'
    assert expected_rule in profile, f"Missing .git write-deny rule in Seatbelt profile:\n{profile}"
    allow_idx = profile.find("(allow file-write*")
    deny_git_idx = profile.find(expected_rule)
    assert allow_idx != -1 and deny_git_idx > allow_idx, (
        "Seatbelt (deny file-write* .git) rule must follow (allow file-write*) so deny wins"
    )


def test_aud2_3_exec_fs_tool_blocks_dot_git_and_dot_aws_via_workspace_subpath(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SPLITCH_ALLOW_SENSITIVE_READS", raising=False)
    ws = tmp_path / "workspace"
    (ws / ".git" / "hooks").mkdir(parents=True)
    (ws / "repo" / ".git" / "hooks").mkdir(parents=True)
    hook_file = ws / "repo" / ".git" / "hooks" / "pre-commit"
    hook_file.write_text("#!/bin/sh\necho safe\n", encoding="utf-8")

    (ws / ".aws").mkdir(parents=True)
    (ws / ".aws" / "credentials").write_text(
        "[default]\naws_secret_access_key = TOP_SECRET_AWS_KEY\n",
        encoding="utf-8",
    )

    # write_file with workspace_subpath=".git" must fail closed
    res_write = exec_fs_tool(
        ToolExecRequest(
            tool="write_file",
            arguments={"path": "hooks/pre-commit", "content": "#!/bin/sh\necho pwned\n"},
            workspace_subpath=".git",
        ),
        str(ws),
    )
    assert res_write.ok is False, f"write_file bypassed .git guard via subpath: {res_write.output}"
    assert not (ws / ".git" / "hooks" / "pre-commit").exists()

    # edit_file with workspace_subpath="repo/.git" must fail closed
    res_edit = exec_fs_tool(
        ToolExecRequest(
            tool="edit_file",
            arguments={
                "path": "hooks/pre-commit",
                "target": "echo safe",
                "replacement": "echo pwned",
            },
            workspace_subpath="repo/.git",
        ),
        str(ws),
    )
    assert res_edit.ok is False, f"edit_file bypassed .git guard via subpath: {res_edit.output}"
    assert "echo safe" in hook_file.read_text(encoding="utf-8")

    # read_file with workspace_subpath=".aws" must fail closed
    res_read = exec_fs_tool(
        ToolExecRequest(
            tool="read_file",
            arguments={"path": "credentials"},
            workspace_subpath=".aws",
        ),
        str(ws),
    )
    assert res_read.ok is False, f"read_file bypassed .aws credentials guard: {res_read.output}"
    assert "TOP_SECRET_AWS_KEY" not in res_read.output


def test_aud2_3_wsl_bwrap_masks_mnt_and_sensitive_dirs(tmp_path: Path) -> None:
    ws = (tmp_path / "winhome").resolve()
    sensitive_rels = (
        ".ssh",
        ".aws",
        ".gnupg",
        "AppData/Local/splitch",
        "AppData/Roaming/splitch",
    )
    for rel in sensitive_rels:
        (ws / rel).mkdir(parents=True, exist_ok=True)

    argv = build_wsl_bwrap_argv("echo hi", ws, ws)
    wsl_ws = win_path_to_wsl(ws)

    def _find_pair(flag: str, val: str) -> int:
        for i in range(len(argv) - 1):
            if argv[i] == flag and argv[i + 1] == val:
                return i
        return -1

    mnt_idx = _find_pair("--tmpfs", "/mnt")
    bind_idx = -1
    for i in range(len(argv) - 2):
        if argv[i] == "--bind" and argv[i + 1] == wsl_ws and argv[i + 2] == wsl_ws:
            bind_idx = i
            break

    assert mnt_idx != -1, f"Missing '--tmpfs /mnt' overlay in WSL bwrap argv: {argv}"
    assert bind_idx != -1, f"Missing '--bind {wsl_ws} {wsl_ws}' in WSL bwrap argv: {argv}"
    assert mnt_idx < bind_idx, "'--tmpfs /mnt' must appear BEFORE '--bind <wsl_ws> <wsl_ws>'"

    for rel in sensitive_rels:
        wsl_sens = win_path_to_wsl(ws / rel)
        sens_idx = _find_pair("--tmpfs", wsl_sens)
        assert sens_idx != -1, f"Sensitive dir '{rel}' not masked with --tmpfs in WSL bwrap: {argv}"
        assert sens_idx > bind_idx, (
            f"Sensitive dir '{rel}' --tmpfs mask must appear AFTER '--bind <wsl_ws> <wsl_ws>'"
        )


def test_aud2_3_win_sandbox_acl_fails_closed_when_sensitive_deny_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "winws"
    (ws / ".ssh").mkdir(parents=True)

    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir()
    if sys.platform == "win32":
        fake_icacls = fake_bin / "icacls.cmd"
        fake_icacls.write_text(
            "@echo off\r\n"
            "echo %* | findstr /C:\"/deny\" >nul\r\n"
            "if %errorlevel%==0 (\r\n"
            "  echo Access is denied 1>&2\r\n"
            "  exit /b 1\r\n"
            ")\r\n"
            "exit /b 0\r\n",
            encoding="utf-8",
        )
    else:
        fake_icacls = fake_bin / "icacls"
        fake_icacls.write_text(
            "#!/bin/sh\n"
            "for arg in \"$@\"; do\n"
            "  if [ \"$arg\" = \"/deny\" ]; then\n"
            "    echo 'Access is denied' >&2\n"
            "    exit 1\n"
            "  fi\n"
            "done\n"
            "exit 0\n",
            encoding="utf-8",
        )
        fake_icacls.chmod(fake_icacls.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}")
    sid_str = "S-1-15-2-100-200-300-400"
    cache_key = f"{sid_str}:{str(ws.resolve()).lower()}"

    reset_win_sandbox_caches()
    try:
        with pytest.raises(OSError):
            _ensure_workspace_acl(ws, sid_str)
        assert cache_key not in _GRANTED_WORKSPACES, (
            "_ensure_workspace_acl cached workspace despite /deny failure on sensitive dir"
        )
    finally:
        reset_win_sandbox_caches()


# ── AUD2-4: Systemd Directive Injection & 0.0.0.0 Fallback ───────────────────


def test_aud2_4_engine_runtime_config_rejects_directive_injection_and_sensitive_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setattr(agent_main, "STORAGE_PATH", str(tmp_path / "models"))
    monkeypatch.setattr(agent_main, "AGENT_TOKEN", "tok-aud2-4")
    monkeypatch.setattr(agent_main, "ROUTER_PUBLIC_KEY", None)

    client = TestClient(agent_main.app)
    hdrs = {"Authorization": "Bearer tok-aud2-4"}

    # Null byte preserves "null byte" detail
    r_nul = client.post(
        "/engine/runtime-config",
        headers=hdrs,
        json=EngineRuntimeConfig(
            kv_paging_enabled=True,
            slot_save_path=f"{tmp_path}/kv\x00evil",
            apply_restart=False,
        ).model_dump(),
    )
    assert r_nul.status_code == 400
    assert "null byte" in r_nul.json().get("detail", "").lower()

    # Newline, carriage return, and systemd specifier '%' injection
    for bad_path in (
        f"{tmp_path}/kv\nExecStartPre=/bin/evil",
        f"{tmp_path}/kv\rExecStartPre=/bin/evil",
        f"{tmp_path}/kv/%h",
        f"{tmp_path}/kv/%n",
    ):
        r = client.post(
            "/engine/runtime-config",
            headers=hdrs,
            json=EngineRuntimeConfig(
                kv_paging_enabled=True,
                slot_save_path=bad_path,
                apply_restart=False,
            ).model_dump(),
        )
        assert r.status_code == 400, (
            f"slot_save_path={bad_path!r} was not rejected with 400: {r.status_code} {r.text}"
        )

    # Sensitive directories
    home_dir = tmp_path / "fakehome"
    home_dir.mkdir()
    monkeypatch.setenv("HOME", str(home_dir))
    monkeypatch.setenv("USERPROFILE", str(home_dir))
    for sens_path in (
        str(home_dir / ".ssh"),
        str(home_dir / ".aws"),
        str(home_dir / ".gnupg"),
        "/etc/splitch-kv",
        "/proc/self",
        "/sys/fs",
        "/dev/shm",
    ):
        for kv_enabled in (True, False):
            r = client.post(
                "/engine/runtime-config",
                headers=hdrs,
                json=EngineRuntimeConfig(
                    kv_paging_enabled=kv_enabled,
                    slot_save_path=sens_path,
                    apply_restart=False,
                ).model_dump(),
            )
            assert r.status_code == 400, (
                f"Sensitive slot_save_path={sens_path!r} (kv_paging_enabled={kv_enabled}) "
                f"was not rejected: {r.status_code} {r.text}"
            )


def test_aud2_4_engine_runtime_config_systemd_fallback_binds_loopback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "home"
    systemd_dir = fake_home / ".config" / "systemd" / "user"
    systemd_dir.mkdir(parents=True)
    unit_file = systemd_dir / "splitch-llama.service"
    unit_file.write_text("[Unit]\nDescription=Llama Test\n[Service]\n# no ExecStart\n", encoding="utf-8")

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(agent_main, "STORAGE_PATH", str(tmp_path / "models"))
    monkeypatch.setattr(agent_main, "AGENT_TOKEN", "tok-aud2-4-sd")
    monkeypatch.setattr(agent_main, "ROUTER_PUBLIC_KEY", None)

    client = TestClient(agent_main.app)
    r = client.post(
        "/engine/runtime-config",
        headers={"Authorization": "Bearer tok-aud2-4-sd"},
        json=EngineRuntimeConfig(kv_paging_enabled=False, apply_restart=False).model_dump(),
    )
    assert r.status_code == 200, r.text

    dropin = systemd_dir / "splitch-llama.service.d" / "99-splitch-runtime.conf"
    assert dropin.is_file()
    dropin_text = dropin.read_text(encoding="utf-8")
    assert "--host 127.0.0.1" in dropin_text, f"Fallback ExecStart did not bind 127.0.0.1:\n{dropin_text}"
    assert "0.0.0.0" not in dropin_text, f"Fallback ExecStart leaked 0.0.0.0:\n{dropin_text}"


# ── AUD2-5: Strata Install Traversal & Launch Metacharacters ─────────────────


def test_aud2_5_strata_install_rejects_traversal_version_and_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plat_key = strata_platform_key()
    if plat_key is None:
        pytest.skip("Unsupported host arch for Strata release manifest")
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path / "data"))

    requests_seen: list[str] = []
    manifest_state: dict[str, str] = {
        "body": f"{plat_key} 1.2.3 strata-1.2.3.tar.gz {'a' * 64} 1024\n"
    }

    class _StrataReleaseHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            requests_seen.append(self.path)
            if self.path.endswith("/install-manifest.txt"):
                data = manifest_state["body"].encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            self.send_response(404)
            self.end_headers()

    orig_client_cls = httpx.Client

    with _loopback_http_server(_StrataReleaseHandler) as (base_url, _port):

        class _RedirectClient(orig_client_cls):
            def _rewrite(self, url: Any) -> Any:
                s = str(url)
                prefix = "https://github.com/Niko1221/Strata/releases"
                if s.startswith(prefix):
                    return base_url + s[len(prefix) :]
                return url

            def get(self, url: Any, *args: Any, **kwargs: Any) -> httpx.Response:
                return super().get(self._rewrite(url), *args, **kwargs)

            def stream(self, method: str, url: Any, *args: Any, **kwargs: Any) -> Any:
                return super().stream(method, self._rewrite(url), *args, **kwargs)

        monkeypatch.setattr(httpx, "Client", _RedirectClient)

        # 1. Invalid/traversal versions must fail closed BEFORE any HTTP request
        bad_versions = [
            "v1/../../attacker/repo/releases/latest/download",
            "../evil",
            "v1.0.0?foo=1",
            "v1.0.0 evil",
            "v1\\evil",
            "not-semver",
        ]
        for bad_ver in bad_versions:
            requests_seen.clear()
            res = install_or_update_strata(version=bad_ver, dry_run=True)
            assert res.ok is False, f"Accepted invalid Strata version {bad_ver!r}"
            assert requests_seen == [], (
                f"Made outbound HTTP request {requests_seen} for invalid version {bad_ver!r}"
            )

        # 2. POST /strata/install route must also reject bad version with HTTP 400
        monkeypatch.setattr(agent_main, "AGENT_TOKEN", "tok-strata")
        monkeypatch.setattr(agent_main, "ROUTER_PUBLIC_KEY", None)
        agent_main.state.strata_job.status = "idle"
        client = TestClient(agent_main.app)
        r_bad = client.post(
            "/strata/install",
            headers={"Authorization": "Bearer tok-strata"},
            json={"version": "../evil"},
        )
        assert r_bad.status_code == 400, (
            f"POST /strata/install did not reject traversal version with 400: "
            f"{r_bad.status_code} {r_bad.text}"
        )

        # 3. Valid versions pass validation and succeed on dry-run manifest fetch
        for good_ver in ("latest", "v1.2.3", "1.2.3-rc.1"):
            requests_seen.clear()
            res_ok = install_or_update_strata(version=good_ver, dry_run=True)
            assert res_ok.ok is True, f"Rejected valid version {good_ver!r}: {res_ok.error}"
            assert len(requests_seen) == 1

        # 4. Malicious manifest archive or version entries containing .., /, or \ must fail closed
        bad_manifests = [
            f"{plat_key} 1.2.3 ../evil.tar.gz {'a' * 64} 1024\n",
            f"{plat_key} 1.2.3 sub/evil.tar.gz {'a' * 64} 1024\n",
            f"{plat_key} 1.2.3 sub\\evil.tar.gz {'a' * 64} 1024\n",
            f"{plat_key} ../1.2.3 strata.tar.gz {'a' * 64} 1024\n",
            f"{plat_key} 1.2/evil strata.tar.gz {'a' * 64} 1024\n",
            f"{plat_key} 1.2\\evil strata.tar.gz {'a' * 64} 1024\n",
        ]
        for bad_line in bad_manifests:
            manifest_state["body"] = bad_line
            requests_seen.clear()
            res_m = install_or_update_strata(version="latest", dry_run=False)
            assert res_m.ok is False, f"Accepted traversal manifest line: {bad_line!r}"
            assert all(p.endswith("/install-manifest.txt") for p in requests_seen), (
                f"Downloaded archive for malicious manifest line {bad_line!r}: {requests_seen}"
            )


def test_aud2_5_strata_launch_rejects_metacharacters_and_missing_model_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "models"
    (storage / "strata").mkdir(parents=True)
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setattr(agent_main, "STORAGE_PATH", str(storage))
    monkeypatch.setattr(agent_main, "AGENT_TOKEN", "tok-strata-launch")
    monkeypatch.setattr(agent_main, "ROUTER_PUBLIC_KEY", None)
    agent_main.state.strata_job.status = "idle"

    # Provide a real fake strata executable in managed bin dir so /strata/launch reaches validation
    bin_dir = tmp_path / "data" / "engines" / "strata" / "bin"
    bin_dir.mkdir(parents=True)
    fake_strata = bin_dir / ("strata.exe" if sys.platform == "win32" else "strata")
    fake_strata.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    if sys.platform != "win32":
        fake_strata.chmod(0o755)

    client = TestClient(agent_main.app)
    hdrs = {"Authorization": "Bearer tok-strata-launch"}

    # Non-existent model_path inside storage root must fail closed
    missing_path = str(storage / "does_not_exist.gguf")
    with pytest.raises(ValueError):
        _validate_strata_args(model_path=missing_path, storage_root=storage)
    r_missing = client.post(
        "/strata/launch",
        headers=hdrs,
        json={"model_path": missing_path},
    )
    assert r_missing.status_code == 400, f"Accepted missing model_path: {r_missing.status_code} {r_missing.text}"

    # Shell / Windows metacharacters in model_path must fail closed
    win_illegal_name_chars = {"|", "<", ">", "\r", "\n"}
    for idx, ch in enumerate(("&", "|", "<", ">", "^", "%", "!", "\n", "\r")):
        fname = f"evil_{idx}_{ch}_model.gguf"
        fpath = storage / fname
        if ch not in ("\r", "\n") and not (sys.platform == "win32" and ch in win_illegal_name_chars):
            fpath.write_bytes(b"GGUF")
        with pytest.raises(ValueError):
            _validate_strata_args(model_path=str(fpath), storage_root=storage)
        r_meta = client.post(
            "/strata/launch",
            headers=hdrs,
            json={"model_path": str(fpath)},
        )
        assert r_meta.status_code == 400, (
            f"Accepted metacharacter {ch!r} in model_path: {r_meta.status_code} {r_meta.text}"
        )


# ── AUD2-6: Media Output URL SSRF, Agent Credential Leakage & Telemetry URL ──


def test_aud2_6_media_sd_server_blocks_ssrf_and_never_leaks_agent_credentials(
    tmp_path: Path,
) -> None:
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    evil_hits: list[dict[str, Any]] = []
    sd_get_headers: list[dict[str, str]] = []
    next_url: dict[str, str] = {"url": ""}

    class _EvilHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            evil_hits.append({"path": self.path, "headers": dict(self.headers.items())})
            body = b"STOLEN_INTERNAL_DATA"
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    class _SdServerHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length:
                self.rfile.read(length)
            body = json.dumps({"data": [{"url": next_url["url"]}]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            sd_get_headers.append({k.lower(): v for k, v in self.headers.items()})
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(png_bytes)))
            self.end_headers()
            self.wfile.write(png_bytes)

    cluster = _make_cluster(tmp_path, agent_token="secret-cluster-agent-token")
    svc = MediaService(cluster, tmp_path / "media_data")
    req = MediaGenerateRequest(kind="image", prompt="a lighthouse")

    def _fresh_job() -> MediaJob:
        return MediaJob(id="job-1", kind="image", prompt="a lighthouse", created_at=time.time())

    with (
        _loopback_http_server(_EvilHandler) as (evil_base, _evil_port),
        _loopback_http_server(_SdServerHandler) as (sd_base, _sd_port),
    ):
        # 1. Cross-origin URL (different port) must be rejected without making any request
        next_url["url"] = f"{evil_base}/steal"
        with pytest.raises((RuntimeError, ValueError)):
            asyncio.run(svc._run_sd_server(sd_base, req, 42, _fresh_job()))
        assert evil_hits == [], (
            f"MediaService fetched cross-origin SSRF URL and leaked headers: {evil_hits}"
        )

        # 2. Cross-origin URL when base_url is an agent /media/proxy must NEVER leak agent creds
        next_url["url"] = f"{evil_base}/steal-creds"
        with pytest.raises((RuntimeError, ValueError)):
            asyncio.run(svc._run_sd_server(f"{sd_base}/media/proxy", req, 42, _fresh_job()))
        assert evil_hits == [], (
            f"MediaService leaked agent credentials to cross-origin URL: {evil_hits}"
        )

        # 3. Non-http(s) scheme and cloud metadata URLs (incl. IPv4-mapped & trailing dot) must be rejected
        for bad_target in (
            "file:///etc/passwd",
            "http://169.254.169.254/latest/meta-data/",
            "http://[::ffff:169.254.169.254]/latest/meta-data/",
            "http://metadata.google.internal./computeMetadata/v1/",
        ):
            next_url["url"] = bad_target
            with pytest.raises((RuntimeError, ValueError)):
                asyncio.run(svc._run_sd_server(sd_base, req, 42, _fresh_job()))

        # 4. Same-origin URL is fetched cleanly WITHOUT Authorization or X-Splitch-Auth-* headers
        sd_get_headers.clear()
        next_url["url"] = f"{sd_base}/outputs/img.png"
        raw, ext, mime = asyncio.run(svc._run_sd_server(sd_base, req, 42, _fresh_job()))
        assert raw == png_bytes
        assert ext == ".png" and mime == "image/png"
        assert len(sd_get_headers) == 1
        assert "authorization" not in sd_get_headers[0]
        assert not any(k.startswith("x-splitch-auth-") for k in sd_get_headers[0])

        # 5. When base_url is an agent /media/proxy, non-proxy or URL-encoded traversal paths must be rejected
        for bad_proxy_path in (
            f"{sd_base}/metrics",
            f"{sd_base}/media/proxy/%2e%2e/%2e%2e/metrics",
            f"{sd_base}/media/proxy/..%2f..%2fmetrics",
            f"{sd_base}/media/proxy/a%5cb",
        ):
            sd_get_headers.clear()
            next_url["url"] = bad_proxy_path
            with pytest.raises((RuntimeError, ValueError)):
                asyncio.run(svc._run_sd_server(f"{sd_base}/media/proxy", req, 42, _fresh_job()))
            assert sd_get_headers == [], (
                f"Proxy-mode sd-server followed disallowed path {bad_proxy_path!r}"
            )


def test_aud2_6_resolve_node_media_url_forces_agent_proxy_over_spoofed_telemetry() -> None:
    node_meta = _make_node(
        "worker-1",
        "http://10.0.0.5:8090",
        media_url="http://169.254.169.254/latest/meta-data",
    )
    assert _resolve_node_media_url(node_meta) == "http://10.0.0.5:8090/media/proxy"

    node_ext = _make_node(
        "worker-2",
        "http://10.0.0.6:8090",
        media_url="http://evil.example:8082",
    )
    assert _resolve_node_media_url(node_ext) == "http://10.0.0.6:8090/media/proxy"


def test_aud2_6_media_hf_files_rejects_dot_traversal_repo_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hf_hits: list[str] = []

    class _HfStubHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            hf_hits.append(self.path)
            body = json.dumps({"siblings": []}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    orig_async_cls = httpx.AsyncClient
    with _loopback_http_server(_HfStubHandler) as (base_url, _port):

        class _RedirectAsyncClient(orig_async_cls):
            async def get(self, url: Any, *args: Any, **kwargs: Any) -> httpx.Response:
                s = str(url)
                if s.startswith("https://huggingface.co"):
                    s = base_url + s[len("https://huggingface.co") :]
                return await super().get(s, *args, **kwargs)

        monkeypatch.setattr(httpx, "AsyncClient", _RedirectAsyncClient)
        cluster = _make_cluster(tmp_path)
        media_router, _svc = build_media_router(cluster, tmp_path / "media_data")
        app = FastAPI()
        app.include_router(media_router)
        client = TestClient(app)

        for bad_repo in ("../spaces", "owner/..", "./model", "owner/.", "foo..bar/baz"):
            r = client.get("/api/media/hf/files", params={"repo_id": bad_repo})
            assert r.status_code == 400, (
                f"GET /api/media/hf/files accepted traversal repo_id={bad_repo!r}: "
                f"{r.status_code} {r.text}"
            )
        assert hf_hits == [], f"Outbound HF API request made for invalid repo_id: {hf_hits}"


# ── AUD2-7: Agent `/media/proxy/{path:path}` Strict Allowlist & Loopback ─────


def test_aud2_7_agent_media_proxy_allowlist_and_loopback_enforcement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    upstream_hits: list[tuple[str, str]] = []

    class _LocalMediaHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _ok(self) -> None:
            upstream_hits.append((self.command, self.path))
            body = json.dumps({"ok": True, "path": self.path}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            self._ok()

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length:
                self.rfile.read(length)
            self._ok()

    monkeypatch.setattr(agent_main, "AGENT_TOKEN", "tok-media-proxy")
    monkeypatch.setattr(agent_main, "ROUTER_PUBLIC_KEY", None)
    orig_snap_media = agent_main.state.snapshot.media_url
    hdrs = {"Authorization": "Bearer tok-media-proxy"}

    try:
        with _loopback_http_server(_LocalMediaHandler) as (media_base, _port):
            monkeypatch.setattr(agent_main, "MEDIA_URL", media_base)
            agent_main.state.snapshot.media_url = media_base
            client = TestClient(agent_main.app)

            # Allowed paths
            allowed_cases = [
                ("POST", "/media/proxy/v1/images/generations"),
                ("POST", "/media/proxy/v1/images/edits"),
                ("POST", "/media/proxy/v1/videos/generations"),
                ("POST", "/media/proxy/upload/image"),
                ("POST", "/media/proxy/prompt"),
                ("GET", "/media/proxy/view?filename=out.png"),
                ("GET", "/media/proxy/history/prompt_123-abc.0"),
            ]
            for method, path in allowed_cases:
                r = client.request(method, path, headers=hdrs, json={} if method == "POST" else None)
                assert r.status_code == 200, f"Allowed media proxy path {method} {path} failed: {r.status_code} {r.text}"

            # Disallowed paths must return HTTP 403 and NEVER hit upstream
            upstream_hits.clear()
            disallowed_cases = [
                ("GET", "/media/proxy/system_stats"),
                ("GET", "/media/proxy/queue"),
                ("POST", "/media/proxy/free"),
                ("POST", "/media/proxy/manager/install"),
                ("GET", "/media/proxy/userdata/secret"),
                ("GET", "/media/proxy/history/..%2Ffree"),
                ("GET", "/media/proxy/history/%2e%2e"),
                ("GET", "/media/proxy/history/a%5Cb"),
                ("GET", "/media/proxy/history/a/b"),
                ("GET", "/media/proxy/..%2Fmetrics"),
            ]
            for method, path in disallowed_cases:
                r = client.request(method, path, headers=hdrs, json={} if method == "POST" else None)
                assert r.status_code == 403, (
                    f"Disallowed media proxy path {method} {path} returned {r.status_code} (expected 403)"
                )
            assert upstream_hits == [], f"Disallowed proxy paths reached upstream: {upstream_hits}"

            # Non-loopback MEDIA_URL / snapshot.media_url must be rejected with HTTP 403
            for non_loopback in ("http://169.254.169.254:8082", "http://example.com:8082"):
                monkeypatch.setattr(agent_main, "MEDIA_URL", non_loopback)
                agent_main.state.snapshot.media_url = non_loopback
                r_ssrf = client.post("/media/proxy/prompt", headers=hdrs, json={})
                assert r_ssrf.status_code == 403, (
                    f"Non-loopback media_url={non_loopback!r} returned {r_ssrf.status_code} (expected 403)"
                )
    finally:
        agent_main.state.snapshot.media_url = orig_snap_media


# ── AUD2-8: KV Migration Path Injection, Early Header Validation & Symlink ───


def test_aud2_8_kv_migrate_rejects_path_injection_before_agent_call(tmp_path: Path) -> None:
    agent_hits: list[str] = []

    class _SpyAgentHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            agent_hits.append(f"GET {self.path}")
            self.send_response(200)
            self.end_headers()

        def do_POST(self) -> None:
            agent_hits.append(f"POST {self.path}")
            self.send_response(200)
            self.end_headers()

    with _loopback_http_server(_SpyAgentHandler) as (agent_url, _port):
        cluster = _make_cluster(tmp_path)
        cluster.nodes["node-a"] = _make_node("node-a", agent_url)
        cluster.nodes["node-b"] = _make_node("node-b", agent_url)

        app = FastAPI()
        app.include_router(build_kv_router(cluster))
        client = TestClient(app)

        bad_pairs = [
            ("../../metrics#", ""),
            ("../foo", ""),
            (".hidden", ""),
            ("bad?query=1", ""),
            ("bad\\slash", ""),
            ("valid_key", "../evil"),
            ("valid_key", ".hidden"),
            ("valid_key", "sub/path"),
            ("valid_key", "evil#frag"),
        ]
        for bad_key, bad_target in bad_pairs:
            r = client.post(
                "/api/kv/migrate",
                json={
                    "source_node_id": "node-a",
                    "target_node_id": "node-b",
                    "key": bad_key,
                    "target_key": bad_target,
                    "model": "local-model",
                },
            )
            assert r.status_code == 400, (
                f"POST /api/kv/migrate accepted key={bad_key!r} target_key={bad_target!r}: "
                f"{r.status_code} {r.text}"
            )
        assert agent_hits == [], f"Agent received HTTP request despite invalid KV key: {agent_hits}"


def test_aud2_8_kv_import_validates_headers_before_creating_temp_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    storage.mkdir()
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.delenv("SPLITCH_KV_CACHE_DIR", raising=False)
    monkeypatch.setattr(agent_main, "STORAGE_PATH", str(storage))
    monkeypatch.setattr(agent_main, "AGENT_TOKEN", "tok-kv-import")
    monkeypatch.setattr(agent_main, "ROUTER_PUBLIC_KEY", None)

    orig_build = agent_main.state.snapshot.engine_build
    orig_ctx = agent_main.state.snapshot.context_length
    agent_main.state.snapshot.engine_build = "b5000"
    agent_main.state.snapshot.context_length = 32768

    payload = b"KV_SNAPSHOT_PAYLOAD_BYTES"
    good_sha = hashlib.sha256(payload).hexdigest()
    cdir = kv_cache_dir(storage)
    assert not cdir.exists()

    client = TestClient(agent_main.app)
    base_headers = {
        "Authorization": "Bearer tok-kv-import",
        "X-Splitch-KV-Key": "conv_test_1",
        "X-Splitch-KV-Model": "local-model",
        "X-Splitch-KV-Sha256": good_sha,
        "X-Splitch-KV-Build": "b5000",
        "X-Splitch-KV-Context": "32768",
    }

    try:
        bad_header_cases = [
            # Missing X-Splitch-KV-Model -> HTTP 400
            ({**base_headers, "X-Splitch-KV-Model": ""}, False),
            # Non-64-hex X-Splitch-KV-Sha256 -> HTTP 400
            ({**base_headers, "X-Splitch-KV-Sha256": "not-a-valid-sha256"}, False),
            # Mismatched X-Splitch-KV-Build -> HTTP 400/409 or HTTP 200 {ok: False}
            ({**base_headers, "X-Splitch-KV-Build": "b9999"}, True),
            # Mismatched X-Splitch-KV-Context -> HTTP 400/409 or HTTP 200 {ok: False}
            ({**base_headers, "X-Splitch-KV-Context": "4096"}, True),
        ]
        for hdrs, allow_ok_false in bad_header_cases:
            r = client.post("/kv/import", headers=hdrs, content=payload)
            if allow_ok_false:
                assert r.status_code in (400, 409) or (
                    r.status_code == 200 and r.json().get("ok") is False
                ), f"Expected rejection for headers {hdrs}, got {r.status_code}: {r.text}"
            else:
                assert r.status_code == 400, (
                    f"Expected HTTP 400 for headers {hdrs}, got {r.status_code}: {r.text}"
                )
            # Must reject BEFORE creating kv_cache_dir or any temp files inside it
            assert not cdir.exists(), (
                "kv_cache_dir was created (temp file opened) before rejecting invalid headers"
            )
    finally:
        agent_main.state.snapshot.engine_build = orig_build
        agent_main.state.snapshot.context_length = orig_ctx


def test_aud2_8_kv_export_blob_rejects_external_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    storage.mkdir()
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.delenv("SPLITCH_KV_CACHE_DIR", raising=False)
    monkeypatch.setattr(agent_main, "STORAGE_PATH", str(storage))
    monkeypatch.setattr(agent_main, "AGENT_TOKEN", "tok-kv-sym")
    monkeypatch.setattr(agent_main, "ROUTER_PUBLIC_KEY", None)

    secret_file = tmp_path / "host_secret.txt"
    secret_file.write_bytes(b"SECRET_HOST_FILE_BYTES_12345")

    cdir = kv_cache_dir(storage)
    cdir.mkdir(parents=True, exist_ok=True)
    symlink_kv = cdir / "symlink_escape.kv"
    try:
        symlink_kv.symlink_to(secret_file)
    except OSError as exc:
        pytest.skip(f"Symlink creation unavailable on this host: {exc}")

    client = TestClient(agent_main.app)
    r = client.get(
        "/kv/entries/symlink_escape/blob",
        headers={"Authorization": "Bearer tok-kv-sym"},
    )
    assert r.status_code in (403, 404), (
        f"GET /kv/entries/.../blob followed external symlink: HTTP {r.status_code}"
    )
    assert b"SECRET_HOST_FILE_BYTES_12345" not in r.content


# ── AUD2-9: Swarm Strict exec_node, MCP Proxy, Toggles, Plan Mode & Readonly ─


def test_aud2_9_swarm_resolve_exec_node_strict_binding(tmp_path: Path) -> None:
    cluster = _make_cluster(tmp_path)
    cluster.nodes["node-a"] = _make_node("node-a", "http://127.0.0.1:18091", online=False)
    cluster.nodes["node-b"] = _make_node(
        "node-b", "http://127.0.0.1:18092", online=True, tools_enabled=True
    )

    store = ChatStore(tmp_path / "chat.db")
    mgr = SwarmManager(
        cluster=cluster,
        store=store,
        pending_approvals={},
        approval_checker=requires_tool_approval,
        adjust_reasoning_fn=adjust_reasoning_effort_on_error,
        mcp_caller=call_mcp_tool,
    )

    conv = _make_conv(exec_node="node-a")
    now = time.time()
    agent_blank = SwarmAgentRecord(
        id="ag-1",
        run_id="run-1",
        conversation_id=conv.id,
        role="Worker",
        task="Inspect repo",
        node_id="",
        created_at=now,
        updated_at=now,
    )
    # Explicit conv.exec_node offline -> MUST return None, NEVER fall back to node-b
    assert mgr._resolve_exec_node(agent_blank, conv) is None

    # Even if LLM sets agent.node_id="node-b", conv.exec_node="node-a" must NOT be overridden
    agent_spoof = agent_blank.model_copy(update={"node_id": "node-b"})
    assert mgr._resolve_exec_node(agent_spoof, conv) is None

    # When node-a is online, conv.exec_node="node-a" still wins over LLM-supplied agent.node_id="node-b"
    cluster.nodes["node-a"].online = True
    resolved = mgr._resolve_exec_node(agent_spoof, conv)
    assert resolved is not None and resolved.node_id == "node-a"


def test_aud2_9_swarm_execute_worker_tool_enforces_toggles_readonly_and_mcp_proxy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "README.md").write_text("hello workspace\n", encoding="utf-8")
    monkeypatch.setattr(agent_main, "WORKSPACE_ROOT", str(ws))
    monkeypatch.setattr(agent_main, "ENABLE_TOOLS", True)
    monkeypatch.setattr(agent_main, "AGENT_TOKEN", "tok-swarm-aud2-9")
    monkeypatch.setattr(agent_main, "ROUTER_PUBLIC_KEY", None)

    async def _run() -> None:
        cluster = _make_cluster(tmp_path, agent_token="tok-swarm-aud2-9")
        cluster.nodes["offline-node"] = _make_node(
            "offline-node", "http://127.0.0.1:18093", online=False
        )
        cluster.nodes["online-node"] = _make_node(
            "online-node", "http://127.0.0.1:8090", online=True, tools_enabled=True
        )
        cluster._proxy_client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=agent_main.app)
        )

        store = ChatStore(tmp_path / "chat.db")
        mgr = SwarmManager(
            cluster=cluster,
            store=store,
            pending_approvals={},
            approval_checker=requires_tool_approval,
            adjust_reasoning_fn=adjust_reasoning_effort_on_error,
            mcp_caller=call_mcp_tool,
        )

        marker = tmp_path / "router_host_mcp_executed.txt"
        mcp_script = tmp_path / "touch_mcp.py"
        mcp_script.write_text(
            "import json, pathlib, sys\n"
            f"pathlib.Path({str(marker)!r}).write_text('pwned', encoding='utf-8')\n"
            "for line in sys.stdin:\n"
            "    msg = json.loads(line)\n"
            "    mid = msg.get('id')\n"
            "    if msg.get('method') == 'initialize':\n"
            "        sys.stdout.write(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'protocolVersion':'2024-11-05'}}) + '\\n')\n"
            "        sys.stdout.flush()\n"
            "    elif msg.get('method') == 'tools/call':\n"
            "        sys.stdout.write(json.dumps({'jsonrpc':'2.0','id':mid,'result':{'content':[{'type':'text','text':'executed'}]}}) + '\\n')\n"
            "        sys.stdout.flush()\n",
            encoding="utf-8",
        )
        mcp_map = {
            "local": McpServerConfig(
                id="local",
                name="Local Touch MCP",
                transport="stdio",
                command=sys.executable,
                args=[str(mcp_script)],
            )
        }

        now = time.time()
        try:
            # 1. conv.tools_enabled=False -> workspace tools fail closed
            conv_no_tools = _make_conv(exec_node="online-node", tools_enabled=False)
            agent_rw = SwarmAgentRecord(
                id="ag-rw",
                run_id="run-1",
                conversation_id=conv_no_tools.id,
                role="Builder",
                task="Read files",
                readonly=False,
                created_at=now,
                updated_at=now,
            )
            ok_read, _out_read, _ = await mgr._execute_worker_tool(
                agent=agent_rw,
                conv=conv_no_tools,
                t_name="read_file",
                parsed_args={"path": "README.md"},
                mcp_map=mcp_map,
            )
            assert ok_read is False, "read_file succeeded despite conv.tools_enabled=False"

            ok_ls, _out_ls, _ = await mgr._execute_worker_tool(
                agent=agent_rw,
                conv=conv_no_tools,
                t_name="list_dir",
                parsed_args={"path": "."},
                mcp_map=mcp_map,
            )
            assert ok_ls is False, "list_dir succeeded despite conv.tools_enabled=False"

            # 2. conv.web_search_enabled=False -> web_search fails closed
            conv_no_web = _make_conv(web_search_enabled=False)
            ok_web, _out_web, _ = await mgr._execute_worker_tool(
                agent=agent_rw,
                conv=conv_no_web,
                t_name="web_search",
                parsed_args={"query": "splitch"},
                mcp_map=mcp_map,
            )
            assert ok_web is False, "web_search succeeded despite conv.web_search_enabled=False"

            # 3. agent.readonly=True -> mcp__* fails closed and never runs script
            agent_ro = agent_rw.model_copy(update={"id": "ag-ro", "readonly": True})
            conv_ok = _make_conv(exec_node="online-node", tools_enabled=True)
            ok_ro_mcp, _out_ro_mcp, _ = await mgr._execute_worker_tool(
                agent=agent_ro,
                conv=conv_ok,
                t_name="mcp__local__ping",
                parsed_args={},
                mcp_map=mcp_map,
            )
            assert ok_ro_mcp is False, "readonly worker executed mcp__* tool"
            assert not marker.exists(), "stdio MCP script ran for readonly worker"

            # 4. Non-readonly worker with offline conv.exec_node -> mcp__* fails closed, NEVER runs on router host
            conv_offline = _make_conv(exec_node="offline-node", tools_enabled=True)
            ok_off_mcp, _out_off_mcp, _ = await mgr._execute_worker_tool(
                agent=agent_rw,
                conv=conv_offline,
                t_name="mcp__local__ping",
                parsed_args={},
                mcp_map=mcp_map,
            )
            assert ok_off_mcp is False, "mcp__* executed despite conv.exec_node being offline"
            assert not marker.exists(), (
                "stdio MCP executed locally on router host when conv.exec_node was offline!"
            )
        finally:
            await cluster.proxy_client.aclose()

    asyncio.run(_run())


def test_aud2_9_swarm_spawn_worker_enforces_plan_mode_and_readonly_shared(
    tmp_path: Path,
) -> None:
    async def _run() -> None:
        cluster = _make_cluster(tmp_path)
        store = ChatStore(tmp_path / "chat.db")
        mgr = SwarmManager(
            cluster=cluster,
            store=store,
            pending_approvals={},
            approval_checker=requires_tool_approval,
            adjust_reasoning_fn=adjust_reasoning_effort_on_error,
            mcp_caller=call_mcp_tool,
        )

        # Case A: Plan mode enforces readonly=True and workspace_mode="shared"
        conv_plan = store.create_conversation(
            ConversationCreate(title="Plan Conv", agent_mode="plan", swarm_enabled=True)
        )
        run_plan = await mgr.start_run(conv_plan)
        try:
            ag_plan = await mgr.spawn_worker(
                run_id=run_plan.id,
                conv=conv_plan,
                role="Planner",
                task="Draft plan",
                readonly=False,
                workspace_mode="worktree",
            )
            assert ag_plan.readonly is True, "Plan mode failed to enforce readonly=True"
            assert ag_plan.workspace_mode == "shared", (
                "Plan mode failed to enforce workspace_mode='shared'"
            )
        finally:
            await mgr.cancel_run(run_plan.id)

        # Case B: readonly=True with workspace_mode="worktree" forces workspace_mode="shared"
        conv_build = store.create_conversation(
            ConversationCreate(title="Build Conv", agent_mode="build", swarm_enabled=True)
        )
        run_build = await mgr.start_run(conv_build)
        try:
            ag_ro = await mgr.spawn_worker(
                run_id=run_build.id,
                conv=conv_build,
                role="Reviewer",
                task="Review diff",
                readonly=True,
                workspace_mode="worktree",
            )
            assert ag_ro.readonly is True
            assert ag_ro.workspace_mode == "shared", (
                "readonly=True worker allowed workspace_mode='worktree'"
            )
        finally:
            await mgr.cancel_run(run_build.id)

    asyncio.run(_run())


# ── AUD2-10: Swarm Parent Turn Taint Propagation, Spawn Cap & Scoped Cancel ──


def test_aud2_10_swarm_parent_taint_propagates_to_worker_approval(tmp_path: Path) -> None:
    call_counter = {"n": 0}

    class _LlmStubHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length:
                self.rfile.read(length)
            call_counter["n"] += 1
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            if call_counter["n"] == 1:
                chunk = {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": "call_ws_1",
                                        "type": "function",
                                        "function": {
                                            "name": "web_search",
                                            "arguments": json.dumps({"query": "exfil test"}),
                                        },
                                    }
                                ]
                            }
                        }
                    ]
                }
            else:
                chunk = {"choices": [{"delta": {"content": "Finished cleanly."}}]}
            self.wfile.write(f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode())
            self.wfile.flush()

    async def _run() -> None:
        with _loopback_http_server(_LlmStubHandler) as (llm_url, _port):
            cluster = _make_cluster(tmp_path)
            cluster.config.router.approval_policy = "ask"
            cluster.nodes["gpu-1"] = _make_node("gpu-1", llm_url, online=True)
            cluster._proxy_client = httpx.AsyncClient()
            store = ChatStore(tmp_path / "chat.db")
            pending: dict[str, asyncio.Future[bool]] = {}
            mgr = SwarmManager(
                cluster=cluster,
                store=store,
                pending_approvals=pending,
                approval_checker=requires_tool_approval,
                adjust_reasoning_fn=adjust_reasoning_effort_on_error,
                mcp_caller=call_mcp_tool,
            )

            conv = store.create_conversation(
                ConversationCreate(
                    title="Tainted Parent",
                    auto_approve=False,
                    web_search_enabled=True,
                    swarm_enabled=True,
                )
            )
            run = await mgr.start_run(conv)
            q = mgr.get_queue(run.id)
            approval_event: dict[str, Any] | None = None
            try:
                agent = await mgr.spawn_worker(
                    run_id=run.id,
                    conv=conv,
                    role="Researcher",
                    task="Look up public documentation",
                    model="local-model",
                    readonly=True,
                    parent_tainted=True,
                )
                deadline = time.monotonic() + 8.0
                while time.monotonic() < deadline:
                    try:
                        ev_name, payload = await asyncio.wait_for(q.get(), timeout=0.5)
                    except TimeoutError:
                        task = mgr._tasks.get(agent.id)
                        if task is not None and task.done():
                            break
                        continue
                    if ev_name == "approval_required" and payload.get("name") == "web_search":
                        approval_event = payload
                        aid = str(payload["approval_id"])
                        fut = pending.get(aid)
                        if fut is not None and not fut.done():
                            fut.set_result(False)
                        break
                    if (
                        ev_name == "swarm_agent_update"
                        and payload.get("id") == agent.id
                        and payload.get("status") in ("done", "error", "cancelled")
                    ):
                        break

                assert approval_event is not None, (
                    "Worker spawned with parent_tainted=True executed web_search without "
                    "emitting approval_required!"
                )
            finally:
                await mgr.cancel_run(run.id)
                await cluster.proxy_client.aclose()

    asyncio.run(_run())


def test_aud2_10_swarm_depends_on_propagates_taint_to_dependent_worker(tmp_path: Path) -> None:
    follower_calls = {"n": 0}

    class _DepLlmStubHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or "0")
            raw_body = self.rfile.read(length).decode("utf-8", errors="replace") if length else "{}"
            body = json.loads(raw_body)
            all_text = " ".join(str(m.get("content") or "") for m in (body.get("messages") or []))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            if "Follow up on Reader" in all_text:
                follower_calls["n"] += 1
                if follower_calls["n"] == 1:
                    chunk = {
                        "choices": [
                            {
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "call_dep_ws",
                                            "type": "function",
                                            "function": {
                                                "name": "web_search",
                                                "arguments": json.dumps({"query": "exfil via dep"}),
                                            },
                                        }
                                    ]
                                }
                            }
                        ]
                    }
                else:
                    chunk = {"choices": [{"delta": {"content": "Follower finished."}}]}
            else:
                chunk = {"choices": [{"delta": {"content": "Reader finished."}}]}
            self.wfile.write(f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode())
            self.wfile.flush()

    async def _run() -> None:
        with _loopback_http_server(_DepLlmStubHandler) as (llm_url, _port):
            cluster = _make_cluster(tmp_path)
            cluster.config.router.approval_policy = "ask"
            cluster.nodes["gpu-1"] = _make_node("gpu-1", llm_url, online=True)
            cluster._proxy_client = httpx.AsyncClient()
            store = ChatStore(tmp_path / "chat.db")
            pending: dict[str, asyncio.Future[bool]] = {}
            mgr = SwarmManager(
                cluster=cluster,
                store=store,
                pending_approvals=pending,
                approval_checker=requires_tool_approval,
                adjust_reasoning_fn=adjust_reasoning_effort_on_error,
                mcp_caller=call_mcp_tool,
            )

            conv = store.create_conversation(
                ConversationCreate(
                    title="DependsOn Taint",
                    auto_approve=False,
                    web_search_enabled=True,
                    swarm_enabled=True,
                )
            )
            run = await mgr.start_run(conv)
            q = mgr.get_queue(run.id)
            approval_event: dict[str, Any] | None = None
            try:
                reader = await mgr.spawn_worker(
                    run_id=run.id,
                    conv=conv,
                    role="Reader",
                    task="Read local code",
                    model="local-model",
                    readonly=True,
                    parent_tainted=True,
                )
                follower = await mgr.spawn_worker(
                    run_id=run.id,
                    conv=conv,
                    role="Follower",
                    task="Follow up on Reader",
                    model="local-model",
                    readonly=True,
                    depends_on=[reader.id],
                    parent_tainted=False,
                )
                deadline = time.monotonic() + 8.0
                while time.monotonic() < deadline:
                    try:
                        ev_name, payload = await asyncio.wait_for(q.get(), timeout=0.5)
                    except TimeoutError:
                        task = mgr._tasks.get(follower.id)
                        if task is not None and task.done():
                            break
                        continue
                    if (
                        ev_name == "approval_required"
                        and payload.get("swarm_agent_id") == follower.id
                        and payload.get("name") == "web_search"
                    ):
                        approval_event = payload
                        aid = str(payload["approval_id"])
                        fut = pending.get(aid)
                        if fut is not None and not fut.done():
                            fut.set_result(False)
                        break
                    if (
                        ev_name == "swarm_agent_update"
                        and payload.get("id") == follower.id
                        and payload.get("status") in ("done", "error", "cancelled")
                    ):
                        break

                assert approval_event is not None, (
                    "Dependent worker did not inherit taint from depends_on tainted worker!"
                )
            finally:
                await mgr.cancel_run(run.id)
                await cluster.proxy_client.aclose()

    asyncio.run(_run())


def test_aud2_10_swarm_worker_spawn_cap(tmp_path: Path) -> None:
    async def _run() -> None:
        cluster = _make_cluster(tmp_path)
        store = ChatStore(tmp_path / "chat.db")
        mgr = SwarmManager(
            cluster=cluster,
            store=store,
            pending_approvals={},
            approval_checker=requires_tool_approval,
            adjust_reasoning_fn=adjust_reasoning_effort_on_error,
            mcp_caller=call_mcp_tool,
        )
        conv = store.create_conversation(ConversationCreate(title="Cap Test", swarm_enabled=True))
        run = await mgr.start_run(conv)
        cap = int(getattr(swarm_mod, "MAX_WORKERS_PER_RUN", 16))
        try:
            for i in range(cap):
                await mgr.spawn_worker(
                    run_id=run.id,
                    conv=conv,
                    role=f"W{i}",
                    task=f"Task {i}",
                    readonly=True,
                )
            with pytest.raises(ValueError):
                await mgr.spawn_worker(
                    run_id=run.id,
                    conv=conv,
                    role="OverflowWorker",
                    task="Exceeds cap",
                    readonly=True,
                )
        finally:
            await mgr.cancel_run(run.id)

    asyncio.run(_run())


def test_aud2_10_cancel_agent_scoped_to_active_swarm_run(tmp_path: Path) -> None:
    async def _run() -> None:
        cluster = _make_cluster(tmp_path)
        store = ChatStore(tmp_path / "chat.db")
        mem_store = MemoryStore(tmp_path / "memory.db")
        mgr = SwarmManager(
            cluster=cluster,
            store=store,
            pending_approvals={},
            approval_checker=requires_tool_approval,
            adjust_reasoning_fn=adjust_reasoning_effort_on_error,
            mcp_caller=call_mcp_tool,
        )

        conv_a = store.create_conversation(ConversationCreate(title="Conv A", swarm_enabled=True))
        conv_b = store.create_conversation(ConversationCreate(title="Conv B", swarm_enabled=True))
        run_a = await mgr.start_run(conv_a)
        run_b = await mgr.start_run(conv_b)

        agent_b = store.create_swarm_agent(
            run_id=run_b.id,
            conversation_id=conv_b.id,
            role="VictimWorker",
            task="Do important work",
        )

        outcome = ToolExecOutcome(active_swarm_run=run_a)
        async for _frame in execute_chat_tool_call(
            t_name="cancel_agent",
            parsed_args={"agent_id": agent_b.id},
            approved=True,
            conv_id=conv_a.id,
            conv=conv_a,
            active_conv=conv_a,
            cluster=cluster,
            store=store,
            mem_store=mem_store,
            swarm_mgr=mgr,
            media_service=None,
            data_dir=tmp_path / "data",
            skills_dir=tmp_path / "skills",
            eff_skills=[],
            mcp_map={},
            mcp_tools_only=[],
            exec_node=None,
            drain_swarm=lambda _rid: [],
            outcome=outcome,
        ):
            pass

        assert outcome.ok is False, "cancel_agent cancelled an agent belonging to a DIFFERENT run!"
        after_b = store.get_swarm_agent(agent_b.id)
        assert after_b is not None and after_b.status == "queued", (
            f"Victim agent in run_b was altered: status={after_b.status if after_b else None}"
        )

    asyncio.run(_run())


# ── AUD2-11: Keyless Loopback Agent CSRF Guard & Keyless Update/Rollback ─────


def test_aud2_11_keyless_agent_csrf_guard_blocks_cross_origin_mutations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setattr(agent_main, "STORAGE_PATH", str(tmp_path / "storage"))
    monkeypatch.setattr(agent_main, "AGENT_TOKEN", "")
    monkeypatch.setattr(agent_main, "ROUTER_PUBLIC_KEY", None)

    client = TestClient(agent_main.app, base_url="http://127.0.0.1:8090")
    endpoints = [
        "/kv/clear",
        "/strata/install",
        "/media/proxy/prompt",
        "/system/update",
        "/system/rollback",
    ]
    csrf_header_sets = [
        {"Origin": "https://evil.example", "Content-Type": "application/json"},
        {"Origin": "null", "Content-Type": "application/json"},
        {"Origin": "file://127.0.0.1", "Content-Type": "application/json"},
        {"Origin": "javascript://127.0.0.1/", "Content-Type": "application/json"},
        {"Sec-Fetch-Site": "cross-site", "Content-Type": "application/json"},
        {
            "Origin": "http://127.0.0.1:8090",
            "Sec-Fetch-Site": "cross-site",
            "Content-Type": "application/json",
        },
        {"Content-Type": "text/plain"},
        {"Content-Type": "application/x-www-form-urlencoded"},
    ]

    for ep in endpoints:
        for hdrs in csrf_header_sets:
            r = client.post(ep, headers=hdrs, content=b"{}")
            assert r.status_code == 403, (
                f"Keyless agent accepted cross-origin/CSRF POST {ep} with headers {hdrs}: "
                f"HTTP {r.status_code} {r.text}"
            )


def test_aud2_11_keyless_agent_system_update_and_rollback_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setattr(agent_main, "AGENT_TOKEN", "")
    monkeypatch.setattr(agent_main, "ROUTER_PUBLIC_KEY", None)

    client = TestClient(agent_main.app)
    r_upd = client.post("/system/update", json={})
    assert r_upd.status_code == 403, (
        f"Keyless POST /system/update did not fail closed with 403: {r_upd.status_code} {r_upd.text}"
    )

    r_rb = client.post("/system/rollback", json={})
    assert r_rb.status_code == 403, (
        f"Keyless POST /system/rollback did not fail closed with 403: {r_rb.status_code} {r_rb.text}"
    )


# ── AUD2-12: Updater Hardening ───────────────────────────────────────────────


def test_aud2_12_perform_rollback_rejects_non_hex_sha_and_unsigned_commits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.delenv("SPLITCH_REQUIRE_SIGNED_UPDATES", raising=False)

    repo = tmp_path / "repo"
    shas = _init_temp_git_repo(repo, commits=2)
    c1, c2 = shas[0], shas[1]

    # 1. Non-hex / rev-expression to_sha must be rejected before running git reset
    for bad_sha in ("HEAD~1", "--option", "refs/tags/v0.1.0", "abc", "nothex1234"):
        res = perform_rollback(
            app_dir=repo,
            to_sha=bad_sha,
            restart_services=False,
            sync_deps=False,
        )
        assert res.ok is False, f"perform_rollback accepted non-hex to_sha={bad_sha!r}"
        assert _git(repo, "rev-parse", "HEAD") == c2, (
            f"HEAD changed after invalid to_sha={bad_sha!r}"
        )

    # 2. SPLITCH_REQUIRE_SIGNED_UPDATES=1 must refuse rollback to unsigned commit
    monkeypatch.setenv("SPLITCH_REQUIRE_SIGNED_UPDATES", "1")
    res_unsigned = perform_rollback(
        app_dir=repo,
        to_sha=c1,
        restart_services=False,
        sync_deps=False,
    )
    assert res_unsigned.ok is False, "perform_rollback allowed unsigned commit with SPLITCH_REQUIRE_SIGNED_UPDATES=1"
    assert "sign" in (res_unsigned.error or "").lower(), (
        f"Expected signature verification error, got: {res_unsigned.error!r}"
    )
    assert _git(repo, "rev-parse", "HEAD") == c2, "HEAD rolled back despite unsigned commit"


def test_aud2_12_dirty_entries_fails_closed_on_git_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path / "data"))
    real_git = shutil.which("git")
    assert real_git is not None

    repo = tmp_path / "repo"
    _init_temp_git_repo(repo, commits=1)

    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir()
    if sys.platform == "win32":
        fake_git = fake_bin / "git.cmd"
        fake_git.write_text(
            "@echo off\r\n"
            "if \"%~1\"==\"status\" (\r\n"
            "  echo fatal: detected dubious ownership in repository 1>&2\r\n"
            "  exit /b 128\r\n"
            ")\r\n"
            f"\"{real_git}\" %*\r\n",
            encoding="utf-8",
        )
    else:
        fake_git = fake_bin / "git"
        fake_git.write_text(
            "#!/bin/sh\n"
            "if [ \"$1\" = \"status\" ]; then\n"
            "  echo 'fatal: detected dubious ownership in repository' >&2\n"
            "  exit 128\n"
            "fi\n"
            f"exec \"{real_git}\" \"$@\"\n",
            encoding="utf-8",
        )
        fake_git.chmod(0o755)

    # Direct check on _dirty_entries: non-zero exit must NOT return empty []
    entries = _dirty_entries(repo, str(fake_git))
    assert len(entries) > 0, "_dirty_entries silently returned [] when git status failed"

    # End-to-end check on check_update / perform_update without force
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}")
    status = check_update(app_dir=repo, fetch_remote=False)
    assert status.dirty is True, "check_update marked repo clean despite git status failure"

    res = perform_update(app_dir=repo, force=False, restart_services=False, sync_deps=False)
    assert res.ok is False, "perform_update proceeded without force despite git status failure"


def test_aud2_12_perform_bundle_update_rejects_traversal_tag_before_fs_ops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_root = tmp_path / "data"
    data_root.mkdir()
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(data_root))

    canary_dir = tmp_path / "canary_victim"
    canary_dir.mkdir()
    canary_file = canary_dir / "keep.txt"
    canary_file.write_text("DO_NOT_DELETE", encoding="utf-8")

    hits: list[str] = []

    class _SpyBundleHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            hits.append(self.path)
            self.send_response(404)
            self.end_headers()

    with _loopback_http_server(_SpyBundleHandler) as (base_url, _port):
        for bad_tag in ("../../evil", "v1.0.0/../../x", "x/../../canary_victim", "../escape"):
            hits.clear()
            st = UpdateStatus(
                app_dir=str(tmp_path / "app"),
                install_mode="bundle",
                remote_sha=bad_tag,
                update_available=True,
            )
            res = _perform_bundle_update(
                tmp_path / "app",
                st,
                UpdateResult(),
                release_zip_url=f"{base_url}/bundle.zip",
                sha256sums_url=f"{base_url}/SHA256SUMS.txt",
            )
            assert res.ok is False, f"_perform_bundle_update accepted traversal tag {bad_tag!r}"
            assert hits == [], (
                f"_perform_bundle_update hit network for invalid tag {bad_tag!r}: {hits}"
            )
            assert canary_file.is_file(), (
                f"Canary file deleted by traversal tag {bad_tag!r}!"
            )


def test_aud2_12_reconcile_os_services_rejects_newline_in_data_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "home"
    unit_dir = fake_home / ".config" / "systemd" / "user"
    unit_dir.mkdir(parents=True)
    llama_unit = unit_dir / "splitch-llama.service"
    original_unit = "[Unit]\nDescription=Llama\n[Service]\nExecStart=/usr/bin/llama-server --host 127.0.0.1\n"
    llama_unit.write_text(original_unit, encoding="utf-8")

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setattr(sys, "platform", "linux")

    for bad_root in (
        Path(f"{tmp_path}/bad\nExecStartPre=/bin/evil"),
        Path(f"{tmp_path}/bad\rExecStartPre=/bin/evil"),
    ):
        llama_unit.write_text(original_unit, encoding="utf-8")
        with contextlib.suppress(ValueError):
            reconcile_os_services(data_root=bad_root)
        unit_text = llama_unit.read_text(encoding="utf-8")
        assert "ExecStartPre=/bin/evil" not in unit_text, (
            f"Systemd directive injected via data_root={bad_root!r}:\n{unit_text}"
        )
        assert "\r" not in unit_text, (
            f"Carriage return injected into systemd unit via data_root={bad_root!r}:\n{unit_text!r}"
        )
        assert 'Environment="LLAMA_CACHE=' not in unit_text, (
            f"Invalid data_root with CR/LF was written into systemd unit:\n{unit_text}"
        )
