"""Zero-mock tests for Splitch P4.1b — Multi-Slot/Multi-Engine KV & Cross-Node KV Migration."""

from __future__ import annotations

import hashlib
import threading
import time
from pathlib import Path

import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.agent import kv_routes
from backend.router.chat_stream_runner import _select_kv_slot
from backend.router.config import SplitchConfig
from backend.router.kv_api import build_kv_router
from backend.router.telemetry import ClusterState
from backend.shared.models import LoadedModel, NodeStatus, NodeTelemetry


class _AgentMainStub:
    def __init__(
        self,
        node_id: str,
        storage_dir: Path,
        *,
        engine: str = "llama-server",
        engine_build: str = "b13581",
        context_length: int = 32768,
        kv_slots_total: int = 4,
        mlx_installed: bool = False,
        strata_healthy: bool = False,
    ) -> None:
        self.NODE_ID = node_id
        self.STORAGE_PATH = str(storage_dir)
        self.ENGINE_URL = "http://127.0.0.1:1"

        class _State:
            client = None
            kv_hits = 2
            kv_saves = 3
            kv_restores = 2
            kv_last_save_ms = 14.5
            kv_last_restore_ms = 22.1
            snapshot = NodeTelemetry(
                node_id=node_id,
                platform="linux",
                timestamp=time.time(),
                engine=engine,
                engine_healthy=True,
                engine_build=engine_build,
                context_length=context_length,
                kv_slots_total=kv_slots_total,
                mlx_installed=mlx_installed,
                strata_healthy=strata_healthy,
                storage_mounted=True,
            )

        self.state = _State()


def _start_real_kv_agent(stub: _AgentMainStub) -> tuple[str, uvicorn.Server, threading.Thread]:
    """Run real `build_kv_agent_router` on an ephemeral loopback port."""
    import socket

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    app = FastAPI()
    app.include_router(kv_routes.build_kv_agent_router(lambda: stub))
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 5.0
    while not server.started and time.time() < deadline:
        time.sleep(0.02)
    return f"http://127.0.0.1:{port}", server, thread


def _make_node(
    node_id: str,
    *,
    agent_url: str,
    models: list[LoadedModel],
    kv_cache_keys: list[str] | None = None,
    engine_build: str = "b13581",
    context_length: int = 32768,
    kv_slots_total: int = 4,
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
            kv_slots_total=kv_slots_total,
            storage_mounted=True,
            vram_total_mb=24576,
            vram_free_mb=20000,
            models=models,
            kv_cache_keys=kv_cache_keys or [],
        ),
    )


def test_agent_kv_status_reports_multi_slot_and_multi_engine_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SPLITCH_KV_CACHE_DIR", raising=False)
    stub = _AgentMainStub(
        "mac",
        tmp_path,
        engine="llama-server",
        engine_build="b13581",
        context_length=32768,
        kv_slots_total=4,
        mlx_installed=True,
        strata_healthy=True,
    )
    app = FastAPI()
    app.include_router(kv_routes.build_kv_agent_router(lambda: stub))
    client = TestClient(app)

    r = client.get("/kv/status")
    assert r.status_code == 200
    body = r.json()
    assert body["engine"] == "llama-server"
    assert body["engine_build"] == "b13581"
    assert body["context_length"] == 32768
    assert body["slots_total"] == 4
    assert body["mlx_prompt_cache"] is True
    assert body["strata_kv_supported"] is True


