"""Tests for Splitch Phase 1 Long-Term Memory (SQLite FTS5, core memory, /remember, compaction)."""

from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.router.chat_api import ChatStore, build_chat_router
from backend.router.chat_context import execute_memory_tool, prepare_chat_turn, run_compaction
from backend.router.config import SplitchConfig
from backend.router.memory_api import build_memory_router
from backend.router.memory_store import MemoryStore, redact_secrets, sanitize_fts_query
from backend.router.telemetry import ClusterState
from backend.shared.models import (
    AliasConfig,
    ChatMessageRecord,
    ConversationCreate,
    LoadedModel,
    MemoryCreateRequest,
    MemoryUpdateRequest,
    NodeStatus,
    NodeTelemetry,
)


def test_memory_store_fts5_triggers_and_secret_redaction(tmp_path: Path) -> None:
    db = tmp_path / "chats.db"
    ChatStore(db)
    ms = MemoryStore(db)

    # Secret redaction
    redacted = redact_secrets("Use sk-1234567890abcdef1234 and ghp_abcdef1234567890abcd")
    assert "sk-1234567890abcdef1234" not in redacted
    assert "ghp_abcdef1234567890abcd" not in redacted
    assert "[REDACTED_SECRET]" in redacted

    # Punctuation-heavy FTS query never throws syntax error
    assert sanitize_fts_query("backend/router/chat_mcp.py:99 --error!") != ""

    r1 = ms.add_memory(
        MemoryCreateRequest(
            scope="project:ai_orchestrator",
            kind="gotcha",
            content="MCP stdio servers must run on exec_node when workspace is remote.",
            tags=["mcp", "split-brain"],
            file_refs=["backend/router/chat_mcp.py"],
            importance=0.9,
        )
    )
    r2 = ms.add_memory(
        MemoryCreateRequest(
            scope="global",
            kind="core",
            content="Use Qwen3.8+ minimum for coding and instruct tasks.",
            importance=0.95,
        )
    )

    # FTS5 Porter stemming + file_refs match
    hits = ms.search_fts("backend/router/chat_mcp.py remote", scopes=["project:ai_orchestrator"])
    assert len(hits) == 1
    assert hits[0].id == r1.id

    # Update syncs FTS5 trigger
    updated = ms.update_memory(
        r1.id, MemoryUpdateRequest(content="Renamed to exec_node_proxy_fix in chat_mcp.")
    )
    assert updated is not None
    assert ms.search_fts("exec_node_proxy_fix", scopes=["project:ai_orchestrator"])[0].id == r1.id
    assert ms.search_fts("split-brain", scopes=["project:ai_orchestrator"])[0].id == r1.id

    # Core memory budget & scope ordering
    core = ms.list_core_memories(["global", "project:ai_orchestrator"])
    assert [c.id for c in core] == [r2.id]

    # Delete syncs FTS5 trigger
    assert ms.delete_memory(r1.id) is True
    assert ms.search_fts("exec_node_proxy_fix", scopes=["project:ai_orchestrator"]) == []


def test_memory_rest_api_crud_search_and_export(tmp_path: Path) -> None:
    ChatStore(tmp_path / "chats.db")
    ms = MemoryStore(tmp_path / "chats.db")
    app = FastAPI()
    app.include_router(build_memory_router(tmp_path, store=ms))

    with TestClient(app) as tc:
        created = tc.post(
            "/api/memories",
            json={
                "scope": "project:splitch",
                "kind": "decision",
                "content": "SQLite WAL + FTS5 used for Phase 1 memory.",
                "tags": ["sqlite", "fts5"],
                "importance": 0.8,
            },
        )
        assert created.status_code == 200
        mem_id = created.json()["id"]

        listed = tc.get("/api/memories", params={"scope": "project:splitch"})
        assert listed.status_code == 200
        assert len(listed.json()["items"]) == 1

        searched = tc.get("/api/memories", params={"q": "SQLite FTS5"})
        assert searched.status_code == 200
        assert searched.json()["items"][0]["id"] == mem_id

        patched = tc.patch(
            f"/api/memories/{mem_id}",
            json={"content": "SQLite WAL + FTS5 + triggers used for Phase 1 memory."},
        )
        assert patched.status_code == 200
        assert "triggers" in patched.json()["content"]

        exported = tc.get("/api/memories/export")
        assert exported.status_code == 200
        assert "Scope: `project:splitch`" in exported.text
        assert "triggers" in exported.text

        deleted = tc.delete(f"/api/memories/{mem_id}")
        assert deleted.status_code == 200
        assert tc.get("/api/memories").json()["items"] == []


