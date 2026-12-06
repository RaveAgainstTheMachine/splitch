"""Tests for @mention context injection, /skill invocation, workspace file search, and Git Graph."""

from __future__ import annotations

import asyncio
import json
import subprocess
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from backend.agent.workspace_git import (
    get_git_commit_detail,
    get_git_diff,
    get_git_graph,
    get_git_status,
    read_workspace_file,
    run_git_sync,
    search_workspace_files,
)
from backend.router.chat_context import prepare_chat_turn
from backend.router.chat_store import ChatStore
from backend.router.config import SplitchConfig
from backend.router.telemetry import ClusterState
from backend.router.workspace_api import build_workspace_router
from backend.shared.models import ChatMentionRef, ConversationCreate, NodeStatus, NodeTelemetry


def test_search_workspace_files_pruning_and_confinement(tmp_path: Path) -> None:
    (tmp_path / "node_modules" / "pkg").mkdir(parents=True)
    (tmp_path / "node_modules" / "pkg" / "hidden.ts").write_text("x", encoding="utf-8")
    (tmp_path / ".git" / "objects").mkdir(parents=True)
    (tmp_path / ".git" / "objects" / "abc").write_text("x", encoding="utf-8")
    (tmp_path / "src" / "chat").mkdir(parents=True)
    (tmp_path / "src" / "chat" / "Composer.tsx").write_text("export {}", encoding="utf-8")
    (tmp_path / "README.md").write_text("# Docs", encoding="utf-8")

    all_res = search_workspace_files(str(tmp_path), query="", limit=20)
    assert "src/chat/Composer.tsx" in all_res.files
    assert "README.md" in all_res.files
    assert not any("node_modules" in p or ".git" in p for p in all_res.files)

    q_res = search_workspace_files(str(tmp_path), query="composer", limit=20)
    assert q_res.files == ["src/chat/Composer.tsx"]

    with pytest.raises(HTTPException) as exc:
        search_workspace_files(str(tmp_path), subpath="../../etc")
    assert exc.value.status_code == 403


