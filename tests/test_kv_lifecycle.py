"""Zero-mock tests for Splitch P4.1a — KV-Aware Routing, Shared Prefix Snapshots, KV Fork & KV Compaction."""

from __future__ import annotations

import contextlib
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from backend.agent import kv_routes
from backend.agent import main as agent_main
from backend.router.chat_api import build_chat_router
from backend.router.chat_context import (
    compute_static_prefix_hash,
    prepare_chat_turn,
    run_compaction,
    split_for_compaction_with_boundary,
)
from backend.router.chat_store import ChatStore
from backend.router.config import GuardConfig, SplitchConfig
from backend.router.kv_api import build_kv_router
from backend.router.policy import resolve_route
from backend.router.proxy import forward_inference
from backend.router.telemetry import ClusterState
from backend.shared.models import (
    AgentStepItem,
    AliasConfig,
    ChatMessageRecord,
    ControlState,
    ConversationCreate,
    LoadedModel,
    NodeStatus,
    NodeTelemetry,
)


def _make_node(
    node_id: str,
    *,
    models: list[LoadedModel],
    kv_cache_keys: list[str] | None = None,
    in_flight: int = 0,
    yield_on_gaming: bool = False,
    agent_url: str = "http://127.0.0.1:18090",
) -> NodeStatus:
    return NodeStatus(
        node_id=node_id,
        display_name=node_id.upper(),
        role="gpu",
        agent_url=agent_url,
        engine_url="http://127.0.0.1:18080",
        online=True,
        in_flight=in_flight,
        yield_on_gaming=yield_on_gaming,
        telemetry=NodeTelemetry(
            node_id=node_id,
            platform="linux",
            timestamp=time.time(),
            engine="llama-server",
            engine_healthy=True,
            storage_mounted=True,
            vram_total_mb=24576,
            vram_free_mb=20000,
            models=models,
            kv_cache_keys=kv_cache_keys or [],
        ),
    )


def _start_kv_agent_server(storage_dir: Path) -> tuple[str, ThreadingHTTPServer, list[dict[str, Any]]]:
    """Spin up a real loopback HTTP server implementing /kv/fork and /kv/save via kv_routes."""
    calls: list[dict[str, Any]] = []
    cache_dir = storage_dir / ".splitch_kv_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)

    class _DummyState:
        client = None
        kv_hits = 0
        kv_saves = 0
        kv_restores = 0
        kv_last_save_ms = None
        kv_last_restore_ms = None
        snapshot = NodeTelemetry(
            node_id="node-a",
            platform="linux",
            timestamp=time.time(),
            engine="llama-server",
            engine_healthy=True,
            storage_mounted=True,
        )

    class _DummyMain:
        NODE_ID = "node-a"
        STORAGE_PATH = str(storage_dir)
        ENGINE_URL = "http://127.0.0.1:1"
        state = _DummyState()

    dummy_m = _DummyMain()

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
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            calls.append({"path": self.path, "body": body})
            if self.path == "/kv/fork":
                import asyncio

                res = asyncio.run(
                    kv_routes.fork_slot_kv(
                        dummy_m,
                        source_key=body.get("source_key", ""),
                        target_key=body.get("target_key", ""),
                        model=body.get("model", ""),
                        kind=body.get("kind", "branch"),
                    )
                )
                self._send_json(200, res.model_dump())
                return
            self._send_json(404, {"detail": "not found"})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return f"http://127.0.0.1:{port}", srv, calls


# ── 1. Agent /kv/fork & Router /api/kv/nodes/{id}/fork ───────────────────────