def test_agent_kv_blob_export_import_and_compatibility_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SPLITCH_KV_CACHE_DIR", raising=False)
    src_dir = tmp_path / "src"
    dst_dir = tmp_path / "dst"
    src_stub = _AgentMainStub("src", src_dir, engine_build="b13581", context_length=32768)
    dst_stub = _AgentMainStub("dst", dst_dir, engine_build="b13581", context_length=32768)

    cdir = src_dir / ".splitch_kv_cache"
    cdir.mkdir(parents=True, exist_ok=True)
    payload = b"LLAMA-KV-BINARY-BLOB-" * 128
    (cdir / "conv_mig1.kv").write_bytes(payload)
    kv_routes._record_entry_sync(
        cdir, "conv_mig1", "Qwen3-8B", 4096, 128 * 1024 * 1024, kind="conv", prefix_hash="aabbccdd"
    )

    src_app = FastAPI()
    src_app.include_router(kv_routes.build_kv_agent_router(lambda: src_stub))
    dst_app = FastAPI()
    dst_app.include_router(kv_routes.build_kv_agent_router(lambda: dst_stub))
    src_client = TestClient(src_app)
    dst_client = TestClient(dst_app)

    # Export blob
    exp = src_client.get("/kv/entries/conv_mig1/blob")
    assert exp.status_code == 200
    assert exp.content == payload
    assert exp.headers["x-splitch-kv-model"] == "Qwen3-8B"
    assert exp.headers["x-splitch-kv-build"] == "b13581"
    assert exp.headers["x-splitch-kv-context"] == "32768"
    expected_sha = hashlib.sha256(payload).hexdigest()
    assert exp.headers["x-splitch-kv-sha256"] == expected_sha

    # Import with valid headers succeeds
    imp = dst_client.post(
        "/kv/import",
        content=exp.content,
        headers={
            "X-Splitch-KV-Key": "conv_mig1",
            "X-Splitch-KV-Model": exp.headers["x-splitch-kv-model"],
            "X-Splitch-KV-Kind": exp.headers["x-splitch-kv-kind"],
            "X-Splitch-KV-Tokens": exp.headers["x-splitch-kv-tokens"],
            "X-Splitch-KV-Prefix-Hash": exp.headers["x-splitch-kv-prefix-hash"],
            "X-Splitch-KV-Build": exp.headers["x-splitch-kv-build"],
            "X-Splitch-KV-Context": exp.headers["x-splitch-kv-context"],
            "X-Splitch-KV-Sha256": expected_sha,
        },
    )
    assert imp.status_code == 200
    assert imp.json()["ok"] is True
    assert imp.json()["action"] == "import"
    assert (dst_dir / ".splitch_kv_cache" / "conv_mig1.kv").read_bytes() == payload

    # Corrupted SHA-256 rejected with 400
    bad_sha = dst_client.post(
        "/kv/import",
        content=payload,
        headers={
            "X-Splitch-KV-Key": "conv_corrupt",
            "X-Splitch-KV-Model": "Qwen3-8B",
            "X-Splitch-KV-Build": "b13581",
            "X-Splitch-KV-Context": "32768",
            "X-Splitch-KV-Sha256": "0" * 64,
        },
    )
    assert bad_sha.status_code == 400

    # Engine build mismatch fails closed
    bad_build = dst_client.post(
        "/kv/import",
        content=payload,
        headers={
            "X-Splitch-KV-Key": "conv_badbuild",
            "X-Splitch-KV-Model": "Qwen3-8B",
            "X-Splitch-KV-Build": "b99999",
            "X-Splitch-KV-Context": "32768",
            "X-Splitch-KV-Sha256": expected_sha,
        },
    )
    assert bad_build.status_code == 200
    assert bad_build.json()["ok"] is False
    assert "Engine build mismatch" in bad_build.json()["detail"]

    # Context length mismatch fails closed
    bad_ctx = dst_client.post(
        "/kv/import",
        content=payload,
        headers={
            "X-Splitch-KV-Key": "conv_badctx",
            "X-Splitch-KV-Model": "Qwen3-8B",
            "X-Splitch-KV-Build": "b13581",
            "X-Splitch-KV-Context": "65536",
            "X-Splitch-KV-Sha256": expected_sha,
        },
    )
    assert bad_ctx.status_code == 200
    assert bad_ctx.json()["ok"] is False
    assert "Context length mismatch" in bad_ctx.json()["detail"]


