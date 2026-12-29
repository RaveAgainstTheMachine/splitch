"""Independent verification suite for Splitch S3:
- Zero silent cross-node fallback (`resolve_exec_node`, `_execute_workspace_agent_tool`)
- Node-bound Ed25519 & HMAC tool approval signatures + agent replay rejection
- Agent-side per-workspace ACL (`deny` < `read-only` < `read-write` < `exec`)
- First-class workspace-tied chats (`owner_id` migration/fork, 409 binding lock, fork overrides)
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.agent import main as agent_main
from backend.agent.workspace_acl import effective_workspace_acl, load_workspace_acl
from backend.router.chat_api import ChatStore, build_chat_router
from backend.router.chat_builtin_tools import _execute_workspace_agent_tool
from backend.router.chat_mcp import _mcp_approval_headers, resolve_exec_node
from backend.router.config import SplitchConfig
from backend.router.telemetry import ClusterState
from backend.shared.models import (
    AgentMcpExecRequest,
    ChatMessageRecord,
    ConversationCreate,
    ConversationSummary,
    NodeStatus,
    NodeTelemetry,
)
from backend.shared.secrets import (
    generate_ed25519_keypair,
    load_ed25519_private_key,
    load_ed25519_public_key,
    sign_agent_request_ed25519,
    sign_tool_approval_ed25519,
    verify_tool_approval_ed25519,
)
from backend.shared.security import NonceReplayCache, sign_tool_approval, verify_tool_approval


def _make_node(
    node_id: str,
    *,
    online: bool,
    tools_enabled: bool = True,
    agent_url: str = "http://127.0.0.1:9999",
) -> NodeStatus:
    return NodeStatus(
        node_id=node_id,
        display_name=node_id,
        online=online,
        agent_url=agent_url,
        engine_url="http://127.0.0.1:8080",
        telemetry=NodeTelemetry(
            node_id=node_id,
            platform="linux",
            timestamp=time.time(),
            tools_enabled=tools_enabled,
        ),
    )


# ---------------------------------------------------------------------------
# 1. Zero silent cross-node fallback
# ---------------------------------------------------------------------------


def test_resolve_exec_node_strict_binding_no_fallback(tmp_path: Path) -> None:
    cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
    cluster.nodes = {
        "pc": _make_node("pc", online=False, tools_enabled=True, agent_url="http://127.0.0.1:19001"),
        "macmini": _make_node(
            "macmini", online=True, tools_enabled=True, agent_url="http://127.0.0.1:19002"
        ),
    }

    # Explicit offline node MUST return None (never silently fall back to macmini)
    assert resolve_exec_node(cluster, "pc") is None
    assert resolve_exec_node(cluster, "  pc  ") is None

    # Explicit unknown node MUST return None
    assert resolve_exec_node(cluster, "nonexistent-node") is None

    # Explicit online node resolves to that exact node
    resolved_mac = resolve_exec_node(cluster, "macmini")
    assert resolved_mac is not None and resolved_mac.node_id == "macmini"

    # Unbound ("") still auto-selects first online tools-enabled node
    auto_selected = resolve_exec_node(cluster, "")
    assert auto_selected is not None and auto_selected.node_id == "macmini"
    assert resolve_exec_node(cluster, "   ") == auto_selected

    # Unbound falls back to online node without tools_enabled only when no tools-enabled node is online
    cluster.nodes = {
        "plain": _make_node(
            "plain", online=True, tools_enabled=False, agent_url="http://127.0.0.1:19003"
        ),
        "tools-node": _make_node(
            "tools-node", online=True, tools_enabled=True, agent_url="http://127.0.0.1:19004"
        ),
    }
    preferred = resolve_exec_node(cluster, "")
    assert preferred is not None and preferred.node_id == "tools-node"

    cluster.nodes["tools-node"].online = False
    fallback_plain = resolve_exec_node(cluster, "")
    assert fallback_plain is not None and fallback_plain.node_id == "plain"


def test_execute_workspace_agent_tool_pauses_when_bound_node_offline(tmp_path: Path) -> None:
    received_requests: list[tuple[str, dict[str, str], dict[str, Any]]] = []

    class _RecordingHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length) if length else b"{}"
            hdrs = {k.lower(): v for k, v in self.headers.items()}
            received_requests.append((self.path, hdrs, json.loads(raw_body.decode("utf-8"))))
            payload = json.dumps({"ok": True, "output": "executed-on-macmini"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _RecordingHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        port = srv.server_address[1]
        priv_path, pub_compact = generate_ed25519_keypair(
            tmp_path / "router_ed25519.pem",
            tmp_path / "router_ed25519.pub",
        )
        priv = load_ed25519_private_key(str(priv_path))
        pub = load_ed25519_public_key(pub_compact)

        cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
        cluster.router_private_key = priv
        cluster.nodes = {
            "pc": _make_node("pc", online=False, tools_enabled=True, agent_url="http://127.0.0.1:1"),
            "macmini": _make_node(
                "macmini", online=True, tools_enabled=True, agent_url=f"http://127.0.0.1:{port}"
            ),
        }

        conv_bound_pc = ConversationSummary(
            id="conv-pc",
            title="PC Workspace",
            exec_node="pc",
            workspace_subpath="repo-a",
            created_at=1.0,
            updated_at=1.0,
        )
        ok, out, diff, verif, sbox = asyncio.run(
            _execute_workspace_agent_tool(
                cluster=cluster,
                active_conv=conv_bound_pc,
                conv=conv_bound_pc,
                t_name="write_file",
                parsed_args={"path": "a.txt", "content": "hi"},
            )
        )
        assert ok is False
        assert out == "Bound workspace node 'pc' is offline — tool execution paused (no cross-node fallback)."
        assert (diff, verif, sbox) == (None, None, None)
        assert received_requests == []

        # Bound to online node dispatches with node-bound Ed25519 headers
        conv_bound_mac = ConversationSummary(
            id="conv-mac",
            title="Mac Workspace",
            exec_node="macmini",
            workspace_subpath="repo-b",
            created_at=1.0,
            updated_at=1.0,
        )
        ok2, out2, _, _, _ = asyncio.run(
            _execute_workspace_agent_tool(
                cluster=cluster,
                active_conv=conv_bound_mac,
                conv=conv_bound_mac,
                t_name="write_file",
                parsed_args={"path": "b.txt", "content": "ok"},
            )
        )
        assert ok2 is True
        assert out2 == "executed-on-macmini"
        assert len(received_requests) == 1
        req_path, req_hdrs, req_json = received_requests[0]
        assert req_path == "/tools/execute"
        assert req_hdrs["x-splitch-approval-node"] == "macmini"
        assert req_json["workspace_subpath"] == "repo-b"
        assert verify_tool_approval_ed25519(
            pub,
            req_hdrs["x-splitch-approval-ts"],
            req_hdrs["x-splitch-approval-sig"],
            "write_file",
            {"path": "b.txt", "content": "ok"},
            "repo-b",
            nonce=req_hdrs["x-splitch-approval-nonce"],
            target_node_id="macmini",
        )
        assert not verify_tool_approval_ed25519(
            pub,
            req_hdrs["x-splitch-approval-ts"],
            req_hdrs["x-splitch-approval-sig"],
            "write_file",
            {"path": "b.txt", "content": "ok"},
            "repo-b",
            nonce=req_hdrs["x-splitch-approval-nonce"],
            target_node_id="pc",
        )
    finally:
        srv.shutdown()
        srv.server_close()


def test_mcp_approval_headers_bind_target_node(tmp_path: Path) -> None:
    priv_path, pub_compact = generate_ed25519_keypair(
        tmp_path / "router_ed25519.pem",
        tmp_path / "router_ed25519.pub",
    )
    priv = load_ed25519_private_key(str(priv_path))
    pub = load_ed25519_public_key(pub_compact)

    cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
    cluster.router_private_key = priv
    payload = AgentMcpExecRequest(
        server_id="fs",
        command="npx",
        args=["-y", "server"],
        env={},
        workspace_subpath="proj",
        action="call_tool",
        tool_name="read",
        arguments={"p": "x"},
    )
    hdrs = _mcp_approval_headers(cluster, payload, target_node_id="macmini")
    assert hdrs["X-Splitch-Approval-Node"] == "macmini"
    expected_args = {
        "server_id": payload.server_id,
        "command": payload.command,
        "args": payload.args,
        "env": payload.env,
        "action": payload.action,
        "tool_name": payload.tool_name,
        "arguments": payload.arguments,
    }
    assert verify_tool_approval_ed25519(
        pub,
        hdrs["X-Splitch-Approval-Ts"],
        hdrs["X-Splitch-Approval-Sig"],
        "mcp_execute",
        expected_args,
        "proj",
        nonce=hdrs["X-Splitch-Approval-Nonce"],
        target_node_id="macmini",
    )
    assert not verify_tool_approval_ed25519(
        pub,
        hdrs["X-Splitch-Approval-Ts"],
        hdrs["X-Splitch-Approval-Sig"],
        "mcp_execute",
        expected_args,
        "proj",
        nonce=hdrs["X-Splitch-Approval-Nonce"],
        target_node_id="pc",
    )


# ---------------------------------------------------------------------------
# 2. Node-bound Ed25519 & HMAC tool approval signatures + agent replay check
# ---------------------------------------------------------------------------


def test_hmac_and_ed25519_tool_approval_node_binding(tmp_path: Path) -> None:
    secret = "super-secret-agent-token"
    args = {"path": "main.py", "content": "print(1)\n"}
    now = 1_700_000_000

    # HMAC node-bound signature
    ts_h, sig_h = sign_tool_approval(
        secret,
        "write_file",
        args,
        "app",
        timestamp=now,
        nonce="n1",
        target_node_id="pc",
    )
    assert verify_tool_approval(
        secret,
        ts_h,
        sig_h,
        "write_file",
        args,
        "app",
        nonce="n1",
        target_node_id="pc",
        now_ts=now,
        replay_cache=NonceReplayCache(),
    )
    assert not verify_tool_approval(
        secret,
        ts_h,
        sig_h,
        "write_file",
        args,
        "app",
        nonce="n1",
        target_node_id="macmini",
        now_ts=now,
    )
    assert not verify_tool_approval(
        secret,
        ts_h,
        sig_h,
        "write_file",
        args,
        "app",
        nonce="n1",
        target_node_id="",
        now_ts=now,
    )

    # HMAC backward-compatibility when target_node_id=""
    ts_compat, sig_compat = sign_tool_approval(
        secret,
        "write_file",
        args,
        "app",
        timestamp=now,
        nonce="n2",
    )
    assert verify_tool_approval(
        secret,
        ts_compat,
        sig_compat,
        "write_file",
        args,
        "app",
        nonce="n2",
        now_ts=now,
    )
    assert not verify_tool_approval(
        secret,
        ts_compat,
        sig_compat,
        "write_file",
        args,
        "app",
        nonce="n2",
        target_node_id="pc",
        now_ts=now,
    )

    # Ed25519 node-bound signature
    priv_path, pub_compact = generate_ed25519_keypair(
        tmp_path / "router_ed25519.pem",
        tmp_path / "router_ed25519.pub",
    )
    priv = load_ed25519_private_key(str(priv_path))
    pub = load_ed25519_public_key(pub_compact)

    ts_e, sig_e = sign_tool_approval_ed25519(
        priv,
        "write_file",
        args,
        "app",
        timestamp=now,
        nonce="e1",
        target_node_id="pc",
    )
    assert verify_tool_approval_ed25519(
        pub,
        ts_e,
        sig_e,
        "write_file",
        args,
        "app",
        nonce="e1",
        target_node_id="pc",
        now_ts=now,
        replay_cache=NonceReplayCache(),
    )
    assert not verify_tool_approval_ed25519(
        pub,
        ts_e,
        sig_e,
        "write_file",
        args,
        "app",
        nonce="e1",
        target_node_id="macmini",
        now_ts=now,
    )
    assert not verify_tool_approval_ed25519(
        pub,
        ts_e,
        sig_e,
        "write_file",
        args,
        "app",
        nonce="e1",
        target_node_id="",
        now_ts=now,
    )

    # Ed25519 backward-compatibility when target_node_id=""
    ts_ec, sig_ec = sign_tool_approval_ed25519(
        priv,
        "write_file",
        args,
        "app",
        timestamp=now,
        nonce="e2",
    )
    assert verify_tool_approval_ed25519(
        pub,
        ts_ec,
        sig_ec,
        "write_file",
        args,
        "app",
        nonce="e2",
        now_ts=now,
    )


def test_agent_tools_execute_blocks_cross_node_replay(tmp_path: Path, monkeypatch) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.delenv("SPLITCH_WORKSPACE_ACL", raising=False)
    monkeypatch.setattr(agent_main, "WORKSPACE_ROOT", str(ws))
    monkeypatch.setattr(agent_main, "ENABLE_TOOLS", True)

    priv_path, pub_compact = generate_ed25519_keypair(
        tmp_path / "router_ed25519.pem",
        tmp_path / "router_ed25519.pub",
    )
    priv = load_ed25519_private_key(str(priv_path))
    pub = load_ed25519_public_key(pub_compact)

    monkeypatch.setattr(agent_main, "AGENT_TOKEN", "")
    monkeypatch.setattr(agent_main, "ROUTER_PUBLIC_KEY", pub)

    assert agent_main.NODE_ID
    other_node = f"{agent_main.NODE_ID}-other"
    payload = {
        "tool": "write_file",
        "arguments": {"path": "node_check.txt", "content": "ok\n"},
        "workspace_subpath": "",
    }

    tc = TestClient(agent_main.app)

    # Signed for a DIFFERENT node -> 403 cross-node replay blocked
    ts_other, sig_other = sign_tool_approval_ed25519(
        priv,
        payload["tool"],
        payload["arguments"],
        payload["workspace_subpath"],
        nonce="replay-1",
        target_node_id=other_node,
    )
    payload_bytes = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    auth_hdrs = {
        **sign_agent_request_ed25519(
            priv, "POST", "/tools/execute", body=payload_bytes, target_node_id=agent_main.NODE_ID
        ),
        "Content-Type": "application/json",
    }
    r_bad_node = tc.post(
        "/tools/execute",
        headers={
            **auth_hdrs,
            "X-Splitch-Approval-Ts": ts_other,
            "X-Splitch-Approval-Sig": sig_other,
            "X-Splitch-Approval-Nonce": "replay-1",
            "X-Splitch-Approval-Node": other_node,
        },
        content=payload_bytes,
    )
    assert r_bad_node.status_code == 403
    assert "cross-node replay blocked" in r_bad_node.json()["detail"]

    # Stripping X-Splitch-Approval-Node header cannot bypass node-bound signature -> 403
    auth_hdrs2 = {
        **sign_agent_request_ed25519(
            priv, "POST", "/tools/execute", body=payload_bytes, target_node_id=agent_main.NODE_ID
        ),
        "Content-Type": "application/json",
    }
    r_stripped = tc.post(
        "/tools/execute",
        headers={
            **auth_hdrs2,
            "X-Splitch-Approval-Ts": ts_other,
            "X-Splitch-Approval-Sig": sig_other,
            "X-Splitch-Approval-Nonce": "replay-1",
        },
        content=payload_bytes,
    )
    assert r_stripped.status_code == 403

    # Signed for THIS node -> 200
    ts_ok, sig_ok = sign_tool_approval_ed25519(
        priv,
        payload["tool"],
        payload["arguments"],
        payload["workspace_subpath"],
        nonce="match-1",
        target_node_id=agent_main.NODE_ID,
    )
    auth_hdrs3 = {
        **sign_agent_request_ed25519(
            priv, "POST", "/tools/execute", body=payload_bytes, target_node_id=agent_main.NODE_ID
        ),
        "Content-Type": "application/json",
    }
    r_ok = tc.post(
        "/tools/execute",
        headers={
            **auth_hdrs3,
            "X-Splitch-Approval-Ts": ts_ok,
            "X-Splitch-Approval-Sig": sig_ok,
            "X-Splitch-Approval-Nonce": "match-1",
            "X-Splitch-Approval-Node": agent_main.NODE_ID,
        },
        content=payload_bytes,
    )
    assert r_ok.status_code == 200
    assert (ws / "node_check.txt").read_text(encoding="utf-8") == "ok\n"

    # Also verify HMAC mode rejects mismatched X-Splitch-Approval-Node with 403
    tok = "hmac-node-tok"
    monkeypatch.setattr(agent_main, "ROUTER_PUBLIC_KEY", None)
    monkeypatch.setattr(agent_main, "AGENT_TOKEN", tok)
    ts_hmac_bad, sig_hmac_bad = sign_tool_approval(
        tok,
        payload["tool"],
        payload["arguments"],
        payload["workspace_subpath"],
        nonce="hmac-bad-1",
        target_node_id=other_node,
    )
    r_hmac_bad = tc.post(
        "/tools/execute",
        headers={
            "Authorization": f"Bearer {tok}",
            "X-Splitch-Approval-Ts": ts_hmac_bad,
            "X-Splitch-Approval-Sig": sig_hmac_bad,
            "X-Splitch-Approval-Nonce": "hmac-bad-1",
            "X-Splitch-Approval-Node": other_node,
        },
        json=payload,
    )
    assert r_hmac_bad.status_code == 403
    assert "cross-node replay blocked" in r_hmac_bad.json()["detail"]

    # Backward-compatible HMAC signature without target_node_id still succeeds
    ts_hmac_compat, sig_hmac_compat = sign_tool_approval(
        tok,
        payload["tool"],
        payload["arguments"],
        payload["workspace_subpath"],
        nonce="hmac-compat-1",
    )
    r_hmac_compat = tc.post(
        "/tools/execute",
        headers={
            "Authorization": f"Bearer {tok}",
            "X-Splitch-Approval-Ts": ts_hmac_compat,
            "X-Splitch-Approval-Sig": sig_hmac_compat,
            "X-Splitch-Approval-Nonce": "hmac-compat-1",
        },
        json=payload,
    )
    assert r_hmac_compat.status_code == 200


# ---------------------------------------------------------------------------
# 3. Agent-side per-workspace ACL
# ---------------------------------------------------------------------------


def test_workspace_acl_resolution_defaults_and_longest_prefix(tmp_path: Path, monkeypatch) -> None:
    data_root = tmp_path / "data"
    data_root.mkdir()
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(data_root))
    monkeypatch.delenv("SPLITCH_WORKSPACE_ACL", raising=False)

    # Unconfigured -> defaults to "exec", configured=False
    default_lvl, rules, configured = load_workspace_acl()
    assert (default_lvl, rules, configured) == ("exec", {}, False)
    assert effective_workspace_acl("any/repo") == ("exec", False)

    # Missing explicit ACL file path -> fails closed ("deny", configured=True)
    monkeypatch.setenv("SPLITCH_WORKSPACE_ACL", str(tmp_path / "does-not-exist.json"))
    assert load_workspace_acl() == ("deny", {}, True)
    assert effective_workspace_acl("any/repo") == ("deny", True)

    # Corrupt ACL file -> fails closed ("deny")
    bad_file = tmp_path / "bad_acl.json"
    bad_file.write_text("{not-json", encoding="utf-8")
    monkeypatch.setenv("SPLITCH_WORKSPACE_ACL", str(bad_file))
    assert load_workspace_acl() == ("deny", {}, True)
    assert effective_workspace_acl("any/repo") == ("deny", True)

    # Inline JSON with longest-prefix precedence
    acl_doc = {
        "default": "read-only",
        "rules": {
            "secrets": "deny",
            "apps": "read-only",
            "apps/demo": "read-write",
            "apps/demo/sandbox": "exec",
            "apps/demo/sandbox/locked": "deny",
        },
    }
    monkeypatch.setenv("SPLITCH_WORKSPACE_ACL", json.dumps(acl_doc))
    assert effective_workspace_acl("") == ("read-only", True)
    assert effective_workspace_acl("other/proj") == ("read-only", True)
    assert effective_workspace_acl("secrets") == ("deny", True)
    assert effective_workspace_acl("./secrets/keys/") == ("deny", True)
    assert effective_workspace_acl("apps/foo") == ("read-only", True)
    assert effective_workspace_acl("apps/demo") == ("read-write", True)
    assert effective_workspace_acl("apps\\demo\\src") == ("read-write", True)
    assert effective_workspace_acl("apps/demo/sandbox") == ("exec", True)
    assert effective_workspace_acl("apps/demo/sandbox/runner") == ("exec", True)
    assert effective_workspace_acl("apps/demo/sandbox/locked") == ("deny", True)
    assert effective_workspace_acl("apps/demo/sandbox/locked/deep") == ("deny", True)

    # Also test file-based workspace_acl.json under SPLITCH_DATA_ROOT
    monkeypatch.delenv("SPLITCH_WORKSPACE_ACL", raising=False)
    (data_root / "workspace_acl.json").write_text(
        json.dumps({"default": "deny", "rules": {"public": "read-only"}}),
        encoding="utf-8",
    )
    assert effective_workspace_acl("private") == ("deny", True)
    assert effective_workspace_acl("public/docs") == ("read-only", True)


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "verifier@example.com"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Verifier"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    (repo_dir / "README.md").write_text("# Demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )


def test_agent_endpoints_enforce_workspace_acl(tmp_path: Path, monkeypatch) -> None:
    ws = tmp_path / "ws"
    for sub in ("ws_deny", "ws_ro", "ws_rw", "ws_exec"):
        _init_git_repo(ws / sub)
        (ws / sub / "unstaged.txt").write_text("change\n", encoding="utf-8")

    acl_cfg = {
        "default": "deny",
        "rules": {
            "ws_deny": "deny",
            "ws_ro": "read-only",
            "ws_rw": "read-write",
            "ws_exec": "exec",
        },
    }
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setenv("SPLITCH_WORKSPACE_ACL", json.dumps(acl_cfg))

    tok = "acl-test-tok"
    monkeypatch.setattr(agent_main, "WORKSPACE_ROOT", str(ws))
    monkeypatch.setattr(agent_main, "ENABLE_TOOLS", True)
    monkeypatch.setattr(agent_main, "AGENT_TOKEN", tok)
    monkeypatch.setattr(agent_main, "ROUTER_PUBLIC_KEY", None)

    tc = TestClient(agent_main.app)
    auth = {"Authorization": f"Bearer {tok}"}

    def _signed_tool_headers(
        tool: str, arguments: dict[str, Any], subpath: str, nonce: str
    ) -> dict[str, str]:
        ts_s, sig_s = sign_tool_approval(
            tok,
            tool,
            arguments,
            subpath,
            nonce=nonce,
            target_node_id=agent_main.NODE_ID,
        )
        return {
            **auth,
            "X-Splitch-Approval-Ts": ts_s,
            "X-Splitch-Approval-Sig": sig_s,
            "X-Splitch-Approval-Nonce": nonce,
            "X-Splitch-Approval-Node": agent_main.NODE_ID,
        }

    # 1) GET /workspace/file, /tree, /files (require read-only)
    assert tc.get("/workspace/tree", params={"subpath": "ws_deny"}, headers=auth).status_code == 403
    assert tc.get("/workspace/files", params={"subpath": "ws_deny"}, headers=auth).status_code == 403
    assert tc.get("/workspace/file", params={"subpath": "ws_deny", "path": "README.md"}, headers=auth).status_code == 403
    assert tc.get("/workspace/tree", params={"subpath": "ws_ro"}, headers=auth).status_code == 200
    assert tc.get("/workspace/files", params={"subpath": "ws_ro"}, headers=auth).status_code == 200
    r_ro_file = tc.get("/workspace/file", params={"subpath": "ws_ro", "path": "README.md"}, headers=auth)
    assert r_ro_file.status_code == 200
    assert r_ro_file.json()["content"].replace("\r\n", "\n") == "# Demo\n"

    # 2) POST /workspace/agents-md (requires read-write)
    assert (
        tc.post(
            "/workspace/agents-md",
            json={"subpath": "ws_deny", "content": "# Deny"},
            headers=auth,
        ).status_code
        == 403
    )
    assert (
        tc.post(
            "/workspace/agents-md",
            json={"subpath": "ws_ro", "content": "# RO"},
            headers=auth,
        ).status_code
        == 403
    )
    r_rw_md = tc.post(
        "/workspace/agents-md",
        json={"subpath": "ws_rw", "content": "# RW\n"},
        headers=auth,
    )
    assert r_rw_md.status_code == 200
    assert (ws / "ws_rw" / "AGENTS.md").read_text(encoding="utf-8") == "# RW\n"

    # 3) Git read vs write endpoints (/workspace/git/*)
    assert tc.get("/workspace/git/status", params={"subpath": "ws_deny"}, headers=auth).status_code == 403
    assert tc.get("/workspace/git/diff", params={"subpath": "ws_deny", "path": "README.md"}, headers=auth).status_code == 403
    assert tc.get("/workspace/git/graph", params={"subpath": "ws_deny"}, headers=auth).status_code == 403
    assert tc.get("/workspace/git/commit", params={"subpath": "ws_deny", "hash": "HEAD"}, headers=auth).status_code == 403
    assert tc.get("/workspace/git/status", params={"subpath": "ws_ro"}, headers=auth).status_code == 200
    assert tc.get("/workspace/git/diff", params={"subpath": "ws_ro", "path": "README.md"}, headers=auth).status_code == 200
    assert tc.get("/workspace/git/graph", params={"subpath": "ws_ro"}, headers=auth).status_code == 200

    for git_write_path, body_extra in (
        ("/workspace/git/stage", {"paths": ["unstaged.txt"]}),
        ("/workspace/git/unstage", {"paths": ["unstaged.txt"]}),
        ("/workspace/git/discard", {"paths": ["unstaged.txt"]}),
        ("/workspace/git/commit", {"message": "test"}),
        ("/workspace/git/sync", {"action": "fetch"}),
    ):
        assert (
            tc.post(git_write_path, json={"subpath": "ws_deny", **body_extra}, headers=auth).status_code
            == 403
        )
        assert (
            tc.post(git_write_path, json={"subpath": "ws_ro", **body_extra}, headers=auth).status_code
            == 403
        )

    assert (
        tc.post(
            "/workspace/git/stage",
            json={"subpath": "ws_rw", "paths": ["unstaged.txt"]},
            headers=auth,
        ).status_code
        == 200
    )

    # 4) POST /tools/execute
    # read_file requires read-only
    assert (
        tc.post(
            "/tools/execute",
            json={"tool": "read_file", "arguments": {"path": "README.md"}, "workspace_subpath": "ws_deny"},
            headers=auth,
        ).status_code
        == 403
    )
    assert (
        tc.post(
            "/tools/execute",
            json={"tool": "read_file", "arguments": {"path": "README.md"}, "workspace_subpath": "ws_ro"},
            headers=auth,
        ).status_code
        == 200
    )

    # write_file requires read-write (even with valid router approval, read-only gets 403)
    write_args = {"path": "out.txt", "content": "hello\n"}
    for idx, blocked_sub in enumerate(("ws_deny", "ws_ro")):
        r_w_blocked = tc.post(
            "/tools/execute",
            json={"tool": "write_file", "arguments": write_args, "workspace_subpath": blocked_sub},
            headers=_signed_tool_headers("write_file", write_args, blocked_sub, f"w-blk-{idx}"),
        )
        assert r_w_blocked.status_code == 403
        assert "Workspace ACL denied" in r_w_blocked.json()["detail"]

    r_w_ok = tc.post(
        "/tools/execute",
        json={"tool": "write_file", "arguments": write_args, "workspace_subpath": "ws_rw"},
        headers=_signed_tool_headers("write_file", write_args, "ws_rw", "w-ok-1"),
    )
    assert r_w_ok.status_code == 200
    assert (ws / "ws_rw" / "out.txt").read_text(encoding="utf-8") == "hello\n"

    # run_command requires exec (deny, read-only, read-write all get 403 even with valid approval)
    cmd_args = {"command": "echo acl-exec-ok"}
    for idx, blocked_sub in enumerate(("ws_deny", "ws_ro", "ws_rw")):
        r_cmd_blk = tc.post(
            "/tools/execute",
            json={"tool": "run_command", "arguments": cmd_args, "workspace_subpath": blocked_sub},
            headers=_signed_tool_headers("run_command", cmd_args, blocked_sub, f"cmd-blk-{idx}"),
        )
        assert r_cmd_blk.status_code == 403
        assert "Workspace ACL denied" in r_cmd_blk.json()["detail"]

    r_cmd_ok = tc.post(
        "/tools/execute",
        json={"tool": "run_command", "arguments": cmd_args, "workspace_subpath": "ws_exec"},
        headers=_signed_tool_headers("run_command", cmd_args, "ws_exec", "cmd-ok-1"),
    )
    assert r_cmd_ok.status_code == 200
    assert "acl-exec-ok" in r_cmd_ok.json()["output"]

    # 5) POST /mcp/execute requires exec
    mcp_body_base = {
        "server_id": "srv1",
        "command": "echo",
        "args": [],
        "env": {},
        "action": "list_tools",
        "tool_name": "",
        "arguments": {},
    }
    mcp_sign_args = {
        "server_id": "srv1",
        "command": "echo",
        "args": [],
        "env": {},
        "action": "list_tools",
        "tool_name": "",
        "arguments": {},
    }
    for idx, blocked_sub in enumerate(("ws_deny", "ws_ro", "ws_rw")):
        r_mcp_blk = tc.post(
            "/mcp/execute",
            json={**mcp_body_base, "workspace_subpath": blocked_sub},
            headers=_signed_tool_headers("mcp_execute", mcp_sign_args, blocked_sub, f"mcp-blk-{idx}"),
        )
        assert r_mcp_blk.status_code == 403
        assert "Workspace ACL denied" in r_mcp_blk.json()["detail"]

    # Missing approval on ws_exec passes ACL check and fails at _require_tool_approval (distinct detail)
    r_mcp_acl_pass = tc.post(
        "/mcp/execute",
        json={**mcp_body_base, "workspace_subpath": "ws_exec"},
        headers=auth,
    )
    assert r_mcp_acl_pass.status_code == 403
    assert "Workspace ACL denied" not in r_mcp_acl_pass.json()["detail"]
    assert "approval" in r_mcp_acl_pass.json()["detail"].lower()


# ---------------------------------------------------------------------------
# 4. First-class workspace-tied chats & RBAC groundwork
# ---------------------------------------------------------------------------


def test_chat_store_owner_id_migration_and_fork_preservation(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy_chats.db"

    # Build a legacy database WITHOUT owner_id column
    with sqlite3.connect(str(db_path)) as conn:
        conn.executescript(
            """
            CREATE TABLE conversations (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                model TEXT NOT NULL DEFAULT 'auto',
                exec_node TEXT NOT NULL DEFAULT '',
                workspace_subpath TEXT NOT NULL DEFAULT '',
                tools_enabled INTEGER NOT NULL DEFAULT 1,
                web_search_enabled INTEGER NOT NULL DEFAULT 0,
                swarm_enabled INTEGER NOT NULL DEFAULT 0,
                auto_approve INTEGER NOT NULL DEFAULT 0,
                auto_compact INTEGER NOT NULL DEFAULT 1,
                memory_mode TEXT NOT NULL DEFAULT 'read_write',
                pinned INTEGER NOT NULL DEFAULT 0,
                compacted_summary TEXT NOT NULL DEFAULT '',
                compacted_through_ts REAL NOT NULL DEFAULT 0,
                enabled_skills_json TEXT NOT NULL DEFAULT '[]',
                enabled_mcps_json TEXT NOT NULL DEFAULT '[]',
                system_prompt TEXT NOT NULL DEFAULT '',
                owner TEXT NOT NULL DEFAULT 'local',
                deleted_at REAL DEFAULT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE messages (
                id TEXT PRIMARY KEY,
                conversation_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL DEFAULT '',
                reasoning TEXT NOT NULL DEFAULT '',
                images_json TEXT NOT NULL DEFAULT '[]',
                tool_calls_json TEXT NOT NULL DEFAULT '[]',
                tool_call_id TEXT DEFAULT NULL,
                tool_name TEXT DEFAULT NULL,
                meta_json TEXT NOT NULL DEFAULT '{}',
                created_at REAL NOT NULL
            );
            """
        )
        conn.execute(
            """
            INSERT INTO conversations (id, title, exec_node, workspace_subpath, created_at, updated_at)
            VALUES ('legacy1', 'Legacy Chat', 'pc', 'proj-x', 100.0, 100.0)
            """
        )
        conn.execute(
            """
            INSERT INTO messages (id, conversation_id, role, content, created_at)
            VALUES ('m1', 'legacy1', 'user', 'hello', 101.0)
            """
        )

    store = ChatStore(db_path)

    # Verify schema migration added owner_id defaulting to 'admin'
    with sqlite3.connect(str(db_path)) as conn:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(conversations)").fetchall()}
        assert "owner_id" in cols

    legacy_conv = store.get_conversation("legacy1")
    assert legacy_conv is not None
    assert legacy_conv.owner_id == "admin"

    # New conversation defaults to owner_id == 'admin'
    fresh = store.create_conversation(ConversationCreate(title="Fresh"))
    assert fresh.owner_id == "admin"

    # Explicit owner_id is preserved across fork_conversation()
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("UPDATE conversations SET owner_id = 'alice' WHERE id = 'legacy1'")
    forked = store.fork_conversation("legacy1", "m1", "Alice Fork")
    assert forked is not None
    forked_conv, copied = forked
    assert copied == 1
    assert forked_conv.owner_id == "alice"
    assert forked_conv.exec_node == "pc"
    assert forked_conv.workspace_subpath == "proj-x"


def test_patch_workspace_binding_lock_and_fork_override_api(tmp_path: Path) -> None:
    cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
    app = FastAPI()
    app.include_router(build_chat_router(cluster, tmp_path, tmp_path / "skills"))
    tc = TestClient(app)

    # Create unbound conversation, then set initial binding before first message -> 200
    c = tc.post(
        "/api/chat/conversations",
        json={"title": "Bound Chat", "exec_node": "", "workspace_subpath": ""},
    ).json()
    conv_id = c["id"]
    assert c["owner_id"] == "admin"

    r_initial_bind = tc.patch(
        f"/api/chat/conversations/{conv_id}",
        json={"exec_node": "pc", "workspace_subpath": "repo-1"},
    )
    assert r_initial_bind.status_code == 200
    assert r_initial_bind.json()["exec_node"] == "pc"
    assert r_initial_bind.json()["workspace_subpath"] == "repo-1"

    # Still 0 messages -> rebinding to another workspace is allowed
    r_rebind_empty = tc.patch(
        f"/api/chat/conversations/{conv_id}",
        json={"exec_node": "macmini", "workspace_subpath": "repo-2"},
    )
    assert r_rebind_empty.status_code == 200
    assert r_rebind_empty.json()["exec_node"] == "macmini"
    assert r_rebind_empty.json()["workspace_subpath"] == "repo-2"

    # Add first message -> binding becomes locked
    store = ChatStore(tmp_path / "chats.db")
    m1 = store.add_message(
        ChatMessageRecord(
            id="msg-1",
            conversation_id=conv_id,
            role="user",
            content="First message in repo-2",
            created_at=time.time(),
        )
    )
    m2 = store.add_message(
        ChatMessageRecord(
            id="msg-2",
            conversation_id=conv_id,
            role="assistant",
            content="Acknowledged",
            created_at=time.time() + 1.0,
        )
    )

    # Changing exec_node after first message -> 409 Conflict
    r_node_409 = tc.patch(
        f"/api/chat/conversations/{conv_id}",
        json={"exec_node": "pc"},
    )
    assert r_node_409.status_code == 409
    assert "locked" in r_node_409.json()["detail"].lower()

    # Changing workspace_subpath after first message -> 409 Conflict
    r_sub_409 = tc.patch(
        f"/api/chat/conversations/{conv_id}",
        json={"workspace_subpath": "repo-other"},
    )
    assert r_sub_409.status_code == 409
    assert "locked" in r_sub_409.json()["detail"].lower()

    # Changing non-binding metadata (title, model, pinned) and/or sending identical binding -> 200
    r_meta_ok = tc.patch(
        f"/api/chat/conversations/{conv_id}",
        json={
            "title": "Locked But Renamable",
            "model": "smart",
            "pinned": True,
            "exec_node": "macmini",
            "workspace_subpath": "repo-2",
        },
    )
    assert r_meta_ok.status_code == 200
    body_meta = r_meta_ok.json()
    assert body_meta["title"] == "Locked But Renamable"
    assert body_meta["model"] == "smart"
    assert body_meta["pinned"] is True
    assert body_meta["exec_node"] == "macmini"
    assert body_meta["workspace_subpath"] == "repo-2"

    # Fork into a different workspace via exec_node & workspace_subpath overrides
    r_fork = tc.post(
        f"/api/chat/conversations/{conv_id}/fork",
        json={
            "from_message_id": m2.id,
            "title": "Forked To PC",
            "fork_kv": False,
            "exec_node": "pc",
            "workspace_subpath": "repo-pc",
        },
    )
    assert r_fork.status_code == 200
    fork_data = r_fork.json()
    assert fork_data["copied_messages"] == 2
    assert fork_data["conversation"]["exec_node"] == "pc"
    assert fork_data["conversation"]["workspace_subpath"] == "repo-pc"
    assert fork_data["conversation"]["parent_conversation_id"] == conv_id
    assert fork_data["conversation"]["forked_from_message_id"] == m2.id
    assert fork_data["conversation"]["owner_id"] == "admin"

    # Fork without overrides keeps parent binding
    r_fork_same = tc.post(
        f"/api/chat/conversations/{conv_id}/fork",
        json={"from_message_id": m1.id, "fork_kv": False},
    )
    assert r_fork_same.status_code == 200
    assert r_fork_same.json()["copied_messages"] == 1
    assert r_fork_same.json()["conversation"]["exec_node"] == "macmini"
    assert r_fork_same.json()["conversation"]["workspace_subpath"] == "repo-2"