def test_git_graph_commit_detail_and_sync(tmp_path: Path) -> None:
    remote_dir = tmp_path / "remote.git"
    repo_dir = tmp_path / "repo"
    subprocess.run(["git", "init", "--bare", str(remote_dir)], check=True, capture_output=True)
    subprocess.run(["git", "init", str(repo_dir)], check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo_dir, check=True)
    subprocess.run(["git", "remote", "add", "origin", str(remote_dir)], cwd=repo_dir, check=True)

    (repo_dir / "a.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "add", "a.txt"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "feat: initial"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "branch", "-M", "main"], cwd=repo_dir, check=True)
    subprocess.run(["git", "push", "-u", "origin", "main"], cwd=repo_dir, check=True, capture_output=True)

    # Create feature branch + merge commit
    subprocess.run(["git", "checkout", "-b", "feat/graph"], cwd=repo_dir, check=True, capture_output=True)
    (repo_dir / "b.txt").write_text("branch\n", encoding="utf-8")
    subprocess.run(["git", "add", "b.txt"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "feat: branch work"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "checkout", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "merge", "--no-ff", "feat/graph", "-m", "merge: feat/graph"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )

    graph = get_git_graph(str(tmp_path), "repo", limit=20)
    assert graph.is_git_repo is True
    assert graph.branch == "main"
    assert len(graph.commits) == 3
    head_commit = graph.commits[0]
    assert head_commit.subject == "merge: feat/graph"
    assert len(head_commit.parents) == 2
    assert any(r.kind == "head" and r.name == "main" for r in head_commit.refs)

    detail = get_git_commit_detail(str(tmp_path), "repo", graph.commits[1].hash)
    assert detail.subject == "feat: branch work"
    assert "b.txt" in detail.files
    assert "+branch" in detail.diff

    with pytest.raises(HTTPException) as bad_hash:
        get_git_commit_detail(str(tmp_path), "repo", "not-a-valid-hash!!")
    assert bad_hash.value.status_code == 400

    fetch_res = run_git_sync(str(tmp_path), "repo", "fetch")
    assert fetch_res.ok is True
    push_res = run_git_sync(str(tmp_path), "repo", "push")
    assert push_res.ok is True


def test_prepare_chat_turn_mentions_and_invoke_skills(tmp_path: Path) -> None:
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    (ws_dir / "main.py").write_text("def hello():\n    return 'world'\n", encoding="utf-8")

    # Loopback mock agent serving /workspace/file and /workspace/git/status
    class _AgentHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path.startswith("/workspace/file"):
                body = json.dumps(
                    {
                        "path": "main.py",
                        "content": "def hello():\n    return 'world'\n",
                        "language": "python",
                        "size_bytes": 32,
                        "truncated": False,
                        "is_binary": False,
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            pass

    srv = HTTPServer(("127.0.0.1", 0), _AgentHandler)
    t = Thread(target=srv.serve_forever, daemon=True)
    t.start()

    try:
        data_dir = tmp_path / "data"
        skills_dir = data_dir / "skills"
        (skills_dir / "audit-skill").mkdir(parents=True)
        (skills_dir / "audit-skill" / "SKILL.md").write_text(
            "---\nname: Audit Skill\ndescription: Security audit helper\n---\nAlways check boundaries.\n",
            encoding="utf-8",
        )
        scopes_file = data_dir / "scopes.json"

        store = ChatStore(data_dir / "chat.db")
        conv = store.create_conversation(ConversationCreate(title="Mention Test"))
        art = store.upsert_artifact(
            conversation_id=conv.id,
            slug="spec.md",
            title="Spec",
            kind="report",
            content="# Architecture Spec\nUse WAL mode.\n",
            summary="spec",
        )

        cfg = SplitchConfig()
        cluster = ClusterState(cfg)
        cluster.nodes["node-a"] = NodeStatus(
            node_id="node-a",
            display_name="Node A",
            role="gpu",
            agent_url=f"http://127.0.0.1:{srv.server_port}",
            engine_url=f"http://127.0.0.1:{srv.server_port}",
            online=True,
            telemetry=NodeTelemetry(
                node_id="node-a",
                platform="linux",
                timestamp=time.time(),
                tools_enabled=True,
                workspace_root=str(ws_dir),
            ),
        )

        _, turn = asyncio.run(
            prepare_chat_turn(
                conv=conv,
                cluster=cluster,
                store=store,
                data_dir=data_dir,
                skills_dir=skills_dir,
                scopes_file=scopes_file,
                media_service=None,
                user_prompt="Review this",
                mentions=[
                    ChatMentionRef(kind="file", value="main.py", label="main.py"),
                    ChatMentionRef(kind="artifact", value=art.id, label="spec.md"),
                ],
                invoke_skills=["audit-skill", "nonexistent-skill"],
            )
        )

        assert "audit-skill" in turn.eff_skills
        assert "nonexistent-skill" not in turn.eff_skills
        sys_msg = turn.openai_msgs[0]["content"]
        assert "Session State: mode=" in sys_msg
        assert "tools=on" in sys_msg
        assert "User Commands & Mentions: `/plan`, `/build`, `/compact`" in sys_msg
        assert "Always check boundaries." in sys_msg
        assert "User explicitly invoked skill(s) for this turn: `/audit-skill`" in sys_msg
        assert "Pinned @Mention Context:" in sys_msg
        assert "### File `main.py`" in sys_msg
        assert "def hello():" in sys_msg
        assert "### Artifact `spec.md`" in sys_msg
        assert "Use WAL mode." in sys_msg
    finally:
        srv.shutdown()
        srv.server_close()


def test_router_workspace_files_and_git_graph_proxy(tmp_path: Path) -> None:
    repo_dir = tmp_path / "ws"
    repo_dir.mkdir()
    subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=repo_dir, check=True)
    (repo_dir / "app.py").write_text("print(1)\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "init commit"], cwd=repo_dir, check=True, capture_output=True)

    # Loopback agent using real workspace_git functions
    class _RealGitAgent(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path.startswith("/workspace/files"):
                res = search_workspace_files(str(repo_dir), query="app")
                self._json(200, res.model_dump())
            elif self.path.startswith("/workspace/git/graph"):
                res = get_git_graph(str(repo_dir))
                self._json(200, res.model_dump())
            else:
                self._json(404, {"detail": "not found"})

        def _json(self, code: int, payload: dict) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, format: str, *args: object) -> None:
            pass

    srv = HTTPServer(("127.0.0.1", 0), _RealGitAgent)
    t = Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        cfg = SplitchConfig()
        cluster = ClusterState(cfg)
        cluster.nodes["local-ws"] = NodeStatus(
            node_id="local-ws",
            display_name="Local WS",
            role="gpu",
            agent_url=f"http://127.0.0.1:{srv.server_port}",
            engine_url=f"http://127.0.0.1:{srv.server_port}",
            online=True,
            telemetry=NodeTelemetry(
                node_id="local-ws",
                platform="linux",
                timestamp=time.time(),
                tools_enabled=True,
            ),
        )
        app = FastAPI()
        app.include_router(
            build_workspace_router(
                cluster,
                internal_auth_headers_getter=dict,
                app_ref=app,
            )
        )
        with TestClient(app) as client:
            r_files = client.get("/api/nodes/local-ws/workspace/files?q=app")
            assert r_files.status_code == 200
            assert r_files.json()["files"] == ["app.py"]

            r_graph = client.get("/api/nodes/local-ws/git/graph")
            assert r_graph.status_code == 200
            body = r_graph.json()
            assert body["is_git_repo"] is True
            assert body["commits"][0]["subject"] == "init commit"
    finally:
        srv.shutdown()
        srv.server_close()


def test_mentions_truncation_budget_and_deduplication(tmp_path: Path) -> None:
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    (ws_dir / "f1.py").write_text("a" * 9500, encoding="utf-8")
    (ws_dir / "f2.py").write_text("b" * 9500, encoding="utf-8")
    (ws_dir / "f3.py").write_text("c" * 9500, encoding="utf-8")
    (ws_dir / "f4.py").write_text("d" * 2000, encoding="utf-8")

    requested_paths: list[str] = []

    class _FileAgent(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path == "/workspace/file":
                qs = parse_qs(parsed.query)
                rel = (qs.get("path") or [""])[0]
                requested_paths.append(rel)
                try:
                    res = read_workspace_file(str(ws_dir), "", rel)
                    raw = res.model_dump_json().encode("utf-8")
                    self.send_response(200)
                except HTTPException as exc:
                    raw = json.dumps({"detail": exc.detail}).encode("utf-8")
                    self.send_response(exc.status_code)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(raw)
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            pass

    srv = HTTPServer(("127.0.0.1", 0), _FileAgent)
    t = Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        data_dir = tmp_path / "data"
        skills_dir = data_dir / "skills"
        skills_dir.mkdir(parents=True)
        store = ChatStore(data_dir / "chat.db")
        conv = store.create_conversation(ConversationCreate(title="Budget Test"))
        art = store.upsert_artifact(
            conversation_id=conv.id,
            slug="note.md",
            title="Note",
            kind="report",
            content="short artifact note",
            summary="note",
        )

        cfg = SplitchConfig()
        cluster = ClusterState(cfg)
        cluster.nodes["node-a"] = NodeStatus(
            node_id="node-a",
            display_name="Node A",
            role="gpu",
            agent_url=f"http://127.0.0.1:{srv.server_port}",
            engine_url=f"http://127.0.0.1:{srv.server_port}",
            online=True,
            telemetry=NodeTelemetry(
                node_id="node-a",
                platform="linux",
                timestamp=time.time(),
                tools_enabled=True,
                workspace_root=str(ws_dir),
            ),
        )

        _, turn = asyncio.run(
            prepare_chat_turn(
                conv=conv,
                cluster=cluster,
                store=store,
                data_dir=data_dir,
                skills_dir=skills_dir,
                scopes_file=data_dir / "scopes.json",
                media_service=None,
                user_prompt="Check budgets",
                mentions=[
                    ChatMentionRef(kind="artifact", value=art.id, label="note.md"),
                    ChatMentionRef(kind="artifact", value=art.id, label="note-dup"),
                    ChatMentionRef(kind="file", value="f1.py", label="f1.py"),
                    ChatMentionRef(kind="file", value="f1.py", label="f1-dup"),
                    ChatMentionRef(kind="file", value="f2.py", label="f2.py"),
                    ChatMentionRef(kind="file", value="f3.py", label="f3.py"),
                    ChatMentionRef(kind="file", value="f4.py", label="f4.py"),
                ],
            )
        )

        sys_msg = turn.openai_msgs[0]["content"]
        assert requested_paths.count("f1.py") == 1
        assert sys_msg.count("### File `f1.py`") == 1
        assert sys_msg.count("### Artifact `note.md`") == 1
        assert "...[truncated]" in sys_msg
        assert "...[mention budget cap reached]" in sys_msg
        assert "### File `f4.py`" not in sys_msg
        mention_section = sys_msg.split("Pinned @Mention Context:\n", 1)[1]
        assert len(mention_section) <= 24100
    finally:
        srv.shutdown()
        srv.server_close()


def test_mentions_git_diff_and_git_status_loopback(tmp_path: Path) -> None:
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    subprocess.run(["git", "init"], cwd=ws_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=ws_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=ws_dir, check=True)
    (ws_dir / "app.py").write_text("line1\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=ws_dir, check=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=ws_dir, check=True, capture_output=True)
    subprocess.run(["git", "branch", "-M", "main"], cwd=ws_dir, check=True)

    # Unstaged modification + untracked file
    (ws_dir / "app.py").write_text("line1\nmodified_line\n", encoding="utf-8")
    (ws_dir / "new.txt").write_text("untracked\n", encoding="utf-8")

    diff_queries: list[str] = []

    class _GitAgent(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            if parsed.path == "/workspace/git/status":
                res = get_git_status(str(ws_dir))
                raw = res.model_dump_json().encode("utf-8")
                self.send_response(200)
            elif parsed.path == "/workspace/git/diff":
                rel = (qs.get("path") or [""])[0]
                diff_queries.append(rel)
                target = rel or "."
                res = get_git_diff(str(ws_dir), "", target, staged=False)
                raw = res.model_dump_json().encode("utf-8")
                self.send_response(200)
            else:
                raw = b'{"detail":"not found"}'
                self.send_response(404)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, format: str, *args: object) -> None:
            pass

    srv = HTTPServer(("127.0.0.1", 0), _GitAgent)
    t = Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        data_dir = tmp_path / "data"
        skills_dir = data_dir / "skills"
        skills_dir.mkdir(parents=True)
        store = ChatStore(data_dir / "chat.db")
        conv = store.create_conversation(ConversationCreate(title="Git Mention Test"))

        cfg = SplitchConfig()
        cluster = ClusterState(cfg)
        cluster.nodes["node-a"] = NodeStatus(
            node_id="node-a",
            display_name="Node A",
            role="gpu",
            agent_url=f"http://127.0.0.1:{srv.server_port}",
            engine_url=f"http://127.0.0.1:{srv.server_port}",
            online=True,
            telemetry=NodeTelemetry(
                node_id="node-a",
                platform="linux",
                timestamp=time.time(),
                tools_enabled=True,
                workspace_root=str(ws_dir),
            ),
        )

        _, turn = asyncio.run(
            prepare_chat_turn(
                conv=conv,
                cluster=cluster,
                store=store,
                data_dir=data_dir,
                skills_dir=skills_dir,
                scopes_file=data_dir / "scopes.json",
                media_service=None,
                user_prompt="Inspect git changes",
                mentions=[
                    ChatMentionRef(kind="git_status", value="git-status", label="git-status"),
                    ChatMentionRef(kind="git_diff", value="app.py", label="app.py diff"),
                    ChatMentionRef(kind="git_diff", value="all", label="all diff"),
                ],
            )
        )

        sys_msg = turn.openai_msgs[0]["content"]
        assert "### Git Status (branch `main`)" in sys_msg
        assert " M app.py" in sys_msg
        assert "?? new.txt" in sys_msg
        assert "### Git Diff (`app.py`)" in sys_msg
        assert "+modified_line" in sys_msg
        assert "### Git Diff (`workspace`)" in sys_msg
        assert diff_queries == ["app.py", ""]
    finally:
        srv.shutdown()
        srv.server_close()


def test_git_graph_empty_repo_and_invalid_sync(tmp_path: Path) -> None:
    empty_repo = tmp_path / "empty_repo"
    subprocess.run(["git", "init", str(empty_repo)], check=True, capture_output=True)
    non_repo = tmp_path / "non_repo"
    non_repo.mkdir()

    empty_graph = get_git_graph(str(tmp_path), "empty_repo")
    assert empty_graph.is_git_repo is True
    assert empty_graph.commits == []
    assert empty_graph.has_more is False
    assert empty_graph.error is None

    non_graph = get_git_graph(str(tmp_path), "non_repo")
    assert non_graph.is_git_repo is False
    assert non_graph.commits == []

    with pytest.raises(HTTPException) as bad_sync:
        run_git_sync(str(tmp_path), "empty_repo", "rebase")
    assert bad_sync.value.status_code == 400

    with pytest.raises(HTTPException) as missing_commit:
        get_git_commit_detail(str(tmp_path), "empty_repo", "deadbeef")
    assert missing_commit.value.status_code == 404


def test_session_state_and_commands_non_default_flags(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    skills_dir = tmp_path / "skills"
    data_dir.mkdir()
    skills_dir.mkdir()
    store = ChatStore(data_dir / "chat.db")

    conv = store.create_conversation(
        ConversationCreate(
            title="Non-default Session Test",
            agent_mode="plan",
            tools_enabled=False,
            swarm_enabled=True,
            web_search_enabled=True,
            memory_mode="read_only",
            auto_compact=False,
            exec_node="rig-1",
            workspace_subpath=".",
        )
    )

    cfg = SplitchConfig()
    cluster = ClusterState(cfg)

    _, turn = asyncio.run(
        prepare_chat_turn(
            conv=conv,
            cluster=cluster,
            store=store,
            data_dir=data_dir,
            skills_dir=skills_dir,
            scopes_file=data_dir / "scopes.json",
            media_service=None,
            user_prompt="Hello",
        )
    )

    sys_msg = turn.openai_msgs[0]["content"]
    assert "Session State: mode=plan, tools=off, swarm=on, web=on, memory=read_only, auto_compact=off, node=rig-1." in sys_msg
    assert "User Commands & Mentions: `/plan`, `/build`, `/compact`, `/remember`, `/swarm`, `/web`, `/clear`, `/<skill-id>`, plus `@file`, `@artifact`, `@git-diff`, `@git-status`, `@worker`." in sys_msg