def test_router_cross_node_kv_migrate_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SPLITCH_KV_CACHE_DIR", raising=False)
    src_dir = tmp_path / "node_a"
    dst_dir = tmp_path / "node_b"
    src_stub = _AgentMainStub("node-a", src_dir, engine_build="b13581", context_length=32768)
    dst_stub = _AgentMainStub("node-b", dst_dir, engine_build="b13581", context_length=32768)

    cdir = src_dir / ".splitch_kv_cache"
    cdir.mkdir(parents=True, exist_ok=True)
    payload = b"MIGRATED-KV-BYTES-" * 64
    (cdir / "conv_live.kv").write_bytes(payload)
    kv_routes._record_entry_sync(cdir, "conv_live", "Qwen3-8B", 8192, 128 * 1024 * 1024)

    url_a, srv_a, _ = _start_real_kv_agent(src_stub)
    url_b, srv_b, _ = _start_real_kv_agent(dst_stub)
    try:
        cluster = ClusterState(SplitchConfig())
        m = LoadedModel(id="Qwen3-8B", status="loaded")
        cluster.nodes["node-a"] = _make_node(
            "node-a", agent_url=url_a, models=[m], kv_cache_keys=["conv_live"]
        )
        cluster.nodes["node-b"] = _make_node(
            "node-b", agent_url=url_b, models=[m], kv_cache_keys=[]
        )
        app = FastAPI()
        app.include_router(build_kv_router(cluster))
        client = TestClient(app)

        # Successful migration
        res = client.post(
            "/api/kv/migrate",
            json={
                "source_node_id": "node-a",
                "target_node_id": "node-b",
                "key": "conv_live",
                "model": "Qwen3-8B",
            },
        )
        assert res.status_code == 200
        body = res.json()
        assert body["ok"] is True
        assert body["size_bytes"] == len(payload)
        assert body["n_tokens"] == 8192
        assert (dst_dir / ".splitch_kv_cache" / "conv_live.kv").read_bytes() == payload
        assert "conv_live" in cluster.nodes["node-b"].telemetry.kv_cache_keys

        # Build mismatch fails closed before transfer
        cluster.nodes["node-b"].telemetry.engine_build = "b14000"
        res_mm = client.post(
            "/api/kv/migrate",
            json={
                "source_node_id": "node-a",
                "target_node_id": "node-b",
                "key": "conv_live",
                "model": "Qwen3-8B",
            },
        )
        assert res_mm.status_code == 200
        assert res_mm.json()["ok"] is False
        assert "Engine build mismatch" in res_mm.json()["detail"]

        # Model unavailable on target fails closed
        cluster.nodes["node-b"].telemetry.engine_build = "b13581"
        res_nomodel = client.post(
            "/api/kv/migrate",
            json={
                "source_node_id": "node-a",
                "target_node_id": "node-b",
                "key": "conv_live",
                "model": "NonExistent-70B",
            },
        )
        assert res_nomodel.status_code == 200
        assert res_nomodel.json()["ok"] is False
        assert "not available on target node" in res_nomodel.json()["detail"]
    finally:
        srv_a.should_exit = True
        srv_b.should_exit = True


def test_multi_slot_kv_scheduling_reuses_warm_slots_and_evicts_lru() -> None:
    cluster = ClusterState(SplitchConfig())
    node = _make_node(
        "pc",
        agent_url="http://127.0.0.1:1",
        models=[LoadedModel(id="Qwen3-8B", status="loaded")],
        kv_slots_total=3,
    )

    # First 3 distinct conversations allocate slots 0, 1, 2 with zero eviction
    s0, ev0 = _select_kv_slot(cluster, node, "c0", "Qwen3-8B")
    s1, ev1 = _select_kv_slot(cluster, node, "c1", "Qwen3-8B")
    s2, ev2 = _select_kv_slot(cluster, node, "c2", "Qwen3-8B")
    assert (s0, ev0) == (0, None)
    assert (s1, ev1) == (1, None)
    assert (s2, ev2) == (2, None)

    # Repeating c0 reuses slot 0 and refreshes its LRU timestamp
    s0_again, prev0 = _select_kv_slot(cluster, node, "c0", "Qwen3-8B")
    assert s0_again == 0
    assert prev0 == ("c0", "Qwen3-8B")

    # 4th conversation evicts LRU slot (slot 1, which held c1)
    s_new, ev_new = _select_kv_slot(cluster, node, "c3", "Qwen3-8B")
    assert s_new == 1
    assert ev_new == ("c1", "Qwen3-8B")