def test_core_memory_injection_and_memory_mode_guards(tmp_path: Path) -> None:
    db = tmp_path / "chats.db"
    store = ChatStore(db)
    ms = MemoryStore(db)
    ms.add_memory(
        MemoryCreateRequest(
            scope="global",
            kind="core",
            content="Always verify with preflight.sh before push.",
            importance=0.9,
        )
    )
    ms.add_memory(
        MemoryCreateRequest(
            scope="project:ai_orchestrator",
            kind="core",
            content="Router runs on mac; exec_node is pc.",
            importance=0.85,
        )
    )
    cluster = ClusterState(SplitchConfig())

    # 1. read_write: injects <core_memory> + read/write memory tools
    conv_rw = store.create_conversation(
        ConversationCreate(model="auto", workspace_subpath="ai_orchestrator", memory_mode="read_write")
    )
    _, turn_rw = asyncio.run(
        prepare_chat_turn(
            conv=conv_rw,
            cluster=cluster,
            store=store,
            data_dir=tmp_path,
            skills_dir=tmp_path / "skills",
            scopes_file=tmp_path / "scopes.json",
            media_service=None,
            memory_store=ms,
        )
    )
    sys_rw = turn_rw.openai_msgs[0]["content"]
    assert "<core_memory>" in sys_rw
    assert "preflight.sh" in sys_rw
    assert "exec_node is pc" in sys_rw
    tool_names_rw = {t["function"]["name"] for t in turn_rw.tools_payload}
    assert {"memory_search", "memory_save", "memory_forget"}.issubset(tool_names_rw)

    # 2. read_only: injects <core_memory> + memory_search only, blocks memory_save
    conv_ro = store.create_conversation(
        ConversationCreate(model="auto", workspace_subpath="ai_orchestrator", memory_mode="read_only")
    )
    _, turn_ro = asyncio.run(
        prepare_chat_turn(
            conv=conv_ro,
            cluster=cluster,
            store=store,
            data_dir=tmp_path,
            skills_dir=tmp_path / "skills",
            scopes_file=tmp_path / "scopes.json",
            media_service=None,
            memory_store=ms,
        )
    )
    tool_names_ro = {t["function"]["name"] for t in turn_ro.tools_payload}
    assert "memory_search" in tool_names_ro
    assert "memory_save" not in tool_names_ro
    ok_save, msg_save = asyncio.run(
        execute_memory_tool(
            "memory_save",
            {"content": "should fail"},
            memory_store=ms,
            conv=conv_ro,
            ws_key="ai_orchestrator",
        )
    )
    assert ok_save is False
    assert "read_only" in msg_save

    # 3. off: omits <core_memory> and all memory tools
    conv_off = store.create_conversation(
        ConversationCreate(model="auto", workspace_subpath="ai_orchestrator", memory_mode="off")
    )
    _, turn_off = asyncio.run(
        prepare_chat_turn(
            conv=conv_off,
            cluster=cluster,
            store=store,
            data_dir=tmp_path,
            skills_dir=tmp_path / "skills",
            scopes_file=tmp_path / "scopes.json",
            media_service=None,
            memory_store=ms,
        )
    )
    assert "<core_memory>" not in turn_off.openai_msgs[0]["content"]
    assert not any(
        t["function"]["name"].startswith("memory_") for t in turn_off.tools_payload
    )


def test_remember_slash_command_shortcut(tmp_path: Path) -> None:
    cluster = ClusterState(SplitchConfig())
    ms = MemoryStore(tmp_path / "chats.db")
    app = FastAPI()
    app.include_router(build_chat_router(cluster, tmp_path, tmp_path / "skills", memory_store=ms))

    with TestClient(app) as tc:
        conv = tc.post(
            "/api/chat/conversations",
            json={"model": "auto", "workspace_subpath": "ai_orchestrator"},
        ).json()
        res = tc.post(
            f"/api/chat/conversations/{conv['id']}/send",
            json={"content": "/remember Qwen3.8+ minimum for coding"},
        )
        assert res.status_code == 200
        assert "Remembered in `project:ai_orchestrator`" in res.text

        saved = ms.list_core_memories(["project:ai_orchestrator"])
        assert len(saved) == 1
        assert saved[0].content == "Qwen3.8+ minimum for coding"


