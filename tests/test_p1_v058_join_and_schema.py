"""Independent verification tests for Splitch v0.58.0 (Cluster Join & Pre-1.0 Schema Migration)."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from backend.router import app as router_mod
from backend.router.chat_store import ChatStore
from backend.router.memory_store import MemoryStore
from backend.router.trace_store import TraceStore
from backend.shared.cluster_join import convert_standalone_to_worker
from backend.shared.models import (
    ConversationCreate,
    ConversationUpdate,
    JoinClusterResult,
    MemoryCreateRequest,
    TraceEntry,
)


@contextmanager
def _loopback_target_router(
    *,
    expected_token: str = "valid-join-token",
    public_key: str = "ed25519:TESTROUTERPUBKEY1234567890",
) -> Iterator[tuple[str, list[dict[str, Any]]]]:
    """Run a real loopback HTTP server implementing POST /api/nodes."""
    recorded: list[dict[str, Any]] = []

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            if self.path == "/health":
                body = json.dumps({"status": "ok"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or "0")
            raw_body = self.rfile.read(length) if length > 0 else b"{}"
            try:
                payload = json.loads(raw_body.decode("utf-8"))
            except ValueError:
                payload = {}

            token = self.headers.get("X-Splitch-Join-Token", "")
            auth = self.headers.get("Authorization", "")
            recorded.append(
                {
                    "path": self.path,
                    "token": token,
                    "auth": auth,
                    "payload": payload,
                }
            )

            if self.path != "/api/nodes":
                body = json.dumps({"detail": "Not found"}).encode("utf-8")
                self.send_response(404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if expected_token and token != expected_token:
                body = json.dumps({"detail": "Invalid or expired join token"}).encode("utf-8")
                self.send_response(401)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            node_id = str(payload.get("id") or "worker")
            resp_payload = {
                "node_id": node_id,
                "display_name": str(payload.get("display_name") or node_id),
                "role": str(payload.get("role") or "gpu"),
                "agent_url": str(payload.get("agent_url") or ""),
                "engine_url": str(payload.get("engine_url") or ""),
                "media_url": str(payload.get("media_url") or ""),
                "online": True,
            }
            body = json.dumps(resp_payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            if public_key:
                self.send_header("X-Splitch-Router-Public-Key", public_key)
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    try:
        yield f"http://{host}:{port}", recorded
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def _seed_standalone_root(root: Path) -> dict[str, bytes]:
    """Populate a realistic standalone Splitch data root and return original file bytes."""
    data_dir = root / "data"
    models_dir = root / "models"
    data_dir.mkdir(parents=True, exist_ok=True)
    models_dir.mkdir(parents=True, exist_ok=True)

    files: dict[Path, bytes] = {
        data_dir / "chats.db": b"SQLite format 3\x00chats",
        data_dir / "chats.db-wal": b"wal-bytes",
        data_dir / "memories.db": b"SQLite format 3\x00memories",
        data_dir / "traces.db": b"SQLite format 3\x00traces",
        data_dir / "aliases.json": b'{"fast": {"model": "test"}}',
        data_dir / "router_ed25519.pem": b"DUMMY-ROUTER-KEY-FIXTURE\n",
        root / ".splitch_state.json": b'{"gaming_mode": false}',
        root / "install_meta.json": json.dumps(
            {"install_mode": "source", "agent_only": False}, indent=2
        ).encode("utf-8"),
        root / "desktop.json": json.dumps(
            {"mode": "standalone", "router_url": "http://127.0.0.1:8080"}, indent=2
        ).encode("utf-8"),
        root / "agent_launch.json": json.dumps(
            {"cmd": ["python", "-m", "backend.agent.main"], "env": {"EXISTING": "1"}},
            indent=2,
        ).encode("utf-8"),
        models_dir / "test.gguf": b"GGUF-SENTINEL-DO-NOT-TOUCH-12345",
    }
    for path, content in files.items():
        path.write_bytes(content)
    return {str(p): content for p, content in files.items()}


def test_standalone_to_worker_bad_token_zero_side_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))
    snapshots = _seed_standalone_root(tmp_path)

    with _loopback_target_router(expected_token="secret-good-token") as (router_url, recorded):
        res = convert_standalone_to_worker(
            router_url,
            join_token="bad-token",
            node_id="worker-a",
            advertise_host="127.0.0.1",
            data_root=tmp_path,
        )

    assert res.ok is False
    assert res.error is not None and "401" in res.error
    assert len(recorded) == 1
    assert not (tmp_path / "archive").exists()

    for path_str, original in snapshots.items():
        p = Path(path_str)
        assert p.is_file(), f"Expected file {p} to remain untouched after 401"
        assert p.read_bytes() == original


def test_standalone_to_worker_dry_run_zero_side_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))
    snapshots = _seed_standalone_root(tmp_path)

    with _loopback_target_router(expected_token="secret-good-token") as (router_url, recorded):
        res = convert_standalone_to_worker(
            router_url,
            join_token="secret-good-token",
            node_id="worker-dry",
            dry_run=True,
            data_root=tmp_path,
        )

    assert res.ok is True
    assert res.dry_run is True
    assert res.node_id == "worker-dry"
    assert recorded == []
    assert not (tmp_path / "archive").exists()

    for path_str, original in snapshots.items():
        p = Path(path_str)
        assert p.is_file()
        assert p.read_bytes() == original


def test_standalone_to_worker_archive_mode_and_model_preservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))
    snapshots = _seed_standalone_root(tmp_path)
    expected_pub = "ed25519:CLUSTERHUBPUBKEY99887766"

    with _loopback_target_router(
        expected_token="cluster-join-ok",
        public_key=expected_pub,
    ) as (router_url, recorded):
        res = convert_standalone_to_worker(
            router_url,
            join_token="cluster-join-ok",
            node_id="pc-worker",
            display_name="PC Worker",
            role="gpu",
            advertise_host="10.20.30.40",
            agent_port=8090,
            engine_port=8081,
            data_root=tmp_path,
        )

    assert res.ok is True
    assert res.dry_run is False
    assert res.purged is False
    assert res.router_public_key_pinned is True
    assert res.node_id == "pc-worker"
    assert res.archived_path is not None

    assert len(recorded) == 1
    assert recorded[0]["payload"]["id"] == "pc-worker"
    assert recorded[0]["payload"]["agent_url"] == "https://10.20.30.40:8090"

    meta = json.loads((tmp_path / "install_meta.json").read_text(encoding="utf-8"))
    assert meta["agent_only"] is True
    assert meta["joined_router_url"] == router_url
    assert meta["node_id"] == "pc-worker"
    assert meta["router_public_key"] == expected_pub

    desk = json.loads((tmp_path / "desktop.json").read_text(encoding="utf-8"))
    assert desk["mode"] == "remote"
    assert desk["router_url"] == router_url

    launch = json.loads((tmp_path / "agent_launch.json").read_text(encoding="utf-8"))
    assert launch["env"]["SPLITCH_ROUTER_PUBLIC_KEY"] == expected_pub
    assert launch["env"]["EXISTING"] == "1"

    archive_dir = Path(res.archived_path)
    assert archive_dir.is_dir()
    for fname in ("chats.db", "aliases.json", "memories.db", "traces.db", "router_ed25519.pem"):
        assert not (tmp_path / "data" / fname).exists()
        assert (archive_dir / fname).is_file()
    assert not (tmp_path / ".splitch_state.json").exists()
    assert (archive_dir / ".splitch_state.json").is_file()

    # Model weights must NEVER be moved, archived, or altered.
    gguf_path = tmp_path / "models" / "test.gguf"
    assert gguf_path.is_file()
    assert gguf_path.read_bytes() == snapshots[str(gguf_path)]


def test_standalone_to_worker_purge_mode_preserves_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))
    snapshots = _seed_standalone_root(tmp_path)

    with _loopback_target_router(expected_token="purge-token") as (router_url, _recorded):
        res = convert_standalone_to_worker(
            router_url,
            join_token="purge-token",
            node_id="purge-worker",
            advertise_host="127.0.0.1",
            purge_router_data=True,
            data_root=tmp_path,
        )

    assert res.ok is True
    assert res.purged is True
    assert res.archived_path is None
    assert "chats.db" in res.handled_files
    assert "aliases.json" in res.handled_files
    assert not (tmp_path / "archive").exists()

    for fname in ("chats.db", "aliases.json", "memories.db", "traces.db", "router_ed25519.pem"):
        assert not (tmp_path / "data" / fname).exists()
    assert not (tmp_path / ".splitch_state.json").exists()

    gguf_path = tmp_path / "models" / "test.gguf"
    assert gguf_path.is_file()
    assert gguf_path.read_bytes() == snapshots[str(gguf_path)]


def test_router_api_nodes_header_and_join_cluster_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("SPLITCH_ALLOW_UI_UPDATE", "1")
    _seed_standalone_root(tmp_path)

    with TestClient(router_mod.app, base_url="http://127.0.0.1:8080") as tc:
        if not router_mod.cluster.router_public_key_compact:
            rot = tc.post("/api/auth/rotate-agent-keys")
            assert rot.status_code == 200
            assert rot.json()["public_key"].startswith("ed25519:")

        expected_key = router_mod.cluster.router_public_key_compact
        assert expected_key.startswith("ed25519:")

        node_resp = tc.post(
            "/api/nodes",
            json={
                "id": "v058-temp-node",
                "display_name": "Temp Node",
                "role": "gpu",
                "agent_url": "http://127.0.0.1:18090",
                "engine_url": "http://127.0.0.1:18081",
                "media_url": "",
                "storage_path": str(tmp_path / "models"),
            },
        )
        try:
            assert node_resp.status_code == 200
            assert node_resp.headers.get("x-splitch-router-public-key") == expected_key
        finally:
            tc.delete("/api/nodes/v058-temp-node")

        bad_scheme = tc.post(
            "/api/system/join-cluster",
            json={"router_url": "ftp://invalid.local:8080", "join_token": "tok"},
        )
        assert bad_scheme.status_code == 200
        bad_parsed = JoinClusterResult.model_validate(bad_scheme.json())
        assert bad_parsed.ok is False
        assert bad_parsed.error is not None and "http://" in bad_parsed.error

        with _loopback_target_router(
            expected_token="api-join-tok",
            public_key="ed25519:APIJOINKEY112233",
        ) as (target_url, _recorded):
            join_resp = tc.post(
                "/api/system/join-cluster",
                json={
                    "router_url": target_url,
                    "join_token": "api-join-tok",
                    "node_id": "endpoint-worker",
                    "advertise_host": "127.0.0.1",
                },
            )
            assert join_resp.status_code == 200
            join_parsed = JoinClusterResult.model_validate(join_resp.json())
            assert join_parsed.ok is True
            assert join_parsed.router_public_key_pinned is True
            assert join_parsed.node_id == "endpoint-worker"

        meta = json.loads((tmp_path / "install_meta.json").read_text(encoding="utf-8"))
        assert meta["agent_only"] is True
        assert meta["router_public_key"] == "ed25519:APIJOINKEY112233"


def _seed_pre_v058_databases(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Create legacy pre-1.0 SQLite DBs lacking `owner` columns and `workspaces` table."""
    now = time.time() - 600.0
    chats_db = tmp_path / "chats.db"
    with sqlite3.connect(str(chats_db)) as conn:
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
                pinned INTEGER NOT NULL DEFAULT 0,
                compacted_summary TEXT NOT NULL DEFAULT '',
                compacted_through_ts REAL NOT NULL DEFAULT 0.0,
                enabled_skills_json TEXT NOT NULL DEFAULT '[]',
                enabled_mcps_json TEXT NOT NULL DEFAULT '[]',
                system_prompt TEXT NOT NULL DEFAULT '',
                deleted_at REAL DEFAULT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE artifacts (
                id TEXT PRIMARY KEY,
                conversation_id TEXT NOT NULL,
                slug TEXT NOT NULL,
                title TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT 'report',
                status TEXT NOT NULL DEFAULT 'draft',
                current_version INTEGER NOT NULL DEFAULT 1,
                content TEXT NOT NULL,
                summary TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            """
        )
        conn.execute(
            """
            INSERT INTO conversations (id, title, exec_node, workspace_subpath, created_at, updated_at)
            VALUES ('conv-pre', 'Legacy Project Chat', 'pc', 'proj/alpha', ?, ?)
            """,
            (now, now + 10.0),
        )
        conn.execute(
            """
            INSERT INTO conversations (id, title, exec_node, workspace_subpath, created_at, updated_at)
            VALUES ('conv-empty', 'Legacy General Chat', 'pc', '', ?, ?)
            """,
            (now, now + 5.0),
        )
        conn.execute(
            """
            INSERT INTO artifacts (id, conversation_id, slug, title, content, created_at, updated_at)
            VALUES ('art-pre', 'conv-pre', 'notes.md', 'Notes', 'legacy content', ?, ?)
            """,
            (now, now + 10.0),
        )

    memories_db = tmp_path / "memories.db"
    with sqlite3.connect(str(memories_db)) as conn:
        conn.executescript(
            """
            CREATE TABLE memories (
                id TEXT PRIMARY KEY,
                scope TEXT NOT NULL,
                kind TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'user',
                content TEXT NOT NULL,
                tags_json TEXT NOT NULL DEFAULT '[]',
                file_refs_json TEXT NOT NULL DEFAULT '[]',
                source_conv_id TEXT NOT NULL DEFAULT '',
                importance REAL NOT NULL DEFAULT 0.5,
                confidence REAL NOT NULL DEFAULT 1.0,
                hit_count INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                last_accessed_at REAL NOT NULL
            );
            """
        )
        conn.execute(
            """
            INSERT INTO memories (id, scope, kind, content, created_at, updated_at, last_accessed_at)
            VALUES ('mem-pre', 'global', 'fact', 'Legacy memory row', ?, ?, ?)
            """,
            (now, now, now),
        )

    traces_db = tmp_path / "traces.db"
    with sqlite3.connect(str(traces_db)) as conn:
        conn.executescript(
            """
            CREATE TABLE traces (
                id TEXT PRIMARY KEY,
                timestamp REAL NOT NULL,
                endpoint TEXT NOT NULL,
                requested_model TEXT NOT NULL,
                resolved_node TEXT NOT NULL,
                resolved_model TEXT NOT NULL,
                fallback_reason TEXT,
                status_code INTEGER NOT NULL,
                stream INTEGER NOT NULL DEFAULT 0,
                ttft_ms REAL,
                duration_ms REAL NOT NULL,
                prompt_tokens INTEGER NOT NULL DEFAULT 0,
                completion_tokens INTEGER NOT NULL DEFAULT 0,
                tokens_per_sec REAL,
                attempts INTEGER NOT NULL DEFAULT 1,
                est_vram_mb REAL,
                route_latency_ms REAL,
                skip_reasons_json TEXT NOT NULL DEFAULT '{}',
                error TEXT
            );
            """
        )
        conn.execute(
            """
            INSERT INTO traces (id, timestamp, endpoint, requested_model, resolved_node, resolved_model, status_code, duration_ms)
            VALUES ('tr-pre', ?, '/v1/chat/completions', 'fast', 'pc', 'qwen', 200, 42.0)
            """,
            (now,),
        )

    return chats_db, memories_db, traces_db


def test_pre10_owner_migration_and_workspaces_backfill_and_upserts(tmp_path: Path) -> None:
    chats_db, memories_db, traces_db = _seed_pre_v058_databases(tmp_path)

    chat_store = ChatStore(chats_db)
    empty_conv = chat_store.get_conversation("conv-empty")
    assert empty_conv is not None and empty_conv.owner == "local"
    mem_store = MemoryStore(memories_db)
    trace_store = TraceStore(traces_db)

    # 1. Verify `owner` column added to all 4 tables + `workspaces` table created.
    with sqlite3.connect(str(chats_db)) as conn:
        conv_cols = {r[1] for r in conn.execute("PRAGMA table_info(conversations)").fetchall()}
        art_cols = {r[1] for r in conn.execute("PRAGMA table_info(artifacts)").fetchall()}
        ws_cols = {r[1] for r in conn.execute("PRAGMA table_info(workspaces)").fetchall()}
        ws_rows = conn.execute("SELECT node_id, subpath, label, owner FROM workspaces").fetchall()

    assert "owner" in conv_cols
    assert "owner" in art_cols
    assert {"id", "node_id", "subpath", "label", "owner", "created_at", "updated_at"} <= ws_cols
    assert ws_rows == [("pc", "proj/alpha", "alpha", "local")]

    with sqlite3.connect(str(memories_db)) as conn:
        mem_cols = {r[1] for r in conn.execute("PRAGMA table_info(memories)").fetchall()}
    assert "owner" in mem_cols

    with sqlite3.connect(str(traces_db)) as conn:
        trace_cols = {r[1] for r in conn.execute("PRAGMA table_info(traces)").fetchall()}
    assert "owner" in trace_cols

    # 2. Re-running ChatStore init is idempotent (no duplicate workspaces).
    chat_store_reinit = ChatStore(chats_db)
    with sqlite3.connect(str(chats_db)) as conn:
        ws_rows_after = conn.execute(
            "SELECT node_id, subpath, owner FROM workspaces"
        ).fetchall()
    assert ws_rows_after == [("pc", "proj/alpha", "local")]

    # 3. Pre-existing & newly inserted records default `owner` to 'local'.
    pre_conv = chat_store_reinit.get_conversation("conv-pre")
    assert pre_conv is not None and pre_conv.owner == "local"
    pre_art = chat_store_reinit.get_artifact("conv-pre", "art-pre")
    assert pre_art is not None and pre_art.owner == "local"

    new_conv = chat_store_reinit.create_conversation(
        ConversationCreate(
            title="New Workspace Chat",
            exec_node="mac",
            workspace_subpath="apps/beta",
        )
    )
    assert new_conv.owner == "local"

    new_art = chat_store_reinit.upsert_artifact(
        conversation_id=new_conv.id,
        slug="plan.md",
        title="Plan",
        content="# Plan",
    )
    assert new_art.owner == "local"

    # Verify create_conversation upserted ("mac", "apps/beta") into workspaces.
    with sqlite3.connect(str(chats_db)) as conn:
        beta_rows = conn.execute(
            "SELECT node_id, subpath, label, owner FROM workspaces WHERE node_id = 'mac' AND subpath = 'apps/beta'"
        ).fetchall()
    assert beta_rows == [("mac", "apps/beta", "beta", "local")]

    # Verify update_conversation upserts a new workspace_subpath and refreshes updated_at on conflict.
    updated_conv = chat_store_reinit.update_conversation(
        new_conv.id,
        ConversationUpdate(workspace_subpath="apps/gamma"),
    )
    assert updated_conv is not None and updated_conv.workspace_subpath == "apps/gamma"
    with sqlite3.connect(str(chats_db)) as conn:
        gamma_before = conn.execute(
            "SELECT updated_at FROM workspaces WHERE node_id = 'mac' AND subpath = 'apps/gamma'"
        ).fetchone()
    assert gamma_before is not None

    time.sleep(0.01)
    chat_store_reinit.update_conversation(
        new_conv.id,
        ConversationUpdate(title="Renamed Gamma Chat"),
    )
    with sqlite3.connect(str(chats_db)) as conn:
        gamma_rows = conn.execute(
            "SELECT updated_at, owner FROM workspaces WHERE node_id = 'mac' AND subpath = 'apps/gamma'"
        ).fetchall()
    assert len(gamma_rows) == 1
    assert gamma_rows[0][1] == "local"
    assert float(gamma_rows[0][0]) >= float(gamma_before[0])

    # 4. MemoryStore & TraceStore pre-existing and newly inserted rows default `owner == 'local'`.
    pre_mem = mem_store.get_memory("mem-pre")
    assert pre_mem is not None and pre_mem.owner == "local"
    new_mem = mem_store.add_memory(MemoryCreateRequest(content="Fresh fact", scope="global"))
    assert new_mem.owner == "local"

    trace_store._append_trace_sync(
        TraceEntry(
            id="tr-new",
            timestamp=time.time(),
            endpoint="/v1/chat/completions",
            requested_model="fast",
            resolved_node="mac",
            resolved_model="llama",
            status_code=200,
            duration_ms=15.0,
        )
    )
    traces = trace_store._recent_traces_sync(10)
    by_id = {t.id: t for t in traces}
    assert by_id["tr-pre"].owner == "local"
    assert by_id["tr-new"].owner == "local"