def test_agent_kv_blob_export_missing_and_traversal_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SPLITCH_KV_CACHE_DIR", raising=False)
    stub = _AgentMainStub("src", tmp_path, engine_build="b13581", context_length=32768)
    app = FastAPI()
    app.include_router(kv_routes.build_kv_agent_router(lambda: stub))
    client = TestClient(app)

    r_missing = client.get("/kv/entries/conv_does_not_exist/blob")
    assert r_missing.status_code == 404

    for bad_key in ("..secret", ".hidden", "foo..bar", "%2e%2e"):
        r_bad = client.get(f"/kv/entries/{bad_key}/blob")
        assert r_bad.status_code == 400


def test_agent_kv_import_empty_oversized_traversal_and_header_fallbacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SPLITCH_KV_CACHE_DIR", raising=False)
    stub = _AgentMainStub("dst", tmp_path, engine_build="b13581", context_length=32768)
    app = FastAPI()
    app.include_router(kv_routes.build_kv_agent_router(lambda: stub))
    client = TestClient(app)

    # Empty body rejected with 400
    r_empty = client.post(
        "/kv/import",
        content=b"",
        headers={"X-Splitch-KV-Key": "conv_empty"},
    )
    assert r_empty.status_code == 400

    # Path-traversal or missing X-Splitch-KV-Key rejected with 400
    for bad_key in ("../etc/passwd", ".hidden", "a..b", ""):
        r_trav = client.post(
            "/kv/import",
            content=b"KV-BYTES",
            headers={"X-Splitch-KV-Key": bad_key},
        )
        assert r_trav.status_code == 400

    # Budget clamps minimum to 64 MiB even when SPLITCH_KV_BUDGET_BYTES is smaller;
    # payload exceeding 64 MiB is rejected with 413.
    monkeypatch.setenv("SPLITCH_KV_BUDGET_BYTES", "1024")
    assert kv_routes.kv_budget_bytes() == 64 * 1024 * 1024
    oversized = b"\x00" * (64 * 1024 * 1024 + 1)
    r_over = client.post(
        "/kv/import",
        content=oversized,
        headers={"X-Splitch-KV-Key": "conv_huge"},
    )
    assert r_over.status_code == 413
    assert not (tmp_path / ".splitch_kv_cache" / "conv_huge.kv").exists()

    # Invalid kind/tokens headers fall back safely when required metadata (model/build/ctx/SHA) is valid
    payload = b"VALID-KV-PAYLOAD-" * 16
    sha = hashlib.sha256(payload).hexdigest()
    r_bad_ctx = client.post(
        "/kv/import",
        content=payload,
        headers={
            "X-Splitch-KV-Key": "conv_badctx_hdr",
            "X-Splitch-KV-Model": "Qwen3-8B",
            "X-Splitch-KV-Build": "b13581",
            "X-Splitch-KV-Context": "bad-ctx",
            "X-Splitch-KV-Sha256": sha,
        },
    )
    assert r_bad_ctx.status_code == 200
    assert r_bad_ctx.json()["ok"] is False

    r_fallback = client.post(
        "/kv/import",
        content=payload,
        headers={
            "X-Splitch-KV-Key": "conv_fallback",
            "X-Splitch-KV-Model": "Qwen3-8B",
            "X-Splitch-KV-Build": "b13581",
            "X-Splitch-KV-Context": "32768",
            "X-Splitch-KV-Kind": "not-a-valid-kind",
            "X-Splitch-KV-Tokens": "not-an-int",
            "X-Splitch-KV-Sha256": sha,
        },
    )
    assert r_fallback.status_code == 200
    body = r_fallback.json()
    assert body["ok"] is True
    assert body["n_tokens"] == 0
    assert (tmp_path / ".splitch_kv_cache" / "conv_fallback.kv").read_bytes() == payload