def test_structured_compaction_preserves_failed_approaches(tmp_path: Path) -> None:
    call_count = 0

    class _CompactHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            nonlocal call_count
            call_count += 1
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            if call_count == 1:
                content = (
                    "## Active Goal\nFix MCP\n\n"
                    "## Confirmed Facts & Paths\n- backend/router/chat_mcp.py\n\n"
                    "## Failed Approaches (DO NOT RETRY)\n- Do not run uvx inside bwrap --unshare-net\n\n"
                    "## Files Modified / Inspected\n- chat_mcp.py\n\n"
                    "## Open Next Steps\n- Add proxy"
                )
            else:
                # Simulate upstream omitting Failed Approaches on second compaction
                content = "## Active Goal\nVerify proxy\n\n## Open Next Steps\n- Run pytest"
            self.wfile.write(
                json.dumps({"choices": [{"message": {"content": content}}]}).encode("utf-8")
            )

        def log_message(self, format: str, *args: object) -> None:
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _CompactHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        cluster = ClusterState(SplitchConfig())
        cluster._proxy_client = httpx.AsyncClient()
        cluster.nodes["pc"] = NodeStatus(
            node_id="pc",
            display_name="PC",
            role="gpu",
            agent_url="http://127.0.0.1:8090",
            engine_url=f"http://{srv.server_address[0]}:{srv.server_address[1]}",
            online=True,
            telemetry=NodeTelemetry(
                node_id="pc",
                role="gpu",
                platform="linux",
                timestamp=1.0,
                engine="llama-server",
                engine_healthy=True,
                models=[LoadedModel(id="qwen3.8", status="loaded")],
            ),
        )
        cluster.aliases["heavy"] = AliasConfig(
            alias="heavy", primary_node="pc", primary_model="qwen3.8"
        )
        store = ChatStore(tmp_path / "chats.db")
        conv = store.create_conversation(ConversationCreate(model="heavy"))
        for idx in range(10):
            store.add_message(
                ChatMessageRecord(
                    id=f"m{idx}",
                    conversation_id=conv.id,
                    role="user" if idx % 2 == 0 else "assistant",
                    content=f"Turn message {idx}",
                    created_at=float(idx + 1),
                )
            )
        r1 = asyncio.run(run_compaction(cluster, store, conv, keep_recent=4))
        assert r1.compacted is True
        assert "## Failed Approaches (DO NOT RETRY)" in r1.summary

        # Add more turns and compact again; prior Failed Approaches must be preserved
        conv2 = store.get_conversation(conv.id)
        assert conv2 is not None
        for idx in range(10, 18):
            store.add_message(
                ChatMessageRecord(
                    id=f"m{idx}",
                    conversation_id=conv.id,
                    role="user" if idx % 2 == 0 else "assistant",
                    content=f"Turn message {idx}",
                    created_at=float(idx + 1),
                )
            )
        r2 = asyncio.run(run_compaction(cluster, store, conv2, keep_recent=4))
        assert r2.compacted is True
        assert "Do not run uvx inside bwrap --unshare-net" in r2.summary
        asyncio.run(cluster.proxy_client.aclose())
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)


def test_memory_store_redacts_all_secret_kinds_rejects_empty_and_caps_budget(
    tmp_path: Path,
) -> None:
    db = tmp_path / "chats.db"
    ChatStore(db)
    ms = MemoryStore(db)

    pem_block = (
        "-----BEGIN RSA PRIVATE KEY-----\n"
        "MIIEowIBAAKCAQEAtestkeymaterial1234567890\n"
        "-----END RSA PRIVATE KEY-----"
    )
    rec = ms.add_memory(
        MemoryCreateRequest(
            scope="global",
            kind="fact",
            content=(
                "Tokens: hf_abcdefghijklmnop1234, ed25519:ABCDEFGHIJKLMNOPQRSTUVWX1234, "
                "Bearer tok_1234567890abcdef1234\n" + pem_block
            ),
        )
    )
    for leaked in (
        "hf_abcdefghijklmnop1234",
        "ed25519:ABCDEFGHIJKLMNOPQRSTUVWX1234",
        "tok_1234567890abcdef1234",
        "MIIEowIBAAKCAQEAtestkeymaterial1234567890",
    ):
        assert leaked not in rec.content
    assert rec.content.count("[REDACTED_SECRET]") >= 4

    # Empty / whitespace-only content must raise ValueError on add and update
    with pytest.raises(ValueError):
        ms.add_memory(MemoryCreateRequest(content="   \n\t  "))
    with pytest.raises(ValueError):
        ms.update_memory(rec.id, MemoryUpdateRequest(content="   "))

    # FTS5 operator/punctuation stress query never fails and handles non-matching tokens safely
    assert ms.search_fts('AND OR NOT "foo"* : / () ^') == []
    assert sanitize_fts_query("*** ::: ///") == ""

    # list_core_memories enforces char_budget across records
    for idx in range(3):
        ms.add_memory(
            MemoryCreateRequest(
                scope="project:budget",
                kind="core",
                content=f"core-{idx}-" + ("x" * 70),
                importance=0.9 - (idx * 0.1),
            )
        )
    capped = ms.list_core_memories(["project:budget"], char_budget=150)
    assert len(capped) == 1
    assert capped[0].content.startswith("core-0-")