def test_agent_kv_fork_hardlink_and_model_affinity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_main, "STORAGE_PATH", str(tmp_path))
    monkeypatch.delenv("SPLITCH_KV_CACHE_DIR", raising=False)
    monkeypatch.setenv("SPLITCH_KV_BUDGET_BYTES", str(128 * 1024 * 1024))

    cdir = tmp_path / ".splitch_kv_cache"
    cdir.mkdir(parents=True, exist_ok=True)
    (cdir / "conv_parent1.kv").write_bytes(b"KV-SNAPSHOT-PAYLOAD-" * 64)
    kv_routes._record_entry_sync(
        cdir,
        "conv_parent1",
        "Qwen3-8B",
        4096,
        128 * 1024 * 1024,
        kind="conv",
        prefix_hash="deadbeef12345678",
    )

    app = FastAPI()
    app.include_router(kv_routes.build_kv_agent_router(lambda: agent_main))
    client = TestClient(app)

    # Valid fork
    r = client.post(
        "/kv/fork",
        json={
            "source_key": "conv_parent1",
            "target_key": "conv_child1",
            "model": "Qwen3-8B",
            "kind": "branch",
        },
    )
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["action"] == "fork"
    assert body["key"] == "conv_child1"
    assert body["n_tokens"] == 4096
    assert (cdir / "conv_child1.kv").read_bytes() == (cdir / "conv_parent1.kv").read_bytes()

    # Status reports kind + prefix_hash
    st = client.get("/kv/status").json()
    entries = {e["key"]: e for e in st["entries"]}
    assert entries["conv_child1"]["kind"] == "branch"
    assert entries["conv_child1"]["prefix_hash"] == "deadbeef12345678"
    assert entries["conv_parent1"]["kind"] == "conv"

    # Model mismatch fails closed
    r_mm = client.post(
        "/kv/fork",
        json={
            "source_key": "conv_parent1",
            "target_key": "conv_badmodel",
            "model": "Llama-3-70B",
        },
    )
    assert r_mm.status_code == 200
    assert r_mm.json()["ok"] is False
    assert "Model mismatch" in r_mm.json()["detail"]
    assert not (cdir / "conv_badmodel.kv").exists()

    # Missing source returns ok=False
    r_miss = client.post(
        "/kv/fork",
        json={"source_key": "conv_missing", "target_key": "conv_child2"},
    )
    assert r_miss.status_code == 200
    assert r_miss.json()["ok"] is False

    # Path traversal rejected with 400
    r_bad = client.post(
        "/kv/fork",
        json={"source_key": "../etc/passwd", "target_key": "conv_x"},
    )
    assert r_bad.status_code == 400


def test_router_kv_fork_proxy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SPLITCH_KV_CACHE_DIR", raising=False)
    cdir = tmp_path / ".splitch_kv_cache"
    cdir.mkdir(parents=True, exist_ok=True)
    (cdir / "conv_src.kv").write_bytes(b"KVDATA" * 32)
    kv_routes._record_entry_sync(cdir, "conv_src", "Qwen3-8B", 2048, 128 * 1024 * 1024)

    agent_url, srv, calls = _start_kv_agent_server(tmp_path)
    try:
        cluster = ClusterState(SplitchConfig())
        cluster.nodes["node-a"] = _make_node(
            "node-a",
            models=[LoadedModel(id="Qwen3-8B", status="loaded")],
            kv_cache_keys=["conv_src"],
            agent_url=agent_url,
        )
        app = FastAPI()
        app.include_router(build_kv_router(cluster))
        client = TestClient(app)

        r = client.post(
            "/api/kv/nodes/node-a/fork",
            json={"source_key": "conv_src", "target_key": "conv_dst", "model": "Qwen3-8B"},
        )
        assert r.status_code == 200
        assert r.json()["ok"] is True
        assert (cdir / "conv_dst.kv").is_file()
        assert any(c["path"] == "/kv/fork" for c in calls)
    finally:
        srv.shutdown()
        srv.server_close()


# ── 2. KV-Aware Routing Policy ───────────────────────────────────────────────