def test_router_kv_migrate_edge_cases_and_target_key_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SPLITCH_KV_CACHE_DIR", raising=False)
    src_dir = tmp_path / "node_a"
    dst_dir = tmp_path / "node_b"
    src_stub = _AgentMainStub("node-a", src_dir, engine_build="b13581", context_length=32768)
    dst_stub = _AgentMainStub("node-b", dst_dir, engine_build="b13581", context_length=32768)

    cdir = src_dir / ".splitch_kv_cache"
    cdir.mkdir(parents=True, exist_ok=True)
    payload = b"MIGRATE-EDGE-BYTES-" * 32
    (cdir / "conv_src.kv").write_bytes(payload)
    kv_routes._record_entry_sync(cdir, "conv_src", "Qwen3-8B", 1024, 128 * 1024 * 1024)

    url_a, srv_a, _ = _start_real_kv_agent(src_stub)
    url_b, srv_b, _ = _start_real_kv_agent(dst_stub)
    try:
        cluster = ClusterState(SplitchConfig())
        m = LoadedModel(id="Qwen3-8B", status="loaded")
        cluster.nodes["node-a"] = _make_node(
            "node-a", agent_url=url_a, models=[m], kv_cache_keys=["conv_src"]
        )
        cluster.nodes["node-b"] = _make_node(
            "node-b", agent_url=url_b, models=[m], kv_cache_keys=[]
        )
        app = FastAPI()
        app.include_router(build_kv_router(cluster))
        client = TestClient(app)

        # 1. source_node_id == target_node_id -> ok=False
        r_same = client.post(
            "/api/kv/migrate",
            json={
                "source_node_id": "node-a",
                "target_node_id": "node-a",
                "key": "conv_src",
                "model": "Qwen3-8B",
            },
        )
        assert r_same.status_code == 200
        assert r_same.json()["ok"] is False
        assert "must be different" in r_same.json()["detail"]

        # 2. Unknown node -> 404; offline target -> 503
        r_unknown = client.post(
            "/api/kv/migrate",
            json={"source_node_id": "node-a", "target_node_id": "ghost", "key": "conv_src"},
        )
        assert r_unknown.status_code == 404

        cluster.nodes["node-b"].online = False
        r_off = client.post(
            "/api/kv/migrate",
            json={"source_node_id": "node-a", "target_node_id": "node-b", "key": "conv_src"},
        )
        assert r_off.status_code == 503
        cluster.nodes["node-b"].online = True

        # 3. Non-llama engine on target -> ok=False
        cluster.nodes["node-b"].telemetry.engine = "mlx"
        r_nonllama = client.post(
            "/api/kv/migrate",
            json={"source_node_id": "node-a", "target_node_id": "node-b", "key": "conv_src"},
        )
        assert r_nonllama.status_code == 200
        assert r_nonllama.json()["ok"] is False
        assert "llama-server" in r_nonllama.json()["detail"]
        cluster.nodes["node-b"].telemetry.engine = "llama-server"

        # 4. Context length mismatch -> ok=False
        cluster.nodes["node-b"].telemetry.context_length = 16384
        r_ctx = client.post(
            "/api/kv/migrate",
            json={"source_node_id": "node-a", "target_node_id": "node-b", "key": "conv_src"},
        )
        assert r_ctx.status_code == 200
        assert r_ctx.json()["ok"] is False
        assert "Context length mismatch" in r_ctx.json()["detail"]
        cluster.nodes["node-b"].telemetry.context_length = 32768

        # 5. Missing key on source -> ok=False (HTTP 404 from source agent)
        r_miss = client.post(
            "/api/kv/migrate",
            json={"source_node_id": "node-a", "target_node_id": "node-b", "key": "conv_missing"},
        )
        assert r_miss.status_code == 200
        assert r_miss.json()["ok"] is False
        assert "Source export failed" in r_miss.json()["detail"]

        # 6. Traversal target_key rejected by target agent -> ok=False
        r_bad_tkey = client.post(
            "/api/kv/migrate",
            json={
                "source_node_id": "node-a",
                "target_node_id": "node-b",
                "key": "conv_src",
                "target_key": "../evil",
            },
        )
        assert r_bad_tkey.status_code == 200
        assert r_bad_tkey.json()["ok"] is False
        assert "Target import failed" in r_bad_tkey.json()["detail"]

        # 7. Custom target_key rename succeeds and updates target telemetry with renamed key
        r_rename = client.post(
            "/api/kv/migrate",
            json={
                "source_node_id": "node-a",
                "target_node_id": "node-b",
                "key": "conv_src",
                "target_key": "conv_renamed",
                "model": "Qwen3-8B",
            },
        )
        assert r_rename.status_code == 200
        body = r_rename.json()
        assert body["ok"] is True
        assert body["key"] == "conv_src"
        assert body["target_key"] == "conv_renamed"
        assert (dst_dir / ".splitch_kv_cache" / "conv_renamed.kv").read_bytes() == payload
        assert not (dst_dir / ".splitch_kv_cache" / "conv_src.kv").exists()
        assert "conv_renamed" in cluster.nodes["node-b"].telemetry.kv_cache_keys
        assert "conv_src" not in cluster.nodes["node-b"].telemetry.kv_cache_keys
    finally:
        srv_a.should_exit = True
        srv_b.should_exit = True