def test_memory_api_validation_and_not_found_edges(tmp_path: Path) -> None:
    ChatStore(tmp_path / "chats.db")
    ms = MemoryStore(tmp_path / "chats.db")
    app = FastAPI()
    app.include_router(build_memory_router(tmp_path, store=ms))

    with TestClient(app) as tc:
        empty_export = tc.get("/api/memories/export")
        assert empty_export.status_code == 200
        assert "No memories recorded" in empty_export.text

        bad_post = tc.post("/api/memories", json={"content": "   \t  "})
        assert bad_post.status_code == 400

        missing_patch = tc.patch("/api/memories/nonexistent123", json={"content": "valid"})
        assert missing_patch.status_code == 404

        missing_del = tc.delete("/api/memories/nonexistent123")
        assert missing_del.status_code == 404

        ok_post = tc.post(
            "/api/memories",
            json={"scope": "global", "kind": "fact", "content": "Initial durable fact."},
        )
        assert ok_post.status_code == 200
        mem_id = ok_post.json()["id"]

        bad_patch = tc.patch(f"/api/memories/{mem_id}", json={"content": "   "})
        assert bad_patch.status_code == 400
        persisted = ms.get_memory(mem_id)
        assert persisted is not None
        assert persisted.content == "Initial durable fact."

        # Operator-laden query string should never 500
        op_search = tc.get("/api/memories", params={"q": 'AND OR "Initial"* :/'})
        assert op_search.status_code == 200
        assert len(op_search.json()["items"]) == 1


def test_remember_global_and_readonly_or_off_memory_guards(tmp_path: Path) -> None:
    cluster = ClusterState(SplitchConfig())
    db = tmp_path / "chats.db"
    store = ChatStore(db)
    ms = MemoryStore(db)
    app = FastAPI()
    app.include_router(build_chat_router(cluster, tmp_path, tmp_path / "skills", memory_store=ms))

    with TestClient(app) as tc:
        conv_rw = tc.post(
            "/api/chat/conversations",
            json={"model": "auto", "workspace_subpath": "ai_orchestrator", "memory_mode": "read_write"},
        ).json()
        res_global = tc.post(
            f"/api/chat/conversations/{conv_rw['id']}/send",
            json={"content": "/remember global Always run preflight before merging"},
        )
        assert res_global.status_code == 200
        assert "Remembered in `global`" in res_global.text
        global_core = ms.list_core_memories(["global"])
        assert len(global_core) == 1
        assert global_core[0].content == "Always run preflight before merging"
        target_id = global_core[0].id

        res_empty = tc.post(
            f"/api/chat/conversations/{conv_rw['id']}/send",
            json={"content": "/remember   "},
        )
        assert res_empty.status_code == 200
        assert "Usage:" in res_empty.text

        # read_only conversation blocks /remember without persisting
        conv_ro = tc.post(
            "/api/chat/conversations",
            json={"model": "auto", "workspace_subpath": "ai_orchestrator", "memory_mode": "read_only"},
        ).json()
        res_ro = tc.post(
            f"/api/chat/conversations/{conv_ro['id']}/send",
            json={"content": "/remember Should not persist in read_only"},
        )
        assert res_ro.status_code == 200
        assert "read_only" in res_ro.text
        assert ms.list_core_memories(["project:ai_orchestrator"]) == []

    # Direct execute_memory_tool checks for read_only & off
    ro_summary = store.get_conversation(conv_ro["id"])
    assert ro_summary is not None
    ok_search, msg_search = asyncio.run(
        execute_memory_tool(
            "memory_search",
            {"query": "preflight", "scope": "global"},
            memory_store=ms,
            conv=ro_summary,
            ws_key="ai_orchestrator",
        )
    )
    assert ok_search is True
    assert target_id in msg_search
    refreshed = ms.get_memory(target_id)
    assert refreshed is not None and refreshed.hit_count == 1

    ok_forget_ro, msg_forget_ro = asyncio.run(
        execute_memory_tool(
            "memory_forget",
            {"memory_id": target_id},
            memory_store=ms,
            conv=ro_summary,
            ws_key="ai_orchestrator",
        )
    )
    assert ok_forget_ro is False
    assert "read_only" in msg_forget_ro
    assert ms.get_memory(target_id) is not None

    conv_off = store.create_conversation(
        ConversationCreate(model="auto", workspace_subpath="ai_orchestrator", memory_mode="off")
    )
    for tool_name, args in (
        ("memory_search", {"query": "preflight"}),
        ("memory_save", {"content": "blocked"}),
        ("memory_forget", {"memory_id": target_id}),
    ):
        ok_off, msg_off = asyncio.run(
            execute_memory_tool(
                tool_name,
                args,
                memory_store=ms,
                conv=conv_off,
                ws_key="ai_orchestrator",
            )
        )
        assert ok_off is False
        assert "disabled" in msg_off
    assert ms.get_memory(target_id) is not None