def test_kv_aware_routing_tiers_and_guard_precedence() -> None:
    m_loaded = LoadedModel(id="Qwen3-8B", status="loaded")
    node_a = _make_node("node-a", models=[m_loaded], kv_cache_keys=[], yield_on_gaming=True)
    node_b = _make_node("node-b", models=[m_loaded], kv_cache_keys=["conv_abc123"])
    node_c = _make_node("node-c", models=[m_loaded], kv_cache_keys=["pfx_Qwen3-8B_11223344"])
    nodes = {"node-a": node_a, "node-b": node_b, "node-c": node_c}
    guards = GuardConfig()
    control = ControlState()

    # Direct lookup: disk conv_ wins over disk pfx_ and cold node
    dec, _ = resolve_route(
        endpoint="/v1/chat/completions",
        requested_model="Qwen3-8B",
        body={"messages": [{"role": "user", "content": "hi"}]},
        nodes=nodes,
        aliases={},
        control=control,
        guards=guards,
        kv_affinity_keys=("conv_abc123", "pfx_Qwen3-8B_11223344"),
    )
    assert dec is not None
    assert dec.node.node_id == "node-b"
    assert dec.kv_affinity_hit == "disk:conv_abc123"

    # Hot RAM slot on node-a beats disk conv_ on node-b
    dec_ram, _ = resolve_route(
        endpoint="/v1/chat/completions",
        requested_model="Qwen3-8B",
        body={"messages": [{"role": "user", "content": "hi"}]},
        nodes=nodes,
        aliases={},
        control=control,
        guards=guards,
        kv_affinity_keys=("conv_abc123", "pfx_Qwen3-8B_11223344"),
        hot_kv_by_node={"node-a": ("abc123", "Qwen3-8B")},
    )
    assert dec_ram is not None
    assert dec_ram.node.node_id == "node-a"
    assert dec_ram.kv_affinity_hit == "ram:conv_abc123"

    # Gaming mode overrides hot RAM KV affinity on node-a
    dec_game, _ = resolve_route(
        endpoint="/v1/chat/completions",
        requested_model="Qwen3-8B",
        body={"messages": [{"role": "user", "content": "hi"}]},
        nodes=nodes,
        aliases={},
        control=ControlState(gaming_mode=True),
        guards=guards,
        kv_affinity_keys=("conv_abc123", "pfx_Qwen3-8B_11223344"),
        hot_kv_by_node={"node-a": ("abc123", "Qwen3-8B")},
    )
    assert dec_game is not None
    assert dec_game.node.node_id == "node-b"
    assert dec_game.kv_affinity_hit == "disk:conv_abc123"

    # Alias resolution: when primary is cold and fallback serves same loaded model with warm KV, prefer fallback
    aliases = {
        "fast": AliasConfig(
            alias="fast",
            primary_node="node-a",
            primary_model="Qwen3-8B",
            fallback_node="node-c",
            fallback_model="Qwen3-8B",
        )
    }
    dec_alias, _ = resolve_route(
        endpoint="/v1/chat/completions",
        requested_model="fast",
        body={"messages": [{"role": "user", "content": "hi"}]},
        nodes={"node-a": node_a, "node-c": node_c},
        aliases=aliases,
        control=control,
        guards=guards,
        kv_affinity_keys=("pfx_Qwen3-8B_11223344",),
    )
    assert dec_alias is not None
    assert dec_alias.node.node_id == "node-c"
    assert dec_alias.kv_affinity_hit == "prefix:pfx_Qwen3-8B_11223344"


# ── 3. Two-Zone Shared Prefix & KV-Aware Compaction ──────────────────────────


@pytest.mark.asyncio
async def test_two_zone_prefix_hash_stability(tmp_path: Path) -> None:
    store = ChatStore(tmp_path / "chats.db")
    cluster = ClusterState(SplitchConfig())
    cluster.nodes["pc"] = _make_node("pc", models=[LoadedModel(id="Qwen3-8B", status="loaded")])

    conv = store.create_conversation(
        ConversationCreate(
            title="Prefix Test",
            model="Qwen3-8B",
            exec_node="pc",
            tools_enabled=True,
            system_prompt="Always answer concisely.",
        )
    )
    _, turn1 = await prepare_chat_turn(
        conv=conv,
        cluster=cluster,
        store=store,
        data_dir=tmp_path,
        skills_dir=tmp_path / "skills",
        scopes_file=tmp_path / "scopes.json",
        media_service=None,
        user_prompt="First question",
    )
    assert turn1.static_prefix_hash
    assert turn1.static_prefix_tokens > 0

    # Mutate dynamic per-turn state (compacted summary + steps + different user_prompt)
    store.save_compaction(conv.id, "## Active Goal\n- Ship P4.1a", time.time() - 10.0)
    conv_dyn = store.get_conversation(conv.id)
    assert conv_dyn is not None
    conv_dyn = conv_dyn.model_copy(
        update={"steps": [AgentStepItem(id="s1", title="Verify prefix", status="in_progress")]}
    )
    _, turn2 = await prepare_chat_turn(
        conv=conv_dyn,
        cluster=cluster,
        store=store,
        data_dir=tmp_path,
        skills_dir=tmp_path / "skills",
        scopes_file=tmp_path / "scopes.json",
        media_service=None,
        user_prompt="Completely different second question",
    )
    # Zone A hash MUST remain identical across dynamic per-turn changes
    assert turn2.static_prefix_hash == turn1.static_prefix_hash

    # Verify Zone A (<workspace_environment>) comes BEFORE Zone B (<conversation_summary>, <current_steps>)
    sys_msg = turn2.openai_msgs[0]["content"]
    assert "<workspace_environment>" in sys_msg
    assert "<conversation_summary>" in sys_msg
    assert "<current_steps>" in sys_msg
    assert sys_msg.index("<workspace_environment>") < sys_msg.index("<conversation_summary>")
    assert sys_msg.index("<workspace_environment>") < sys_msg.index("<current_steps>")

    # Changing static system_prompt MUST change the hash
    h_a, _ = compute_static_prefix_hash("sys A", [])
    h_b, _ = compute_static_prefix_hash("sys B", [])
    assert h_a != h_b


