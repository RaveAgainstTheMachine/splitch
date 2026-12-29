"""Tests for Splitch Phase 1 Long-Term Memory (SQLite FTS5, core memory, /remember, compaction)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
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
from backend.router.memory_distiller import (
    MemoryDistillScheduler,
    distill_conversation,
    parse_distill_payload,
)
from backend.router.memory_store import (
    MemoryStore,
    cosine_similarity,
    pack_vector,
    redact_secrets,
    sanitize_fts_query,
    unpack_vector,
)
from backend.router.settings_api import build_settings_router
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
            agent_url="",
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


def test_hybrid_vector_recall_and_dedupe_via_loopback_embed(tmp_path: Path) -> None:
    def _vec_for(text: str) -> list[float]:
        lo = text.lower()
        if "gpu" in lo or "vram" in lo or "4090" in lo or "graphics" in lo:
            return [0.98, 0.14, 0.0]
        if "sqlite" in lo or "database" in lo:
            return [0.0, 0.98, 0.14]
        return [0.0, 0.0, 1.0]

    class _EmbedHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            vec = _vec_for(str(body.get("input") or ""))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(
                json.dumps({"data": [{"embedding": vec, "index": 0}]}).encode("utf-8")
            )

        def log_message(self, format: str, *args: object) -> None:
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _EmbedHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        cluster = ClusterState(SplitchConfig())
        cluster._proxy_client = httpx.AsyncClient()
        cluster.nodes["mac"] = NodeStatus(
            node_id="mac",
            display_name="Mac",
            role="unified",
            agent_url="",
            engine_url=f"http://{srv.server_address[0]}:{srv.server_address[1]}",
            online=True,
            telemetry=NodeTelemetry(
                node_id="mac",
                role="unified",
                platform="darwin",
                timestamp=1.0,
                engine="mlx-lm",
                engine_healthy=True,
                models=[LoadedModel(id="embed-bge", status="loaded")],
            ),
        )
        cluster.aliases["embed"] = AliasConfig(
            alias="embed", task_kind="embed", primary_node="mac", primary_model="embed-bge"
        )

        db = tmp_path / "chats.db"
        store = ChatStore(db)
        ms = MemoryStore(db)
        app = FastAPI()
        app.include_router(build_memory_router(tmp_path, store=ms, cluster=cluster))

        with TestClient(app) as tc:
            r1 = tc.post(
                "/api/memories",
                json={
                    "scope": "project:ai_orchestrator",
                    "kind": "fact",
                    "content": "RTX 4090 has 24 GB VRAM.",
                    "importance": 0.8,
                },
            )
            assert r1.status_code == 200
            id1 = r1.json()["id"]

            # Near-duplicate (cosine >= 0.88) in same scope/kind must merge in place
            r_dup = tc.post(
                "/api/memories",
                json={
                    "scope": "project:ai_orchestrator",
                    "kind": "fact",
                    "content": "RTX 4090 GPU provides 24 GB VRAM.",
                    "tags": ["hardware"],
                    "importance": 0.9,
                },
            )
            assert r_dup.status_code == 200
            assert r_dup.json()["id"] == id1
            assert len(ms.list_memories(scope="project:ai_orchestrator")) == 1

            # Zero lexical overlap ("graphics card memory"), only vector similarity matches!
            sem = tc.get("/api/memories", params={"q": "graphics card memory"})
            assert sem.status_code == 200
            assert len(sem.json()["items"]) == 1
            assert sem.json()["items"][0]["id"] == id1

        # Pre-turn auto-recall injects <recalled_memory> and emits memory_recalled SSE
        conv = store.create_conversation(
            ConversationCreate(model="auto", workspace_subpath="ai_orchestrator")
        )
        events, turn = asyncio.run(
            prepare_chat_turn(
                conv=conv,
                cluster=cluster,
                store=store,
                data_dir=tmp_path,
                skills_dir=tmp_path / "skills",
                scopes_file=tmp_path / "scopes.json",
                media_service=None,
                memory_store=ms,
                user_prompt="graphics card limits",
            )
        )
        sys_msg = turn.openai_msgs[0]["content"]
        assert "<recalled_memory>" in sys_msg
        assert "RTX 4090 GPU provides 24 GB VRAM." in sys_msg
        assert any(b"event: memory_recalled" in pkt for pkt in events)
        assert ms.get_memory(id1).hit_count >= 1  # type: ignore[union-attr]

        # Graceful FTS5 fallback when embed node goes offline
        cluster.nodes["mac"].online = False
        fts_only = ms.hybrid_search("24 GB VRAM", query_vec=None, scopes=["project:ai_orchestrator"])
        assert len(fts_only) == 1 and fts_only[0][0].id == id1
        asyncio.run(cluster.proxy_client.aclose())
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)


def test_vector_helpers_cascade_and_merge_scope_kind_isolation(tmp_path: Path) -> None:
    # pack_vector / unpack_vector / cosine_similarity edge cases
    assert unpack_vector(b"") == []
    assert pack_vector([]) == b""
    sample = [0.25, -0.5, 0.75]
    unpacked = unpack_vector(pack_vector(sample))
    assert len(unpacked) == 3
    assert unpacked == pytest.approx(sample, rel=1e-6)

    assert cosine_similarity([], []) == 0.0
    assert cosine_similarity([], [1.0, 0.0]) == 0.0
    assert cosine_similarity([1.0, 0.0], [1.0, 0.0, 0.0]) == 0.0
    assert cosine_similarity([0.0, 0.0, 0.0], [1.0, 0.0, 0.0]) == 0.0
    assert cosine_similarity([1.0, 0.0, 0.0], [0.0, 0.0, 0.0]) == 0.0
    assert cosine_similarity([1.0, 0.0], [1.0, 0.0]) == pytest.approx(1.0, rel=1e-6)

    db = tmp_path / "chats.db"
    ChatStore(db)
    ms = MemoryStore(db)
    shared_vec = [0.95, 0.31, 0.0]

    base, merged_base = ms.add_or_merge_memory(
        MemoryCreateRequest(
            scope="project:alpha",
            kind="fact",
            content="Base alpha fact.",
            tags=["t1"],
            file_refs=["a.py"],
            importance=0.5,
        ),
        embedding=("embed-bge", shared_vec),
    )
    assert merged_base is False

    # Same scope + same kind + cosine >= 0.88 -> merges
    merged_rec, did_merge = ms.add_or_merge_memory(
        MemoryCreateRequest(
            scope="project:alpha",
            kind="fact",
            content="Updated alpha fact.",
            tags=["t2"],
            file_refs=["b.py"],
            importance=0.85,
        ),
        embedding=("embed-bge", shared_vec),
    )
    assert did_merge is True
    assert merged_rec.id == base.id
    assert merged_rec.tags == ["t1", "t2"]
    assert merged_rec.file_refs == ["a.py", "b.py"]
    assert merged_rec.importance == pytest.approx(0.85)

    # Different scope with identical embedding -> MUST NOT merge
    diff_scope, merged_scope = ms.add_or_merge_memory(
        MemoryCreateRequest(
            scope="project:beta",
            kind="fact",
            content="Beta scope fact.",
        ),
        embedding=("embed-bge", shared_vec),
    )
    assert merged_scope is False
    assert diff_scope.id != base.id

    # Different kind in same scope with identical embedding -> MUST NOT merge
    diff_kind, merged_kind = ms.add_or_merge_memory(
        MemoryCreateRequest(
            scope="project:alpha",
            kind="gotcha",
            content="Alpha gotcha with same embedding.",
        ),
        embedding=("embed-bge", shared_vec),
    )
    assert merged_kind is False
    assert diff_kind.id != base.id

    # ON DELETE CASCADE removes memory_embeddings rows when parent memory is deleted
    with sqlite3.connect(str(db)) as conn:
        count_before = conn.execute(
            "SELECT COUNT(*) FROM memory_embeddings WHERE memory_id = ?", (base.id,)
        ).fetchone()[0]
    assert count_before == 1

    assert ms.delete_memory(base.id) is True
    with sqlite3.connect(str(db)) as conn:
        count_after = conn.execute(
            "SELECT COUNT(*) FROM memory_embeddings WHERE memory_id = ?", (base.id,)
        ).fetchone()[0]
    assert count_after == 0


def test_prepare_chat_turn_recall_budget_exclude_core_and_mode_off(tmp_path: Path) -> None:
    db = tmp_path / "chats.db"
    store = ChatStore(db)
    ms = MemoryStore(db)

    core_rec = ms.add_memory(
        MemoryCreateRequest(
            scope="project:ai_orchestrator",
            kind="core",
            content="recallbudget core invariant must stay out of recalled_memory.",
            importance=0.99,
        )
    )
    fact_ids: list[str] = []
    for idx in range(4):
        rec = ms.add_memory(
            MemoryCreateRequest(
                scope="project:ai_orchestrator",
                kind="fact",
                content=f"recallbudget fact-{idx} " + ("x" * 1030),
                importance=0.9 - (idx * 0.05),
            )
        )
        fact_ids.append(rec.id)

    cluster = ClusterState(SplitchConfig())
    conv_rw = store.create_conversation(
        ConversationCreate(model="auto", workspace_subpath="ai_orchestrator", memory_mode="read_write")
    )
    events_rw, turn_rw = asyncio.run(
        prepare_chat_turn(
            conv=conv_rw,
            cluster=cluster,
            store=store,
            data_dir=tmp_path,
            skills_dir=tmp_path / "skills",
            scopes_file=tmp_path / "scopes.json",
            media_service=None,
            memory_store=ms,
            user_prompt="recallbudget",
        )
    )

    sys_msg = turn_rw.openai_msgs[0]["content"]
    assert "<core_memory>" in sys_msg
    assert "<recalled_memory>" in sys_msg

    core_block = sys_msg.split("<core_memory>", 1)[1].split("</core_memory>", 1)[0]
    recalled_block = sys_msg.split("<recalled_memory>", 1)[1].split("</recalled_memory>", 1)[0]

    # Core memory appears in <core_memory> and is excluded from <recalled_memory>
    assert core_rec.id in core_block
    assert core_rec.id not in recalled_block

    # 3200-char recall budget cap: each item costs ~1098 chars, so at most 2 fit (2196 <= 3200 < 3294)
    recalled_lines = [ln for ln in recalled_block.strip().splitlines() if ln.strip()]
    assert 1 <= len(recalled_lines) <= 2
    assert len(recalled_block) <= 3200

    recalled_pkts = [pkt for pkt in events_rw if b"event: memory_recalled" in pkt]
    assert len(recalled_pkts) == 1
    payload = json.loads(recalled_pkts[0].decode("utf-8").split("data: ", 1)[1])
    assert payload["count"] == len(recalled_lines)
    assert all(item["kind"] != "core" for item in payload["items"])

    # memory_mode="off" must inject neither <core_memory> nor <recalled_memory> and emit zero events
    conv_off = store.create_conversation(
        ConversationCreate(model="auto", workspace_subpath="ai_orchestrator", memory_mode="off")
    )
    events_off, turn_off = asyncio.run(
        prepare_chat_turn(
            conv=conv_off,
            cluster=cluster,
            store=store,
            data_dir=tmp_path,
            skills_dir=tmp_path / "skills",
            scopes_file=tmp_path / "scopes.json",
            media_service=None,
            memory_store=ms,
            user_prompt="recallbudget",
        )
    )
    sys_off = turn_off.openai_msgs[0]["content"]
    assert "<core_memory>" not in sys_off
    assert "<recalled_memory>" not in sys_off
    assert not any(b"event: memory_recalled" in pkt for pkt in events_off)


def test_patch_memory_refreshes_embedding_via_loopback_embed(tmp_path: Path) -> None:
    def _vec_for(text: str) -> list[float]:
        lo = text.lower()
        if "alpha" in lo:
            return [0.98, 0.14, 0.0]
        if "beta" in lo or "zeta" in lo:
            return [0.0, 0.14, 0.98]
        return [0.0, 1.0, 0.0]

    class _EmbedHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            vec = _vec_for(str(body.get("input") or ""))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(
                json.dumps({"data": [{"embedding": vec, "index": 0}]}).encode("utf-8")
            )

        def log_message(self, format: str, *args: object) -> None:
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _EmbedHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        cluster = ClusterState(SplitchConfig())
        cluster._proxy_client = httpx.AsyncClient()
        cluster.nodes["mac"] = NodeStatus(
            node_id="mac",
            display_name="Mac",
            role="unified",
            agent_url="",
            engine_url=f"http://{srv.server_address[0]}:{srv.server_address[1]}",
            online=True,
            telemetry=NodeTelemetry(
                node_id="mac",
                role="unified",
                platform="darwin",
                timestamp=1.0,
                engine="mlx-lm",
                engine_healthy=True,
                models=[LoadedModel(id="embed-bge", status="loaded")],
            ),
        )
        cluster.aliases["embed"] = AliasConfig(
            alias="embed", task_kind="embed", primary_node="mac", primary_model="embed-bge"
        )

        db = tmp_path / "chats.db"
        ChatStore(db)
        ms = MemoryStore(db)
        app = FastAPI()
        app.include_router(build_memory_router(tmp_path, store=ms, cluster=cluster))

        with TestClient(app) as tc:
            created = tc.post(
                "/api/memories",
                json={"scope": "global", "kind": "fact", "content": "alpha topic config"},
            )
            assert created.status_code == 200
            mem_id = created.json()["id"]

            # Before PATCH: "zeta" vector ([0, 0.14, 0.98]) has ~0.02 cosine with "alpha" ([0.98, 0.14, 0])
            before = tc.get("/api/memories", params={"q": "zeta"})
            assert before.status_code == 200
            assert before.json()["items"] == []

            # PATCH content -> "beta topic config" (refreshes embedding to [0, 0.14, 0.98])
            patched = tc.patch(
                f"/api/memories/{mem_id}",
                json={"content": "beta topic config"},
            )
            assert patched.status_code == 200

            # Now "zeta" matches via refreshed vector despite zero lexical overlap with "beta topic config"
            after = tc.get("/api/memories", params={"q": "zeta"})
            assert after.status_code == 200
            assert [item["id"] for item in after.json()["items"]] == [mem_id]

            # And old "alpha" query no longer matches
            stale = tc.get("/api/memories", params={"q": "alpha"})
            assert stale.status_code == 200
            assert stale.json()["items"] == []
        asyncio.run(cluster.proxy_client.aclose())
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)


def test_parse_distill_payload_edge_cases() -> None:
    assert parse_distill_payload("") == []
    assert parse_distill_payload("not json at all") == []
    assert parse_distill_payload('{"content": "not a list"}') == []

    # Extracts fenced JSON and caps at 3 dict items, skipping non-dict entries
    fenced = (
        "Here are the extracted memories:\n"
        "```json\n"
        "[\n"
        '  "invalid-string-entry",\n'
        '  {"content": "Fact one", "confidence": 0.9},\n'
        '  {"content": "Fact two", "confidence": 0.85},\n'
        '  {"content": "Fact three", "confidence": 0.8},\n'
        '  {"content": "Fact four should be capped", "confidence": 0.99}\n'
        "]\n"
        "```\n"
    )
    parsed = parse_distill_payload(fenced)
    assert len(parsed) == 3
    assert [p["content"] for p in parsed] == ["Fact one", "Fact two", "Fact three"]

    # Extracts bare JSON array surrounded by prose without fences
    prose = 'Summary:\n[{"content": "Prose array fact", "confidence": 0.8}]\nDone.'
    assert parse_distill_payload(prose) == [{"content": "Prose array fact", "confidence": 0.8}]


def test_distill_conversation_filters_redacts_and_supersedes_via_loopback(tmp_path: Path) -> None:
    db = tmp_path / "chats.db"
    store = ChatStore(db)
    ms = MemoryStore(db)

    old_active = ms.add_memory(
        MemoryCreateRequest(
            scope="project:ai_orchestrator",
            kind="decision",
            content="Use port 8000 for local router.",
            importance=0.8,
        )
    )
    unrelated_scope = ms.add_memory(
        MemoryCreateRequest(
            scope="project:other_repo",
            kind="decision",
            content="Other repo invariant must never be deleted by supersedes_id.",
            importance=0.9,
        )
    )

    conv = store.create_conversation(
        ConversationCreate(
            model="auto",
            workspace_subpath="ai_orchestrator",
            memory_mode="read_write",
        )
    )
    for idx in range(4):
        store.add_message(
            ChatMessageRecord(
                id=f"dmsg{idx}",
                conversation_id=conv.id,
                role="user" if idx % 2 == 0 else "assistant",
                content=f"Turn {idx}: router runs on 8080 and uses app.py",
                created_at=float(idx + 1),
            )
        )

    calls: list[dict] = []
    llm_items = [
        {
            "content": "Low confidence speculative note.",
            "kind": "fact",
            "scope": "project",
            "confidence": 0.69,
            "supersedes_id": old_active.id,
        },
        {
            "content": "Router listens on port 8080 with token sk-1234567890abcdef1234 and ghp_abcdef1234567890abcd and Bearer tok_1234567890abcdef1234",
            "kind": "decision",
            "scope": "project",
            "tags": ["router", "port"],
            "file_refs": ["backend/router/app.py"],
            "confidence": 0.92,
            "supersedes_id": old_active.id,
        },
        {
            "content": "Boundary confidence 0.70 must be kept.",
            "kind": "gotcha",
            "scope": "global",
            "confidence": 0.70,
            "supersedes_id": unrelated_scope.id,
        },
    ]

    class _DistillHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            calls.append(body)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            reply = "```json\n" + json.dumps(llm_items) + "\n```"
            self.wfile.write(
                json.dumps({"choices": [{"message": {"content": reply}}]}).encode("utf-8")
            )

        def log_message(self, format: str, *args: object) -> None:
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _DistillHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        cluster = ClusterState(SplitchConfig())
        cluster._proxy_client = httpx.AsyncClient()
        cluster.nodes["mac"] = NodeStatus(
            node_id="mac",
            display_name="Mac",
            role="unified",
            agent_url="",
            engine_url=f"http://{srv.server_address[0]}:{srv.server_address[1]}",
            online=True,
            telemetry=NodeTelemetry(
                node_id="mac",
                role="unified",
                platform="darwin",
                timestamp=1.0,
                engine="mlx-lm",
                engine_healthy=True,
                models=[LoadedModel(id="fast-qwen", status="loaded")],
            ),
        )
        cluster.aliases["fast"] = AliasConfig(
            alias="fast", task_kind="chat", primary_node="mac", primary_model="fast-qwen"
        )

        saved = asyncio.run(
            distill_conversation(cluster, store, ms, conv, reason="idle")
        )
        assert len(calls) == 1
        assert calls[0]["model"] == "fast-qwen"
        assert len(saved) == 2

        # Confidence < 0.70 dropped; 0.70 and 0.92 kept; source is auto_distill
        contents = [r.content for r in saved]
        assert not any("speculative" in c for c in contents)
        assert any("Boundary confidence 0.70" in c for c in contents)
        port_rec = next(r for r in saved if "port 8080" in r.content)
        assert port_rec.source == "auto_distill"
        assert port_rec.kind == "decision"
        assert port_rec.scope == "project:ai_orchestrator"
        assert port_rec.file_refs == ["backend/router/app.py"]

        # Secrets stripped before persistence
        for secret in (
            "sk-1234567890abcdef1234",
            "ghp_abcdef1234567890abcd",
            "tok_1234567890abcdef1234",
        ):
            assert secret not in port_rec.content
        assert port_rec.content.count("[REDACTED_SECRET]") == 3

        # supersedes_id deleted contradicted memory in active scope, NOT unrelated scope
        assert ms.get_memory(old_active.id) is None
        assert ms.get_memory(unrelated_scope.id) is not None

        # Guards: memory_auto_extract=False and read_only/off make zero HTTP calls
        calls_before = len(calls)
        cluster.config.router.memory_auto_extract = False
        assert asyncio.run(distill_conversation(cluster, store, ms, conv)) == []
        cluster.config.router.memory_auto_extract = True

        conv_ro = store.create_conversation(
            ConversationCreate(model="auto", workspace_subpath="ai_orchestrator", memory_mode="read_only")
        )
        store.add_message(
            ChatMessageRecord(
                id="ro1",
                conversation_id=conv_ro.id,
                role="user",
                content="Should not distill",
                created_at=1.0,
            )
        )
        assert asyncio.run(distill_conversation(cluster, store, ms, conv_ro)) == []
        assert len(calls) == calls_before
        asyncio.run(cluster.proxy_client.aclose())
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)


def test_memory_distill_scheduler_debounce_threshold_and_shutdown(tmp_path: Path) -> None:
    db = tmp_path / "chats.db"
    store = ChatStore(db)
    ms = MemoryStore(db)
    conv = store.create_conversation(
        ConversationCreate(model="auto", workspace_subpath="ai_orchestrator", memory_mode="read_write")
    )
    for idx in range(4):
        store.add_message(
            ChatMessageRecord(
                id=f"smsg{idx}",
                conversation_id=conv.id,
                role="user" if idx % 2 == 0 else "assistant",
                content=f"Scheduler message {idx}",
                created_at=float(idx + 1),
            )
        )

    distill_calls = 0

    class _SchedHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            nonlocal distill_calls
            distill_calls += 1
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            payload = [
                {
                    "content": "Debounced idle distillation succeeded cleanly.",
                    "kind": "fact",
                    "scope": "project",
                    "confidence": 0.9,
                }
            ]
            self.wfile.write(
                json.dumps({"choices": [{"message": {"content": json.dumps(payload)}}]}).encode(
                    "utf-8"
                )
            )

        def log_message(self, format: str, *args: object) -> None:
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _SchedHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        cluster = ClusterState(SplitchConfig())
        cluster._proxy_client = httpx.AsyncClient()
        cluster.nodes["mac"] = NodeStatus(
            node_id="mac",
            display_name="Mac",
            role="unified",
            agent_url="",
            engine_url=f"http://{srv.server_address[0]}:{srv.server_address[1]}",
            online=True,
            telemetry=NodeTelemetry(
                node_id="mac",
                role="unified",
                platform="darwin",
                timestamp=1.0,
                engine="mlx-lm",
                engine_healthy=True,
                models=[LoadedModel(id="fast-qwen", status="loaded")],
            ),
        )
        cluster.aliases["fast"] = AliasConfig(
            alias="fast", task_kind="chat", primary_node="mac", primary_model="fast-qwen"
        )

        async def _exercise() -> None:
            sched = MemoryDistillScheduler()
            # Fewer than 4 new messages -> must not schedule
            assert (
                sched.schedule_idle(
                    cluster=cluster,
                    chat_store=store,
                    memory_store=ms,
                    conv_id=conv.id,
                    current_msg_count=3,
                    delay_s=0.05,
                )
                is False
            )
            assert sched._tasks == {}

            # Rapid consecutive calls -> debounced so only ONE distillation executes
            assert (
                sched.schedule_idle(
                    cluster=cluster,
                    chat_store=store,
                    memory_store=ms,
                    conv_id=conv.id,
                    current_msg_count=4,
                    delay_s=0.12,
                )
                is True
            )
            assert (
                sched.schedule_idle(
                    cluster=cluster,
                    chat_store=store,
                    memory_store=ms,
                    conv_id=conv.id,
                    current_msg_count=4,
                    delay_s=0.06,
                )
                is True
            )
            pending = list(sched._tasks.values())
            assert len(pending) == 1
            await asyncio.wait_for(asyncio.gather(*pending), timeout=5.0)
            assert distill_calls == 1
            assert sched._last_count[conv.id] == 4
            assert len(ms.list_memories(scope="project:ai_orchestrator")) == 1

            # Subsequent call with same msg_count (< 4 delta) returns False
            assert (
                sched.schedule_idle(
                    cluster=cluster,
                    chat_store=store,
                    memory_store=ms,
                    conv_id=conv.id,
                    current_msg_count=7,
                    delay_s=0.05,
                )
                is False
            )

            # Long-delayed scheduled task cancels cleanly on shutdown()
            assert (
                sched.schedule_idle(
                    cluster=cluster,
                    chat_store=store,
                    memory_store=ms,
                    conv_id=conv.id,
                    current_msg_count=8,
                    delay_s=60.0,
                )
                is True
            )
            assert conv.id in sched._tasks
            await sched.shutdown()
            assert sched._tasks == {}
            assert distill_calls == 1
            await cluster.proxy_client.aclose()

        asyncio.run(_exercise())
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)


def test_run_compaction_triggers_pre_compact_distillation(tmp_path: Path) -> None:
    seen_prompts: list[str] = []

    class _CompactDistillHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            sys_prompt = str((body.get("messages") or [{}])[0].get("content") or "")
            user_prompt = str((body.get("messages") or [{}, {}])[1].get("content") or "")
            seen_prompts.append(user_prompt)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            if "JSON array" in sys_prompt:
                content = json.dumps(
                    [
                        {
                            "content": "Pre-compaction hook preserved SQLite WAL rule.",
                            "kind": "gotcha",
                            "scope": "project",
                            "confidence": 0.91,
                        }
                    ]
                )
            else:
                content = (
                    "## Active Goal\nVerify pre-compact\n\n"
                    "## Confirmed Facts & Paths\n- backend/router/chat_context.py\n\n"
                    "## Failed Approaches (DO NOT RETRY)\n- None\n\n"
                    "## Files Modified / Inspected\n- chat_context.py\n\n"
                    "## Open Next Steps\n- Done"
                )
            self.wfile.write(
                json.dumps({"choices": [{"message": {"content": content}}]}).encode("utf-8")
            )

        def log_message(self, format: str, *args: object) -> None:
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _CompactDistillHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        cluster = ClusterState(SplitchConfig())
        cluster._proxy_client = httpx.AsyncClient()
        cluster.nodes["pc"] = NodeStatus(
            node_id="pc",
            display_name="PC",
            role="gpu",
            agent_url="",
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
        cluster.aliases["fast"] = AliasConfig(
            alias="fast", task_kind="chat", primary_node="pc", primary_model="qwen3.8"
        )
        cluster.aliases["heavy"] = AliasConfig(
            alias="heavy", task_kind="chat", primary_node="pc", primary_model="qwen3.8"
        )

        db = tmp_path / "chats.db"
        store = ChatStore(db)
        ms = MemoryStore(db)
        conv = store.create_conversation(
            ConversationCreate(
                model="heavy",
                workspace_subpath="ai_orchestrator",
                memory_mode="read_write",
            )
        )
        for idx in range(10):
            store.add_message(
                ChatMessageRecord(
                    id=f"cmsg{idx}",
                    conversation_id=conv.id,
                    role="user" if idx % 2 == 0 else "assistant",
                    content=f"Older or newer turn {idx}: SQLite WAL rule.",
                    created_at=float(idx + 1),
                )
            )

        res = asyncio.run(
            run_compaction(cluster, store, conv, keep_recent=4, memory_store=ms)
        )
        assert res.compacted is True
        assert any("(pre_compact)" in p for p in seen_prompts)
        distilled = ms.list_memories(scope="project:ai_orchestrator")
        assert len(distilled) == 1
        assert distilled[0].source == "auto_distill"
        assert "Pre-compaction hook preserved SQLite WAL rule." in distilled[0].content
        asyncio.run(cluster.proxy_client.aclose())
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)


def test_search_by_file_ref_and_e2e_read_file_dedupe_via_loopback(tmp_path: Path) -> None:
    db = tmp_path / "chats.db"
    ChatStore(db)
    ms = MemoryStore(db)

    m_exact = ms.add_memory(
        MemoryCreateRequest(
            scope="project:ai_orchestrator",
            kind="gotcha",
            content="Exact path gotcha: mount memory router before SPA catchall.",
            file_refs=["backend/router/app.py"],
            importance=0.95,
        )
    )
    m_suffix = ms.add_memory(
        MemoryCreateRequest(
            scope="global",
            kind="decision",
            content="Suffix decision: keep CSP headers strict in app.py.",
            file_refs=["router/app.py"],
            importance=0.85,
        )
    )
    m_basename = ms.add_memory(
        MemoryCreateRequest(
            scope="project:ai_orchestrator",
            kind="gotcha",
            content="Basename gotcha: app.py lifespan initializes proxy_client.",
            file_refs=["app.py"],
            importance=0.75,
        )
    )
    # fact and core must be ignored by search_by_file_ref
    m_ignored_fact = ms.add_memory(
        MemoryCreateRequest(
            scope="project:ai_orchestrator",
            kind="fact",
            content="Fact about app.py must not match file_ref.",
            file_refs=["backend/router/app.py"],
            importance=0.99,
        )
    )
    m_ignored_core = ms.add_memory(
        MemoryCreateRequest(
            scope="project:ai_orchestrator",
            kind="core",
            content="Core about app.py must not match file_ref.",
            file_refs=["backend/router/app.py"],
            importance=0.99,
        )
    )
    m_other_scope = ms.add_memory(
        MemoryCreateRequest(
            scope="project:unrelated",
            kind="gotcha",
            content="Unrelated repo app.py gotcha.",
            file_refs=["backend/router/app.py"],
            importance=0.99,
        )
    )

    matches = ms.search_by_file_ref(
        ["global", "project:ai_orchestrator"], "backend/router/app.py", limit=3
    )
    assert [m.id for m in matches] == [m_exact.id, m_suffix.id, m_basename.id]
    assert m_ignored_fact.id not in [m.id for m in matches]
    assert m_ignored_core.id not in [m.id for m in matches]
    assert m_other_scope.id not in [m.id for m in matches]

    # End-to-end send_chat SSE turn executing read_file twice on backend/router/app.py
    llm_round = 0
    agent_calls: list[dict] = []

    class _LlmStreamHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            nonlocal llm_round
            llm_round += 1
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            if llm_round == 1:
                delta = {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_r1",
                            "type": "function",
                            "function": {
                                "name": "read_file",
                                "arguments": json.dumps(
                                    {"path": "backend/router/app.py", "start_line": 1, "end_line": 20}
                                ),
                            },
                        }
                    ]
                }
            elif llm_round == 2:
                delta = {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_r2",
                            "type": "function",
                            "function": {
                                "name": "read_file",
                                "arguments": json.dumps(
                                    {"path": "backend/router/app.py", "start_line": 21, "end_line": 40}
                                ),
                            },
                        }
                    ]
                }
            else:
                delta = {"content": "Checked backend/router/app.py twice."}
            chunk = {"choices": [{"delta": delta}]}
            self.wfile.write(f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode())

        def log_message(self, format: str, *args: object) -> None:
            return

    class _AgentToolHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length)
            if self.path.startswith("/engine/proxy/"):
                llm_path = self.path.removeprefix("/engine/proxy")
                fwd = httpx.post(
                    f"http://{llm_srv.server_address[0]}:{llm_srv.server_address[1]}{llm_path}",
                    content=raw,
                    headers={"Content-Type": self.headers.get("Content-Type", "application/json")},
                )
                self.send_response(fwd.status_code)
                self.send_header("Content-Type", fwd.headers.get("content-type", "text/event-stream"))
                self.end_headers()
                self.wfile.write(fwd.content)
                return
            body = json.loads(raw.decode("utf-8"))
            agent_calls.append(body)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            start_line = body.get("arguments", {}).get("start_line", 1)
            self.wfile.write(
                json.dumps({"ok": True, "output": f"{start_line}: app = FastAPI()"}).encode("utf-8")
            )

        def log_message(self, format: str, *args: object) -> None:
            return

    llm_srv = ThreadingHTTPServer(("127.0.0.1", 0), _LlmStreamHandler)
    agent_srv = ThreadingHTTPServer(("127.0.0.1", 0), _AgentToolHandler)
    th_llm = threading.Thread(target=llm_srv.serve_forever, daemon=True)
    th_agent = threading.Thread(target=agent_srv.serve_forever, daemon=True)
    th_llm.start()
    th_agent.start()
    try:
        cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
        cluster._proxy_client = httpx.AsyncClient()
        cluster.nodes["pc"] = NodeStatus(
            node_id="pc",
            display_name="PC",
            role="gpu",
            agent_url=f"http://{agent_srv.server_address[0]}:{agent_srv.server_address[1]}",
            engine_url=f"http://{llm_srv.server_address[0]}:{llm_srv.server_address[1]}",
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
        cluster.aliases["fast"] = AliasConfig(
            alias="fast", task_kind="chat", primary_node="pc", primary_model="qwen3.8"
        )
        cluster.aliases["heavy"] = AliasConfig(
            alias="heavy", task_kind="chat", primary_node="pc", primary_model="qwen3.8"
        )

        app = FastAPI()
        app.include_router(
            build_chat_router(cluster, tmp_path, tmp_path / "skills", memory_store=ms)
        )
        with TestClient(app) as tc:
            conv = tc.post(
                "/api/chat/conversations",
                json={
                    "model": "fast",
                    "workspace_subpath": "ai_orchestrator",
                    "tools_enabled": True,
                    "memory_mode": "read_write",
                },
            ).json()
            sse_resp = tc.post(
                f"/api/chat/conversations/{conv['id']}/send",
                json={"content": "Inspect the target module"},
            )
            assert sse_resp.status_code == 200
            assert len(agent_calls) == 2

            # Parse tool_result SSE events
            tool_outputs: list[str] = []
            for block in sse_resp.text.split("\n\n"):
                if "event: tool_result" in block:
                    for ln in block.splitlines():
                        if ln.startswith("data: "):
                            tool_outputs.append(json.loads(ln[6:])["output"])
            assert len(tool_outputs) == 2
            assert "[FILE MEMORY]" in tool_outputs[0]
            assert m_exact.id in tool_outputs[0]
            assert "[FILE MEMORY]" not in tool_outputs[1]

            # hit_count incremented ONCE for matched gotcha/decision, zero for ignored fact
            assert ms.get_memory(m_exact.id).hit_count == 1  # type: ignore[union-attr]
            assert ms.get_memory(m_suffix.id).hit_count == 1  # type: ignore[union-attr]
            assert ms.get_memory(m_basename.id).hit_count == 1  # type: ignore[union-attr]
            assert ms.get_memory(m_ignored_fact.id).hit_count == 0  # type: ignore[union-attr]
        asyncio.run(cluster.proxy_client.aclose())
    finally:
        llm_srv.shutdown()
        llm_srv.server_close()
        agent_srv.shutdown()
        agent_srv.server_close()
        th_llm.join(timeout=2.0)
        th_agent.join(timeout=2.0)


def test_stale_memory_decay_filter_purge_and_export_markdown(tmp_path: Path) -> None:
    db = tmp_path / "chats.db"
    ChatStore(db)
    ms = MemoryStore(db)

    stale_auto = ms.add_memory(
        MemoryCreateRequest(
            scope="project:hygiene",
            kind="fact",
            source="auto_distill",
            content="hygienetoken persistent cache layout rule",
            importance=0.8,
        )
    )
    fresh_auto = ms.add_memory(
        MemoryCreateRequest(
            scope="project:hygiene",
            kind="fact",
            source="auto_distill",
            content="hygienetoken persistent cache layout rule",
            importance=0.8,
        )
    )
    used_old_auto = ms.add_memory(
        MemoryCreateRequest(
            scope="project:hygiene",
            kind="fact",
            source="auto_distill",
            content="Used auto_distill older than 60d must NOT be stale",
            importance=0.7,
        )
    )
    old_user = ms.add_memory(
        MemoryCreateRequest(
            scope="project:hygiene",
            kind="fact",
            source="user",
            content="User memory older than 60d with 0 hits must NOT be stale",
            importance=0.7,
        )
    )

    old_ts = time.time() - (75.0 * 86400.0)
    with sqlite3.connect(str(db)) as conn:
        conn.execute(
            "UPDATE memories SET last_accessed_at = ? WHERE id IN (?, ?, ?)",
            (old_ts, stale_auto.id, used_old_auto.id, old_user.id),
        )
        conn.execute(
            "UPDATE memories SET hit_count = 1 WHERE id = ?",
            (used_old_auto.id,),
        )

    # Stale auto_distill (0 hits, >= 60d) decays strictly below fresh auto_distill
    scored = ms.hybrid_search("hygienetoken persistent cache", scopes=["project:hygiene"], limit=5)
    scores_by_id = {rec.id: sc for rec, sc in scored}
    assert scores_by_id[stale_auto.id] < scores_by_id[fresh_auto.id]

    app = FastAPI()
    app.include_router(build_memory_router(tmp_path, store=ms))
    with TestClient(app) as tc:
        stale_res = tc.get("/api/memories", params={"stale_only": "true"})
        assert stale_res.status_code == 200
        assert [item["id"] for item in stale_res.json()["items"]] == [stale_auto.id]

        exp_md = tc.post("/api/memories/export-markdown")
        assert exp_md.status_code == 200
        assert "text/markdown" in exp_md.headers["content-type"]
        assert "hygienetoken persistent cache layout rule" in exp_md.text
        assert "User memory older than 60d" in exp_md.text

        purged = tc.delete("/api/memories/stale")
        assert purged.status_code == 200
        assert purged.json()["deleted_count"] == 1

        after_stale = tc.get("/api/memories", params={"stale_only": "true"})
        assert after_stale.status_code == 200
        assert after_stale.json()["items"] == []

        assert ms.get_memory(stale_auto.id) is None
        assert ms.get_memory(fresh_auto.id) is not None
        assert ms.get_memory(used_old_auto.id) is not None
        assert ms.get_memory(old_user.id) is not None


def test_settings_memory_fields_persistence_and_recall_budget(tmp_path: Path) -> None:
    cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
    app = FastAPI()
    app.include_router(build_settings_router(cluster, tmp_path, api_key_getter=lambda: ""))

    with TestClient(app) as tc:
        initial = tc.get("/api/settings")
        assert initial.status_code == 200
        init_json = initial.json()
        assert init_json["memory_auto_extract"] is True
        assert init_json["memory_extract_model"] == "fast"
        assert init_json["memory_max_recall_tokens"] == 800

        bad_low = tc.patch("/api/settings", json={"memory_max_recall_tokens": 100})
        assert bad_low.status_code == 422
        bad_high = tc.patch("/api/settings", json={"memory_max_recall_tokens": 5000})
        assert bad_high.status_code == 422

        patched = tc.patch(
            "/api/settings",
            json={
                "memory_auto_extract": False,
                "memory_extract_model": "heavy",
                "memory_max_recall_tokens": 250,
            },
        )
        assert patched.status_code == 200
        p_json = patched.json()
        assert p_json["memory_auto_extract"] is False
        assert p_json["memory_extract_model"] == "heavy"
        assert p_json["memory_max_recall_tokens"] == 250

    # Reload into a brand new ClusterState + settings router to verify disk persistence
    cluster_reloaded = ClusterState(SplitchConfig(), data_dir=tmp_path)
    app2 = FastAPI()
    app2.include_router(build_settings_router(cluster_reloaded, tmp_path, api_key_getter=lambda: ""))
    with TestClient(app2) as tc2:
        reloaded = tc2.get("/api/settings").json()
        assert reloaded["memory_auto_extract"] is False
        assert reloaded["memory_extract_model"] == "heavy"
        assert reloaded["memory_max_recall_tokens"] == 250

    # Verify memory_max_recall_tokens governs recall_char_budget in prepare_chat_turn
    db = tmp_path / "chats.db"
    chat_store = ChatStore(db)
    ms = MemoryStore(db)
    for idx in range(3):
        ms.add_memory(
            MemoryCreateRequest(
                scope="project:budget_cfg",
                kind="fact",
                content=f"tokcap item-{idx} " + ("z" * 450),
                importance=0.9 - idx * 0.05,
            )
        )
    conv = chat_store.create_conversation(
        ConversationCreate(model="auto", workspace_subpath="budget_cfg")
    )
    # 250 tokens * 4 = 1000 chars budget (each item ~515 chars -> 1 fits, 2nd exceeds 1000)
    _, turn_small = asyncio.run(
        prepare_chat_turn(
            conv=conv,
            cluster=cluster_reloaded,
            store=chat_store,
            data_dir=tmp_path,
            skills_dir=tmp_path / "skills",
            scopes_file=tmp_path / "scopes.json",
            media_service=None,
            memory_store=ms,
            user_prompt="tokcap",
        )
    )
    recalled_small = (
        turn_small.openai_msgs[0]["content"]
        .split("<recalled_memory>", 1)[1]
        .split("</recalled_memory>", 1)[0]
        .strip()
        .splitlines()
    )
    assert len(recalled_small) == 1

    cluster_reloaded.config.router.memory_max_recall_tokens = 1200
    _, turn_large = asyncio.run(
        prepare_chat_turn(
            conv=conv,
            cluster=cluster_reloaded,
            store=chat_store,
            data_dir=tmp_path,
            skills_dir=tmp_path / "skills",
            scopes_file=tmp_path / "scopes.json",
            media_service=None,
            memory_store=ms,
            user_prompt="tokcap",
        )
    )
    recalled_large = (
        turn_large.openai_msgs[0]["content"]
        .split("<recalled_memory>", 1)[1]
        .split("</recalled_memory>", 1)[0]
        .strip()
        .splitlines()
    )
    assert len(recalled_large) == 3