def test_select_kv_slot_shrink_and_single_slot_eviction() -> None:
    cluster = ClusterState(SplitchConfig())
    models = [LoadedModel(id="Qwen3-8B", status="loaded")]

    # Part A: kv_slots_total shrinks from 4 -> 2
    node_shrink = _make_node("pc", agent_url="http://127.0.0.1:1", models=models, kv_slots_total=4)
    for i in range(4):
        sid, ev = _select_kv_slot(cluster, node_shrink, f"c{i}", "Qwen3-8B")
        assert (sid, ev) == (i, None)

    # Refresh c0 so c1 is LRU among slots < 2
    assert _select_kv_slot(cluster, node_shrink, "c0", "Qwen3-8B")[0] == 0

    node_shrink.telemetry.kv_slots_total = 2
    # c2 was previously on slot 2 (>= new limit 2), so it must be scheduled into < 2 (evicting LRU slot 1)
    sid_c2, ev_c2 = _select_kv_slot(cluster, node_shrink, "c2", "Qwen3-8B")
    assert sid_c2 == 1
    assert ev_c2 == ("c1", "Qwen3-8B")

    # c4 also stays bounded in [0, 1] and evicts c0 (now older than c2)
    sid_c4, ev_c4 = _select_kv_slot(cluster, node_shrink, "c4", "Qwen3-8B")
    assert sid_c4 == 0
    assert ev_c4 == ("c0", "Qwen3-8B")

    # Part B: kv_slots_total == 1 (classic single-slot eviction)
    node_single = _make_node(
        "mac", agent_url="http://127.0.0.1:1", models=models, kv_slots_total=1
    )
    assert _select_kv_slot(cluster, node_single, "s0", "Qwen3-8B") == (0, None)
    assert _select_kv_slot(cluster, node_single, "s1", "Qwen3-8B") == (0, ("s0", "Qwen3-8B"))
    assert _select_kv_slot(cluster, node_single, "s1", "Qwen3-8B") == (0, ("s1", "Qwen3-8B"))
    assert _select_kv_slot(cluster, node_single, "s2", "Qwen3-8B") == (0, ("s1", "Qwen3-8B"))


@pytest.mark.asyncio
async def test_agent_state_poll_once_populates_kv_slots_and_engine_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx

    from backend.agent import main as agent_main

    monkeypatch.setenv("SPLITCH_KV_SLOTS", "4")
    monkeypatch.setenv("SPLITCH_ENGINE_BUILD", "b13581-test")
    monkeypatch.setenv("SPLITCH_KV_CACHE_DIR", str(tmp_path / "kv"))
    st = agent_main.AgentState()
    async with httpx.AsyncClient(timeout=httpx.Timeout(1.0, connect=0.5)) as client:
        st.client = client
        await st.poll_once()
    assert st.snapshot is not None
    assert st.snapshot.kv_slots_total == 4
    assert st.snapshot.engine_build == "b13581-test"