def test_kv_aware_compaction_snaps_to_snapshot_boundary() -> None:
    base_ts = 1000.0
    msgs: list[ChatMessageRecord] = []
    # 10 messages (5 user/assistant pairs): indices 0..9
    for i in range(5):
        msgs.append(
            ChatMessageRecord(
                id=f"u{i}",
                conversation_id="c1",
                role="user",
                content=f"user {i}",
                created_at=base_ts + i * 2,
            )
        )
        msgs.append(
            ChatMessageRecord(
                id=f"a{i}",
                conversation_id="c1",
                role="assistant",
                content=f"asst {i}",
                created_at=base_ts + i * 2 + 1,
            )
        )

    # Default keep_recent=4 -> default_idx = 6 (u3).
    # Place a KV snapshot on a1 (index 3, ts = base_ts + 3), so user u2 is at index 4 (distance 2 from 6).
    older, recent, bkind = split_for_compaction_with_boundary(
        msgs,
        keep_recent=4,
        snapshot_boundary_ts=[msgs[3].created_at],
    )
    assert bkind == "kv_snapshot"
    assert len(older) == 4
    assert recent[0].id == "u2"

    # Without snapshots, falls back to turn_count at default_idx=6
    older_d, recent_d, bkind_d = split_for_compaction_with_boundary(msgs, keep_recent=4)
    assert bkind_d == "turn_count"
    assert len(older_d) == 6
    assert recent_d[0].id == "u3"


# ── 4. Non-Destructive Conversation Fork + KV Fork Integration ───────────────


def test_conversation_fork_endpoint_copies_prefix_and_forks_kv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SPLITCH_KV_CACHE_DIR", raising=False)
    store = ChatStore(tmp_path / "chats.db")
    conv = store.create_conversation(ConversationCreate(title="Main Thread", model="Qwen3-8B"))
    m1 = store.add_message(
        ChatMessageRecord(
            id="m1", conversation_id=conv.id, role="user", content="hello", created_at=100.0
        )
    )
    m2 = store.add_message(
        ChatMessageRecord(
            id="m2", conversation_id=conv.id, role="assistant", content="hi there", created_at=101.0
        )
    )
    store.add_message(
        ChatMessageRecord(
            id="m3", conversation_id=conv.id, role="user", content="later turn", created_at=102.0
        )
    )

    cdir = tmp_path / ".splitch_kv_cache"
    cdir.mkdir(parents=True, exist_ok=True)
    src_kv = f"conv_{conv.id}"
    (cdir / f"{src_kv}.kv").write_bytes(b"KV-MAIN-THREAD-" * 32)
    kv_routes._record_entry_sync(cdir, src_kv, "Qwen3-8B", 3072, 128 * 1024 * 1024)

    agent_url, srv, calls = _start_kv_agent_server(tmp_path)
    try:
        cluster = ClusterState(SplitchConfig())
        cluster._proxy_client = httpx.AsyncClient()
        cluster.nodes["pc"] = _make_node(
            "pc",
            models=[LoadedModel(id="Qwen3-8B", status="loaded")],
            kv_cache_keys=[src_kv],
            agent_url=agent_url,
        )
        app = FastAPI()
        app.include_router(
            build_chat_router(
                cluster,
                data_dir=tmp_path,
                skills_dir=tmp_path / "skills",
            )
        )
        client = TestClient(app)

        r = client.post(
            f"/api/chat/conversations/{conv.id}/fork",
            json={"from_message_id": m2.id, "fork_kv": True},
        )
        assert r.status_code == 200
        data = r.json()
        assert data["ok"] is True
        assert data["copied_messages"] == 2
        assert data["kv_forked"] is True
        assert data["kv_node_id"] == "pc"

        child_id = data["conversation"]["id"]
        assert child_id != conv.id
        assert data["conversation"]["parent_conversation_id"] == conv.id
        assert data["conversation"]["forked_from_message_id"] == m2.id
        assert data["kv_key"] == f"conv_{child_id}"

        # Parent messages remain completely untouched (non-destructive)
        assert len(store.list_messages(conv.id)) == 3
        child_msgs = store.list_messages(child_id)
        assert [m.content for m in child_msgs] == [m1.content, m2.content]

        # Forked .kv snapshot exists on disk and node telemetry updated
        assert (cdir / f"conv_{child_id}.kv").is_file()
        assert f"conv_{child_id}" in cluster.nodes["pc"].telemetry.kv_cache_keys
        assert any(c["path"] == "/kv/fork" for c in calls)
    finally:
        srv.shutdown()
        srv.server_close()


def test_conversation_fork_first_message_and_missing_returns_404(tmp_path: Path) -> None:
    store = ChatStore(tmp_path / "chats.db")
    conv = store.create_conversation(ConversationCreate(title="First Msg Fork", model="Qwen3-8B"))
    m1 = store.add_message(
        ChatMessageRecord(
            id="m1", conversation_id=conv.id, role="user", content="first prompt", created_at=100.0
        )
    )
    store.add_message(
        ChatMessageRecord(
            id="m2", conversation_id=conv.id, role="assistant", content="first reply", created_at=101.0
        )
    )
    store.add_message(
        ChatMessageRecord(
            id="m3", conversation_id=conv.id, role="user", content="second prompt", created_at=102.0
        )
    )

    cluster = ClusterState(SplitchConfig())
    app = FastAPI()
    app.include_router(build_chat_router(cluster, data_dir=tmp_path, skills_dir=tmp_path / "skills"))
    client = TestClient(app)

    r_first = client.post(
        f"/api/chat/conversations/{conv.id}/fork",
        json={"from_message_id": m1.id, "fork_kv": False},
    )
    assert r_first.status_code == 200
    data = r_first.json()
    assert data["ok"] is True
    assert data["copied_messages"] == 1
    assert data["kv_forked"] is False
    child_id = data["conversation"]["id"]
    assert data["conversation"]["parent_conversation_id"] == conv.id
    assert data["conversation"]["forked_from_message_id"] == m1.id
    assert [m.content for m in store.list_messages(child_id)] == ["first prompt"]
    assert [m.id for m in store.list_messages(conv.id)] == ["m1", "m2", "m3"]

    r_missing_msg = client.post(
        f"/api/chat/conversations/{conv.id}/fork",
        json={"from_message_id": "does-not-exist", "fork_kv": False},
    )
    assert r_missing_msg.status_code == 404

    r_missing_conv = client.post(
        "/api/chat/conversations/no-such-conv/fork",
        json={"from_message_id": m1.id, "fork_kv": False},
    )
    assert r_missing_conv.status_code == 404


def test_conversation_fork_clears_future_compaction_and_keeps_past_compaction(
    tmp_path: Path,
) -> None:
    store = ChatStore(tmp_path / "chats.db")
    conv = store.create_conversation(ConversationCreate(title="Compacted Thread", model="Qwen3-8B"))
    m1 = store.add_message(
        ChatMessageRecord(
            id="m1", conversation_id=conv.id, role="user", content="turn 1", created_at=100.0
        )
    )
    m2 = store.add_message(
        ChatMessageRecord(
            id="m2", conversation_id=conv.id, role="assistant", content="reply 1", created_at=200.0
        )
    )
    store.add_message(
        ChatMessageRecord(
            id="m3", conversation_id=conv.id, role="user", content="turn 2", created_at=300.0
        )
    )
    store.save_compaction(conv.id, "## Active Goal\n- Summary through m2", 200.0)

    # Fork before compaction watermark (compacted_through_ts=200.0 > m1.created_at=100.0):
    # child MUST NOT inherit future compaction summary/watermark.
    forked_before = store.fork_conversation(conv.id, m1.id)
    assert forked_before is not None
    child_before, count_before = forked_before
    assert count_before == 1
    assert child_before.compacted_summary == ""
    assert child_before.compacted_through_ts == 0.0

    # Fork at/after compaction watermark (compacted_through_ts=200.0 <= m2.created_at=200.0):
    # child retains compaction state.
    forked_at = store.fork_conversation(conv.id, m2.id)
    assert forked_at is not None
    child_at, count_at = forked_at
    assert count_at == 2
    assert child_at.compacted_summary == "## Active Goal\n- Summary through m2"
    assert child_at.compacted_through_ts == 200.0

    # Parent stays untouched
    parent_after = store.get_conversation(conv.id)
    assert parent_after is not None
    assert parent_after.compacted_through_ts == 200.0
    assert len(store.list_messages(conv.id)) == 3


def test_agent_kv_fork_same_key_noop_and_lru_eviction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(agent_main, "STORAGE_PATH", str(tmp_path))
    monkeypatch.delenv("SPLITCH_KV_CACHE_DIR", raising=False)
    budget = 64 * 1024 * 1024
    monkeypatch.setenv("SPLITCH_KV_BUDGET_BYTES", str(budget))

    cdir = tmp_path / ".splitch_kv_cache"
    cdir.mkdir(parents=True, exist_ok=True)
    app = FastAPI()
    app.include_router(kv_routes.build_kv_agent_router(lambda: agent_main))
    client = TestClient(app)

    # 1. source_key == target_key is a safe no-op leaving the file intact
    same_payload = b"SAME-KEY-KV-SNAPSHOT-" * 32
    (cdir / "conv_same.kv").write_bytes(same_payload)
    kv_routes._record_entry_sync(
        cdir, "conv_same", "Qwen3-8B", 1024, budget, kind="conv", prefix_hash="abcd1234"
    )
    r_same = client.post(
        "/kv/fork",
        json={
            "source_key": "conv_same",
            "target_key": "conv_same",
            "model": "Qwen3-8B",
            "kind": "conv",
        },
    )
    assert r_same.status_code == 200
    assert r_same.json()["ok"] is True
    assert r_same.json()["key"] == "conv_same"
    assert (cdir / "conv_same.kv").read_bytes() == same_payload

    # 2. LRU eviction triggered when forked copy pushes total over SPLITCH_KV_BUDGET_BYTES (64 MiB).
    # Create two 25 MiB sparse files (total 50 MiB < 64 MiB), then fork conv_newer (75 MiB > 64 MiB).
    for stale_name in ("conv_same.kv",):
        (cdir / stale_name).unlink(missing_ok=True)
    (cdir / "kv_index.json").unlink(missing_ok=True)

    sparse_bytes = 25 * 1024 * 1024
    for fname in ("conv_oldest.kv", "conv_newer.kv"):
        with open(cdir / fname, "wb") as fh:
            fh.truncate(sparse_bytes)

    now = time.time()
    kv_routes._save_index_sync(
        cdir,
        {
            "conv_oldest": {
                "model": "Qwen3-8B",
                "n_tokens": 2048,
                "updated_at": now - 100.0,
                "kind": "conv",
                "prefix_hash": "",
            },
            "conv_newer": {
                "model": "Qwen3-8B",
                "n_tokens": 2048,
                "updated_at": now - 10.0,
                "kind": "conv",
                "prefix_hash": "",
            },
        },
    )

    r_lru = client.post(
        "/kv/fork",
        json={
            "source_key": "conv_newer",
            "target_key": "branch_child",
            "model": "Qwen3-8B",
            "kind": "branch",
        },
    )
    assert r_lru.status_code == 200
    assert r_lru.json()["ok"] is True
    assert not (cdir / "conv_oldest.kv").exists()
    assert (cdir / "conv_newer.kv").is_file()
    assert (cdir / "branch_child.kv").is_file()
    status_keys = {e["key"] for e in client.get("/kv/status").json()["entries"]}
    assert status_keys == {"conv_newer", "branch_child"}


def test_resolve_route_force_node_and_unverified_vision_fallback() -> None:
    m_unverified = LoadedModel(id="Qwen3-8B", status="loaded", verified_capabilities=[])
    node_a = _make_node("node-a", models=[m_unverified], kv_cache_keys=[])
    node_b = _make_node("node-b", models=[m_unverified], kv_cache_keys=["conv_abc123", "conv_vis1"])
    nodes = {"node-a": node_a, "node-b": node_b}
    guards = GuardConfig()

    # 1. force_node set to cold node-a MUST NOT route to warm KV node-b (direct lookup)
    dec_direct, _ = resolve_route(
        endpoint="/v1/chat/completions",
        requested_model="Qwen3-8B",
        body={"messages": [{"role": "user", "content": "hi"}]},
        nodes=nodes,
        aliases={},
        control=ControlState(force_node="node-a"),
        guards=guards,
        kv_affinity_keys=("conv_abc123",),
        hot_kv_by_node={"node-b": ("abc123", "Qwen3-8B")},
    )
    assert dec_direct is not None
    assert dec_direct.node.node_id == "node-a"
    assert dec_direct.kv_affinity_hit is None

    # 2. force_node set to cold node-a MUST NOT route to warm KV fallback node-b (alias lookup)
    aliases = {
        "fast": AliasConfig(
            alias="fast",
            primary_node="node-a",
            primary_model="Qwen3-8B",
            fallback_node="node-b",
            fallback_model="Qwen3-8B",
        ),
        "vision": AliasConfig(
            alias="vision",
            primary_node="node-a",
            primary_model="Qwen3-8B",
            fallback_node="node-b",
            fallback_model="Qwen3-8B",
        ),
    }
    dec_alias, _ = resolve_route(
        endpoint="/v1/chat/completions",
        requested_model="fast",
        body={"messages": [{"role": "user", "content": "hi"}]},
        nodes=nodes,
        aliases=aliases,
        control=ControlState(force_node="node-a"),
        guards=guards,
        kv_affinity_keys=("conv_abc123",),
        hot_kv_by_node={"node-b": ("abc123", "Qwen3-8B")},
    )
    assert dec_alias is not None
    assert dec_alias.node.node_id == "node-a"
    assert dec_alias.kv_affinity_hit is None

    # 3. Vision request where both primary and fallback lack verified vision:
    # must NOT fail over to unverified fallback (even though fallback has warm KV)
    vision_body = {
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "describe"},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},
                ],
            }
        ]
    }
    dec_vis, reasons_vis = resolve_route(
        endpoint="/v1/chat/completions",
        requested_model="auto",
        body=vision_body,
        nodes=nodes,
        aliases=aliases,
        control=ControlState(),
        guards=guards,
        kv_affinity_keys=("conv_vis1",),
        hot_kv_by_node={"node-b": ("vis1", "Qwen3-8B")},
    )
    assert dec_vis is not None
    assert dec_vis.node.node_id == "node-a"
    assert dec_vis.fallback_reason is None
    assert dec_vis.kv_affinity_hit is None
    assert any("vision unverified" in r for r in reasons_vis)


def test_proxy_kv_affinity_headers_and_invalid_header_sanitization() -> None:
    hits: dict[str, int] = {"cold": 0, "warm": 0}

    def _start_engine(tag: str) -> tuple[str, ThreadingHTTPServer]:
        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_POST(self) -> None:
                hits[tag] += 1
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
                if body.get("stream"):
                    chunk = (
                        f"data: {json.dumps({'choices': [{'delta': {'content': tag}}]})}\n\n"
                        "data: [DONE]\n\n"
                    ).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(chunk)))
                    self.end_headers()
                    self.wfile.write(chunk)
                    return
                raw = json.dumps(
                    {
                        "id": f"cmpl-{tag}",
                        "choices": [{"message": {"role": "assistant", "content": tag}}],
                        "usage": {"prompt_tokens": 12, "completion_tokens": 1},
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{srv.server_address[1]}", srv

    cold_url, srv_cold = _start_engine("cold")
    warm_url, srv_warm = _start_engine("warm")
    try:
        cluster = ClusterState(SplitchConfig())
        m_loaded = LoadedModel(id="Qwen3-8B", status="loaded")
        cold_node = _make_node("cold-node", models=[m_loaded], kv_cache_keys=[], agent_url=cold_url)
        cold_node.engine_url = cold_url
        warm_node = _make_node(
            "warm-node",
            models=[m_loaded],
            kv_cache_keys=["conv_thread_42"],
            agent_url=warm_url,
        )
        warm_node.engine_url = warm_url
        cluster.nodes["cold-node"] = cold_node
        cluster.nodes["warm-node"] = warm_node

        @contextlib.asynccontextmanager
        async def _lifespan(_app: FastAPI):
            cluster._proxy_client = httpx.AsyncClient()
            try:
                yield
            finally:
                await cluster._proxy_client.aclose()

        app = FastAPI(lifespan=_lifespan)

        @app.post("/v1/chat/completions")
        async def _proxy_chat(request: Request):
            return await forward_inference(request, cluster, "/v1/chat/completions")

        with TestClient(app) as tc:
            # Valid X-Splitch-Conversation-Id routes to warm-node & sets X-Splitch-KV-Affinity
            r_valid = tc.post(
                "/v1/chat/completions",
                headers={"X-Splitch-Conversation-Id": "thread_42"},
                json={"model": "Qwen3-8B", "messages": [{"role": "user", "content": "hi"}]},
            )
            assert r_valid.status_code == 200
            assert r_valid.headers.get("X-Splitch-Node") == "warm-node"
            assert r_valid.headers.get("X-Splitch-KV-Affinity") == "disk:conv_thread_42"

            # Streaming also preserves X-Splitch-KV-Affinity
            r_stream = tc.post(
                "/v1/chat/completions",
                headers={"X-Splitch-Conversation-Id": "thread_42"},
                json={
                    "model": "Qwen3-8B",
                    "stream": True,
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
            assert r_stream.status_code == 200
            assert r_stream.headers.get("X-Splitch-Node") == "warm-node"
            assert r_stream.headers.get("X-Splitch-KV-Affinity") == "disk:conv_thread_42"

            # Invalid header characters or overlong IDs are safely ignored (no crash, no KV affinity)
            for bad_hdr in ("../etc/passwd", "bad conv id!@#", "x" * 121):
                r_bad = tc.post(
                    "/v1/chat/completions",
                    headers={"X-Splitch-Conversation-Id": bad_hdr},
                    json={"model": "Qwen3-8B", "messages": [{"role": "user", "content": "hi"}]},
                )
                assert r_bad.status_code == 200
                assert r_bad.headers.get("X-Splitch-Node") == "cold-node"
                assert "X-Splitch-KV-Affinity" not in r_bad.headers
    finally:
        srv_cold.shutdown()
        srv_cold.server_close()
        srv_warm.shutdown()
        srv_warm.server_close()


@pytest.mark.asyncio
async def test_post_compaction_skips_stale_conv_kv_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SPLITCH_KV_PREFIX_MIN_TOKENS", "100000")
    monkeypatch.setenv("SPLITCH_KV_MIN_TOKENS", "100000")

    agent_calls: list[dict[str, Any]] = []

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
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            if self.path in ("/kv/restore", "/kv/save"):
                agent_calls.append({"path": self.path, "body": body})
                self._send_json(200, {"ok": True, "key": body.get("key", ""), "n_tokens": 512})
                return
            if self.path in ("/v1/chat/completions", "/engine/proxy/v1/chat/completions"):
                if not body.get("stream"):
                    self._send_json(
                        200,
                        {
                            "choices": [
                                {"message": {"role": "assistant", "content": "## Active Goal\n- Test"}}
                            ]
                        },
                    )
                    return
                sse = (
                    f"data: {json.dumps({'choices': [{'delta': {'content': 'post-compact reply'}}]})}\n\n"
                    "data: [DONE]\n\n"
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(sse)))
                self.end_headers()
                self.wfile.write(sse)
                return
            self._send_json(404, {"detail": "not found"})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base_url = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        store = ChatStore(tmp_path / "chats.db")
        conv = store.create_conversation(
            ConversationCreate(
                title="Compact KV Skip",
                model="Qwen3-8B",
                tools_enabled=False,
                web_search_enabled=False,
            )
        )
        for i in range(4):
            store.add_message(
                ChatMessageRecord(
                    id=f"u{i}",
                    conversation_id=conv.id,
                    role="user",
                    content=f"user {i}",
                    created_at=100.0 + i * 2,
                )
            )
            store.add_message(
                ChatMessageRecord(
                    id=f"a{i}",
                    conversation_id=conv.id,
                    role="assistant",
                    content=f"asst {i}",
                    created_at=101.0 + i * 2,
                )
            )

        cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
        node = _make_node(
            "pc",
            models=[LoadedModel(id="Qwen3-8B", status="loaded")],
            kv_cache_keys=[f"conv_{conv.id}"],
            agent_url=base_url,
        )
        node.engine_url = base_url
        cluster.nodes["pc"] = node
        cluster._last_kv_conv_by_node = {"pc": (conv.id, "Qwen3-8B")}

        async with httpx.AsyncClient() as proxy_client:
            cluster._proxy_client = proxy_client
            c_res = await run_compaction(cluster, store, conv, keep_recent=4)
            assert c_res.compacted is True
            assert c_res.kv_invalidated is True
            assert conv.id in cluster._kv_post_compact_convs

        @contextlib.asynccontextmanager
        async def _lifespan(_app: FastAPI):
            cluster._proxy_client = httpx.AsyncClient()
            try:
                yield
            finally:
                await cluster._proxy_client.aclose()

        app = FastAPI(lifespan=_lifespan)
        app.include_router(
            build_chat_router(cluster, data_dir=tmp_path, skills_dir=tmp_path / "skills")
        )
        with TestClient(app) as tc:
            # Turn 1 immediately after compaction: MUST NOT restore stale conv_{conv.id}
            r1 = tc.post(
                f"/api/chat/conversations/{conv.id}/send",
                json={"content": "continue after compact"},
            )
            assert r1.status_code == 200
            assert "post-compact reply" in r1.text
            assert not any(
                c["path"] == "/kv/restore" and c["body"].get("key") == f"conv_{conv.id}"
                for c in agent_calls
            )
            assert conv.id not in cluster._kv_post_compact_convs

            # Simulate slot eviction/switch to another conversation; Turn 2 is now eligible
            # to restore conv_{conv.id} again because the post-compact skip was consumed.
            cluster._last_kv_conv_by_node = {"pc": ("other-conv", "Qwen3-8B")}
            r2 = tc.post(
                f"/api/chat/conversations/{conv.id}/send",
                json={"content": "follow up turn"},
            )
            assert r2.status_code == 200
            assert any(
                c["path"] == "/kv/restore" and c["body"].get("key") == f"conv_{conv.id}"
                for c in agent_calls
            )
    finally:
        srv.shutdown()
        srv.server_close()
