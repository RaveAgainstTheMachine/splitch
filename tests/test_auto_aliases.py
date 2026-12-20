"""Tests for capability-based multi-node auto-alias scoring, APIs, and auto routing."""

from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.router.auto_aliases import recompute_auto_aliases, score_candidate
from backend.router.chat_api import ChatStore, build_chat_router
from backend.router.config import NodeConfig, SplitchConfig
from backend.router.models_api import build_models_router
from backend.router.policy import _select_auto_alias, resolve_route
from backend.router.telemetry import ClusterState
from backend.shared.model_capabilities import (
    infer_model_capabilities,
    parse_param_billions,
    parse_quant_score,
)
from backend.shared.models import (
    AliasConfig,
    ChatMessageRecord,
    ControlState,
    LoadedModel,
    NodeStatus,
    NodeTelemetry,
)


def _make_node(
    node_id: str,
    *,
    role: str = "gpu",
    vram_total_mb: float = 24576.0,
    models: list[LoadedModel] | None = None,
    online: bool = True,
) -> NodeStatus:
    return NodeStatus(
        node_id=node_id,
        display_name=node_id.upper(),
        role=role,  # type: ignore[arg-type]
        agent_url=f"http://{node_id}:9001",
        engine_url=f"http://{node_id}:8080",
        online=online,
        latency_ms=5.0,
        telemetry=NodeTelemetry(
            node_id=node_id,
            platform="linux" if role == "gpu" else "darwin",
            timestamp=1700000000.0,
            vram_total_mb=vram_total_mb,
            vram_used_mb=4096.0,
            models=models or [],
        ),
    )


def test_param_and_quant_parsers() -> None:
    assert parse_param_billions("Qwen3-Coder-30B-A3B-Q4_K_M.gguf") == 30.0
    assert parse_param_billions("Mixtral-8x7B-Instruct-v0.1-Q5_K_M") == 56.0
    assert parse_param_billions("Qwen2.5-VL-7B-Instruct-Q8_0.gguf") == 7.0
    assert parse_param_billions("nomic-embed-text-v1.5.Q8_0.gguf") is None

    assert parse_quant_score("model-BF16.gguf") == 1.0
    assert parse_quant_score("model-Q8_0.gguf") == 0.95
    assert parse_quant_score("model-Q4_K_M.gguf") == 0.75
    assert parse_quant_score("model-Q2_K.gguf") == 0.35


def test_recompute_auto_aliases_multi_node_scoring_and_fallbacks() -> None:
    pc = _make_node(
        "pc",
        role="gpu",
        vram_total_mb=24576.0,
        models=[
            LoadedModel(
                id="Qwen3-Coder-30B-A3B-Q4_K_M",
                status="loaded",
                capabilities=["coder", "moe"],
            ),
            LoadedModel(
                id="Qwen2.5-VL-7B-Q4_K_M",
                status="unloaded",
                capabilities=["vision"],
            ),
            LoadedModel(
                id="DeepSeek-R1-Distill-Qwen-14B-Q6_K",
                status="loaded",
                capabilities=["reasoning"],
            ),
            LoadedModel(
                id="nomic-embed-text-v1.5-Q8_0",
                status="loaded",
                capabilities=["embed"],
            ),
        ],
    )
    mac = _make_node(
        "mac",
        role="unified",
        vram_total_mb=65536.0,
        models=[
            LoadedModel(
                id="Qwen3-32B-Instruct-4bit",
                status="loaded",
                capabilities=[],
            ),
            LoadedModel(
                id="Qwen3-8B-4bit",
                status="loaded",
                capabilities=[],
            ),
            LoadedModel(
                id="Qwen2.5-VL-32B-4bit",
                status="unloaded",
                capabilities=["vision"],
            ),
            LoadedModel(
                id="Qwen3-Coder-14B-4bit",
                status="unloaded",
                capabilities=["coder"],
            ),
        ],
    )
    nodes = {"pc": pc, "mac": mac}
    aliases: dict[str, AliasConfig] = {}

    changed, updated = recompute_auto_aliases(nodes, aliases)
    assert changed is True
    assert set(updated) == {"fast", "heavy", "coder", "vision", "reasoning", "embed"}

    assert aliases["coder"].primary_node == "pc"
    assert aliases["coder"].primary_model == "Qwen3-Coder-30B-A3B-Q4_K_M"
    assert aliases["coder"].fallback_node == "mac"
    assert aliases["coder"].fallback_model == "Qwen3-Coder-14B-4bit"
    assert aliases["coder"].managed_by == "auto"

    assert aliases["vision"].primary_node == "mac"
    assert aliases["vision"].primary_model == "Qwen2.5-VL-32B-4bit"
    assert aliases["vision"].fallback_node == "pc"
    assert aliases["vision"].fallback_model == "Qwen2.5-VL-7B-Q4_K_M"

    assert aliases["reasoning"].primary_node == "pc"
    assert aliases["reasoning"].primary_model == "DeepSeek-R1-Distill-Qwen-14B-Q6_K"

    assert aliases["embed"].primary_node == "pc"
    assert aliases["embed"].primary_model == "nomic-embed-text-v1.5-Q8_0"

    assert aliases["fast"].primary_model in {"Qwen3-8B-4bit", "Qwen3-Coder-30B-A3B-Q4_K_M"}
    assert aliases["heavy"].primary_node in {"pc", "mac"}


def test_recompute_respects_manual_pins_and_hysteresis() -> None:
    pc = _make_node(
        "pc",
        models=[
            LoadedModel(id="Qwen3-8B-Q4_K_M", status="loaded", capabilities=[]),
            LoadedModel(id="Qwen3-7B-Q4_K_M", status="loaded", capabilities=[]),
        ],
    )
    aliases: dict[str, AliasConfig] = {
        "fast": AliasConfig(
            alias="fast",
            task_kind="chat",
            primary_node="pc",
            primary_model="custom-pinned-model",
            managed_by="manual",
        )
    }
    changed, updated = recompute_auto_aliases({"pc": pc}, aliases)
    assert changed is True
    assert "fast" not in updated
    assert aliases["fast"].primary_model == "custom-pinned-model"
    assert aliases["fast"].managed_by == "manual"

    # Hysteresis: when existing auto primary is within 5.0 points of new leader, keep it.
    s_7b = score_candidate("heavy", pc, pc.telemetry.models[1])  # type: ignore[union-attr]
    s_8b = score_candidate("heavy", pc, pc.telemetry.models[0])  # type: ignore[union-attr]
    assert s_7b is not None and s_8b is not None
    assert abs(s_8b[0] - s_7b[0]) < 5.0
    aliases["heavy"] = AliasConfig(
        alias="heavy",
        task_kind="chat",
        primary_node="pc",
        primary_model="Qwen3-7B-Q4_K_M",
        managed_by="auto",
        auto_score=s_7b[0],
        auto_reason=s_7b[1],
    )
    recompute_auto_aliases({"pc": pc}, aliases)
    assert aliases["heavy"].primary_model == "Qwen3-7B-Q4_K_M"


def test_recompute_removes_stale_auto_alias_when_no_candidate() -> None:
    pc = _make_node(
        "pc",
        models=[LoadedModel(id="Qwen3-8B-Q4_K_M", status="loaded", capabilities=[])],
    )
    aliases: dict[str, AliasConfig] = {
        "vision": AliasConfig(
            alias="vision",
            task_kind="vision",
            primary_node="pc",
            primary_model="old-vl-7b",
            managed_by="auto",
        )
    }
    changed, updated = recompute_auto_aliases({"pc": pc}, aliases)
    assert changed is True
    assert "vision" in updated
    assert "vision" not in aliases


def test_select_auto_alias_capability_routing() -> None:
    aliases = {
        "fast": AliasConfig(alias="fast", task_kind="chat", primary_node="pc", primary_model="m-fast"),
        "heavy": AliasConfig(alias="heavy", task_kind="chat", primary_node="pc", primary_model="m-heavy"),
        "coder": AliasConfig(alias="coder", task_kind="code", primary_node="pc", primary_model="m-coder"),
        "vision": AliasConfig(alias="vision", task_kind="vision", primary_node="mac", primary_model="m-vl"),
        "reasoning": AliasConfig(alias="reasoning", task_kind="chat", primary_node="pc", primary_model="m-r1"),
        "embed": AliasConfig(alias="embed", task_kind="embed", primary_node="pc", primary_model="m-embed"),
    }

    assert _select_auto_alias(
        "/v1/chat/completions",
        {"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,abc"}}]}]},
        aliases,
        12000,
    ) == "vision"

    assert _select_auto_alias(
        "/v1/chat/completions",
        {"messages": [{"role": "user", "content": "hi"}], "reasoning_effort": "high"},
        aliases,
        12000,
    ) == "reasoning"

    assert _select_auto_alias(
        "/v1/chat/completions",
        {"messages": [{"role": "user", "content": "fix bug"}], "tools": [{"type": "function"}]},
        aliases,
        12000,
    ) == "coder"

    assert _select_auto_alias(
        "/v1/chat/completions",
        {"messages": [{"role": "user", "content": "x" * 13000}]},
        aliases,
        12000,
    ) == "heavy"

    assert _select_auto_alias(
        "/v1/chat/completions",
        {"messages": [{"role": "user", "content": "hello"}]},
        aliases,
        12000,
    ) == "fast"

    assert _select_auto_alias("/v1/embeddings", {"input": "abc"}, aliases, 12000) == "embed"


def test_alias_recompute_manual_override_and_reset_api(tmp_path: Path) -> None:
    cfg = SplitchConfig(
        nodes=[
            NodeConfig(
                id="pc",
                display_name="PC",
                role="gpu",
                agent_url="http://127.0.0.1:19991",
                engine_url="http://127.0.0.1:19992",
            )
        ]
    )
    cluster = ClusterState(cfg, data_dir=tmp_path)
    app = FastAPI()
    app.include_router(build_models_router(cluster, tmp_path))
    cluster.nodes["pc"].online = True
    cluster.nodes["pc"].telemetry = NodeTelemetry(
        node_id="pc",
        platform="linux",
        timestamp=1700000000.0,
        vram_total_mb=24576.0,
        models=[
            LoadedModel(id="Qwen3-Coder-30B-Q4_K_M", status="loaded", capabilities=["coder"]),
            LoadedModel(id="Qwen2.5-VL-7B-Q4_K_M", status="loaded", capabilities=["vision"]),
        ],
    )

    with TestClient(app) as client:
        r_recompute = client.post("/api/aliases/recompute")
        assert r_recompute.status_code == 200
        body = r_recompute.json()
        assert body["ok"] is True
        assert "vision" in body["updated"]
        assert "coder" in body["updated"]

        # Manual override via PUT flips managed_by to "manual"
        r_put = client.put(
            "/api/aliases/vision",
            json={
                "alias": "vision",
                "task_kind": "vision",
                "primary_node": "pc",
                "primary_model": "manual-vl-override",
                "managed_by": "auto",
            },
        )
        assert r_put.status_code == 200
        assert r_put.json()["managed_by"] == "manual"
        assert r_put.json()["primary_model"] == "manual-vl-override"

        # Recompute must NOT overwrite manual alias
        r_recompute2 = client.post("/api/aliases/recompute")
        assert r_recompute2.status_code == 200
        assert cluster.aliases["vision"].primary_model == "manual-vl-override"
        assert cluster.aliases["vision"].managed_by == "manual"

        # Reset restores auto-management
        r_reset = client.post("/api/aliases/vision/reset")
        assert r_reset.status_code == 200
        reset_data = r_reset.json()
        assert reset_data["ok"] is True
        assert reset_data["removed"] is False
        assert reset_data["config"]["managed_by"] == "auto"
        assert reset_data["config"]["primary_model"] == "Qwen2.5-VL-7B-Q4_K_M"

    # Also verify ClusterState.sync_auto_aliases works asynchronously
    asyncio.run(cluster.sync_auto_aliases(force=True))
    assert "coder" in cluster.aliases


def test_offline_nodes_sidecars_and_embed_exclusion() -> None:
    offline_giant = _make_node(
        "offline-big",
        online=False,
        vram_total_mb=196608.0,
        models=[
            LoadedModel(id="Qwen3-Coder-72B-BF16", status="loaded", capabilities=["coder"]),
            LoadedModel(id="Qwen2.5-VL-72B-BF16", status="loaded", capabilities=["vision"]),
            LoadedModel(id="DeepSeek-R1-70B-BF16", status="loaded", capabilities=["reasoning"]),
        ],
    )
    online_small = _make_node(
        "online-pc",
        online=True,
        vram_total_mb=24576.0,
        models=[
            # Sidecars must be skipped even when loaded with explicit vision capability
            LoadedModel(id="mmproj-Qwen2.5-VL-7B-F16", status="loaded", capabilities=["vision"]),
            LoadedModel(id="Qwen2.5-VL-7B-imatrix", status="loaded", capabilities=["vision"]),
            # Embed model must never win chat/coder/heavy/fast even with large size/quant
            LoadedModel(id="bge-large-70B-Q8_0", status="loaded", capabilities=["embed"]),
            LoadedModel(id="Qwen3-8B-Q4_K_M", status="loaded", capabilities=[]),
        ],
    )

    assert score_candidate("vision", offline_giant, offline_giant.telemetry.models[1]) is None  # type: ignore[union-attr]
    assert score_candidate("vision", online_small, online_small.telemetry.models[0]) is None  # type: ignore[union-attr]
    assert score_candidate("vision", online_small, online_small.telemetry.models[1]) is None  # type: ignore[union-attr]
    assert score_candidate("heavy", online_small, online_small.telemetry.models[2]) is None  # type: ignore[union-attr]

    aliases: dict[str, AliasConfig] = {}
    changed, updated = recompute_auto_aliases(
        {"offline-big": offline_giant, "online-pc": online_small},
        aliases,
    )
    assert changed is True
    assert "vision" not in aliases
    assert "coder" not in aliases
    assert "reasoning" not in aliases
    assert aliases["embed"].primary_node == "online-pc"
    assert aliases["embed"].primary_model == "bge-large-70B-Q8_0"
    assert aliases["fast"].primary_model == "Qwen3-8B-Q4_K_M"
    assert aliases["heavy"].primary_model == "Qwen3-8B-Q4_K_M"
    assert aliases["fast"].fallback_node is None
    assert aliases["fast"].fallback_model is None
    assert set(updated) == {"fast", "heavy", "embed"}


def test_hysteresis_switches_when_margin_exceeded_and_inventory_sig_caches(tmp_path: Path) -> None:
    cfg = SplitchConfig(
        nodes=[
            NodeConfig(
                id="pc",
                display_name="PC",
                role="gpu",
                agent_url="http://127.0.0.1:19991",
                engine_url="http://127.0.0.1:19992",
            )
        ]
    )
    cluster = ClusterState(cfg, data_dir=tmp_path)
    cluster.nodes["pc"].online = True
    cluster.nodes["pc"].telemetry = NodeTelemetry(
        node_id="pc",
        platform="linux",
        timestamp=1700000000.0,
        vram_total_mb=49152.0,
        models=[
            LoadedModel(id="Qwen3-7B-Q4_K_M", status="unloaded", capabilities=[]),
            LoadedModel(id="Qwen3-70B-BF16", status="loaded", capabilities=["reasoning"]),
        ],
    )
    # Seed auto `heavy` with the weak 7B model; 70B loaded beats it by > HYSTERESIS_MARGIN (5.0).
    s_7b = score_candidate("heavy", cluster.nodes["pc"], cluster.nodes["pc"].telemetry.models[0])
    assert s_7b is not None
    cluster.aliases["heavy"] = AliasConfig(
        alias="heavy",
        task_kind="chat",
        primary_node="pc",
        primary_model="Qwen3-7B-Q4_K_M",
        managed_by="auto",
        auto_score=s_7b[0],
        auto_reason=s_7b[1],
    )

    updated = asyncio.run(cluster.sync_auto_aliases(force=False))
    assert "heavy" in updated
    assert cluster.aliases["heavy"].primary_model == "Qwen3-70B-BF16"

    # Unchanged inventory signature returns [] when force=False
    assert asyncio.run(cluster.sync_auto_aliases(force=False)) == []


def test_alias_api_invalid_names_and_custom_reset(tmp_path: Path) -> None:
    cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
    app = FastAPI()
    app.include_router(build_models_router(cluster, tmp_path))

    with TestClient(app) as client:
        for bad_name in ("InvalidUpper", "-leading-dash", "bad.dot", "a" * 33):
            r_put = client.put(
                f"/api/aliases/{bad_name}",
                json={
                    "alias": bad_name,
                    "task_kind": "chat",
                    "primary_node": "pc",
                    "primary_model": "qwen3-8b",
                },
            )
            assert r_put.status_code == 400, f"expected 400 for PUT {bad_name}"

            r_reset = client.post(f"/api/aliases/{bad_name}/reset")
            assert r_reset.status_code == 400, f"expected 400 for POST reset {bad_name}"

        # Resetting a non-canonical custom manual alias removes it completely
        r_custom = client.put(
            "/api/aliases/my-custom",
            json={
                "alias": "my-custom",
                "task_kind": "chat",
                "primary_node": "pc",
                "primary_model": "qwen3-8b",
            },
        )
        assert r_custom.status_code == 200
        r_reset_custom = client.post("/api/aliases/my-custom/reset")
        assert r_reset_custom.status_code == 200
        body = r_reset_custom.json()
        assert body["ok"] is True
        assert body["removed"] is True
        assert body["config"] is None
        assert "my-custom" not in cluster.aliases


def test_policy_and_sticky_routing_image_part_types(tmp_path: Path) -> None:
    aliases = {
        "fast": AliasConfig(alias="fast", task_kind="chat", primary_node="pc", primary_model="m-fast"),
        "heavy": AliasConfig(alias="heavy", task_kind="chat", primary_node="pc", primary_model="m-heavy"),
        "vision": AliasConfig(alias="vision", task_kind="vision", primary_node="mac", primary_model="m-vl"),
    }
    pc = _make_node(
        "pc",
        role="gpu",
        models=[
            LoadedModel(id="m-fast", status="loaded"),
            LoadedModel(id="m-heavy", status="loaded"),
        ],
    )
    assert pc.telemetry is not None
    pc.telemetry.engine_healthy = True
    mac = _make_node(
        "mac",
        role="unified",
        models=[LoadedModel(id="m-vl", status="loaded", capabilities=["vision"])],
    )
    assert mac.telemetry is not None
    mac.telemetry.engine_healthy = True
    nodes = {"pc": pc, "mac": mac}

    # Policy-level routing for all 3 multimodal part types: image_url, image, input_image
    for part_type in ("image_url", "image", "input_image"):
        body = {
            "messages": [{"role": "user", "content": [{"type": part_type, "data": "abc"}]}],
            "reasoning_effort": "high",
            "tools": [{"type": "function"}],
        }
        assert _select_auto_alias("/v1/chat/completions", body, aliases, 12000) == "vision"
        decision, reasons = resolve_route(
            endpoint="/v1/chat/completions",
            requested_model="auto",
            body=body,
            nodes=nodes,
            aliases=aliases,
            control=ControlState(),
            guards=SplitchConfig().guards,
        )
        assert decision is not None, reasons
        assert decision.node.node_id == "mac"
        assert decision.target_model == "m-vl"

    # End-to-end sticky routing check: prior turn used `heavy`, current turn attaches an image -> MUST route to `vision`
    hits: dict[str, list[str]] = {"pc": [], "mac": []}

    def _make_handler(node_key: str) -> type[BaseHTTPRequestHandler]:
        class _H(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length)
                req_json = json.loads(raw.decode("utf-8"))
                hits[node_key].append(str(req_json.get("model")))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                chunk = {
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"content": f"seen-by-{node_key}"},
                            "finish_reason": "stop",
                        }
                    ]
                }
                self.wfile.write(f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode())

            def log_message(self, format: str, *args: object) -> None:
                return

        return _H

    pc_srv = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler("pc"))
    mac_srv = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler("mac"))
    t1 = threading.Thread(target=pc_srv.serve_forever, daemon=True)
    t2 = threading.Thread(target=mac_srv.serve_forever, daemon=True)
    t1.start()
    t2.start()
    try:
        cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
        cluster._proxy_client = httpx.AsyncClient()
        cluster.nodes["pc"] = NodeStatus(
            node_id="pc",
            display_name="PC",
            role="gpu",
            agent_url="http://127.0.0.1:18090",
            engine_url=f"http://{pc_srv.server_address[0]}:{pc_srv.server_address[1]}",
            online=True,
            telemetry=NodeTelemetry(
                node_id="pc",
                role="gpu",
                platform="linux",
                timestamp=1.0,
                engine="llama-server",
                engine_healthy=True,
                models=[LoadedModel(id="m-heavy", status="loaded")],
            ),
        )
        cluster.nodes["mac"] = NodeStatus(
            node_id="mac",
            display_name="Mac",
            role="unified",
            agent_url="http://127.0.0.1:18091",
            engine_url=f"http://{mac_srv.server_address[0]}:{mac_srv.server_address[1]}",
            online=True,
            telemetry=NodeTelemetry(
                node_id="mac",
                role="unified",
                platform="darwin",
                timestamp=1.0,
                engine="mlx-lm",
                engine_healthy=True,
                models=[LoadedModel(id="m-vl", status="loaded", capabilities=["vision"])],
            ),
        )
        cluster.aliases = dict(aliases)

        app = FastAPI()
        app.include_router(build_chat_router(cluster, tmp_path, tmp_path / "skills"))
        with TestClient(app) as tc:
            conv = tc.post("/api/chat/conversations", json={"model": "auto"}).json()
            store = ChatStore(tmp_path / "chats.db")
            store.add_message(
                ChatMessageRecord(
                    id="prev-heavy",
                    conversation_id=conv["id"],
                    role="assistant",
                    content="Prior heavy turn.",
                    meta={"resolved_model": "m-heavy", "resolved_alias": "heavy"},
                    created_at=100.0,
                )
            )
            res = tc.post(
                f"/api/chat/conversations/{conv['id']}/send",
                json={
                    "content": "What is in this screenshot?",
                    "images": ["data:image/png;base64,iVBORw0KGgo="],
                },
            )
            assert res.status_code == 200
            assert "seen-by-mac" in res.text
            assert hits["mac"] == ["m-vl"]
            assert hits["pc"] == []
    finally:
        asyncio.run(cluster._proxy_client.aclose())
        pc_srv.shutdown()
        mac_srv.shutdown()
        pc_srv.server_close()
        mac_srv.server_close()
        t1.join(timeout=2.0)
        t2.join(timeout=2.0)


def test_image_gen_capabilities_and_encoder_not_coder() -> None:
    assert infer_model_capabilities("flux1-schnell-Q4_K_S.gguf") == ["image-gen"]
    assert infer_model_capabilities("z-image-turbo-Q4_K_M.gguf") == ["image-gen"]
    t5_caps = infer_model_capabilities("t5-v1_1-xxl-encoder-Q4_K_M.gguf")
    assert "component" in t5_caps
    assert "coder" not in t5_caps

    # Image-gen models must never be selected for LLM auto-aliases
    pc = _make_node(
        "pc",
        models=[
            LoadedModel(id="flux1-schnell-Q4_K_S", status="loaded", capabilities=["image-gen"]),
            LoadedModel(id="z-image-turbo-Q4_K_M", status="loaded", capabilities=["image-gen"]),
        ],
    )
    aliases: dict[str, AliasConfig] = {}
    changed, updated = recompute_auto_aliases({"pc": pc}, aliases)
    assert changed is False
    assert updated == []
    assert aliases == {}


def test_inventory_merges_telemetry_models_when_agent_files_unreachable(tmp_path: Path) -> None:
    cfg = SplitchConfig(
        nodes=[
            NodeConfig(
                id="mac",
                display_name="Mac",
                role="unified",
                agent_url="http://127.0.0.1:19999",
                engine_url="http://127.0.0.1:19998",
            )
        ]
    )
    cluster = ClusterState(cfg, data_dir=tmp_path)
    app = FastAPI()
    app.include_router(build_models_router(cluster, tmp_path))
    cluster.nodes["mac"].online = True
    cluster.nodes["mac"].telemetry = NodeTelemetry(
        node_id="mac",
        platform="darwin",
        timestamp=1700000000.0,
        engine="mlx-lm",
        vram_total_mb=65536.0,
        models=[
            LoadedModel(id="mlx-community/Qwen3-8B-4bit", status="loaded", capabilities=[]),
            LoadedModel(id="mlx-community/Qwen2.5-VL-7B-4bit", status="unloaded", capabilities=["vision"]),
        ],
    )

    with TestClient(app) as client:
        r = client.get("/api/models/inventory")
        assert r.status_code == 200
        data = r.json()
        assert len(data) == 1
        assert data[0]["node_id"] == "mac"
        filenames = [f["filename"] for f in data[0]["files"]]
        assert "mlx-community/Qwen3-8B-4bit" in filenames
        assert "mlx-community/Qwen2.5-VL-7B-4bit" in filenames


def test_empirical_tracestore_throughput_and_unified_parity(tmp_path: Path) -> None:
    import time

    from backend.router.config import GuardConfig
    from backend.router.policy import resolve_route
    from backend.router.trace_store import TraceStore
    from backend.shared.models import ControlState, TraceEntry

    store = TraceStore(tmp_path / "traces.db")
    now = time.time()

    async def _seed() -> dict[tuple[str, str], dict[str, float]]:
        for i in range(4):
            await store.append_trace(
                TraceEntry(
                    id=f"fast-a-{i}",
                    timestamp=now - i,
                    requested_model="auto",
                    resolved_node="mac",
                    resolved_model="model-a",
                    endpoint="/v1/chat/completions",
                    status_code=200,
                    duration_ms=400.0,
                    ttft_ms=120.0,
                    tokens_per_sec=95.0,
                )
            )
            await store.append_trace(
                TraceEntry(
                    id=f"slow-b-{i}",
                    timestamp=now - i,
                    requested_model="auto",
                    resolved_node="pc",
                    resolved_model="model-b",
                    endpoint="/v1/chat/completions",
                    status_code=200,
                    duration_ms=1200.0,
                    ttft_ms=650.0,
                    tokens_per_sec=18.0,
                )
            )
        return await store.node_model_stats(3600.0)

    stats = asyncio.run(_seed())
    assert stats[("mac", "model-a")]["median_tps"] == 95.0
    assert stats[("pc", "model-b")]["median_tps"] == 18.0

    mac = _make_node(
        "mac",
        role="unified",
        vram_total_mb=0.0,
        models=[LoadedModel(id="model-a", status="loaded", params_b=8.0, capabilities=[])],
    )
    mac.telemetry.ram_total_mb = 65536.0  # type: ignore[union-attr]
    pc = _make_node(
        "pc",
        role="gpu",
        vram_total_mb=24576.0,
        models=[
            LoadedModel(id="model-b", status="loaded", params_b=8.0, capabilities=[]),
            LoadedModel(id="sidecar-mmproj", status="loaded", is_component=True, model_kind="component"),
            LoadedModel(id="opaque-flux", status="loaded", model_kind="image-gen", capabilities=["image-gen"]),
        ],
    )
    aliases: dict[str, AliasConfig] = {}
    recompute_auto_aliases({"mac": mac, "pc": pc}, aliases, perf_stats=stats)
    assert aliases["fast"].primary_node == "mac"
    assert aliases["fast"].primary_model == "model-a"
    assert "95tok/s" in (aliases["fast"].auto_reason or "")
    assert "sidecar-mmproj" not in {a.primary_model for a in aliases.values()}
    assert "opaque-flux" not in {a.primary_model for a in aliases.values()}

    # Fallback #4 safety: must skip component & image-gen models even if loaded first
    pc.telemetry.engine_healthy = True  # type: ignore[union-attr]
    pc.telemetry.vram_free_mb = 20480.0  # type: ignore[union-attr]
    pc.telemetry.storage_mounted = True  # type: ignore[union-attr]
    pc.telemetry.models = [  # type: ignore[union-attr]
        LoadedModel(id="sidecar-mmproj", status="loaded", is_component=True, model_kind="component"),
        LoadedModel(id="opaque-flux", status="loaded", model_kind="image-gen", capabilities=["image-gen"]),
        LoadedModel(id="real-chat-llm", status="unloaded", model_kind="llm", capabilities=[]),
    ]
    decision, _ = resolve_route(
        endpoint="/v1/chat/completions",
        requested_model="auto",
        body={"messages": [{"role": "user", "content": "hi"}]},
        nodes={"pc": pc},
        aliases={},
        control=ControlState(),
        guards=GuardConfig(),
    )
    assert decision is not None
    assert decision.target_model == "real-chat-llm"


def test_policy_fallback_4_embeddings_vs_chat_isolation() -> None:
    from backend.router.config import GuardConfig

    # Node where embed is loaded first on chat test, and llm is loaded first on embeddings test
    pc_for_embed = _make_node(
        "pc-embed",
        role="gpu",
        models=[
            LoadedModel(id="loaded-chat-llm", status="loaded", model_kind="llm", capabilities=[]),
            LoadedModel(id="sidecar-mmproj", status="loaded", is_component=True, model_kind="component"),
            LoadedModel(id="opaque-flux", status="loaded", model_kind="image-gen", capabilities=["image-gen"]),
            LoadedModel(id="unloaded-embed-model", status="unloaded", model_kind="embed", capabilities=["embed"]),
        ],
    )
    assert pc_for_embed.telemetry is not None
    pc_for_embed.telemetry.engine_healthy = True
    pc_for_embed.telemetry.vram_free_mb = 20480.0
    pc_for_embed.telemetry.storage_mounted = True

    embed_decision, embed_reasons = resolve_route(
        endpoint="/v1/embeddings",
        requested_model="auto",
        body={"input": "hello world"},
        nodes={"pc-embed": pc_for_embed},
        aliases={},
        control=ControlState(),
        guards=GuardConfig(),
    )
    assert embed_decision is not None, embed_reasons
    assert embed_decision.target_model == "unloaded-embed-model"

    pc_for_chat = _make_node(
        "pc-chat",
        role="gpu",
        models=[
            LoadedModel(id="loaded-embed-model", status="loaded", model_kind="embed", capabilities=["embed"]),
            LoadedModel(id="sidecar-mmproj", status="loaded", is_component=True, model_kind="component"),
            LoadedModel(id="opaque-video", status="loaded", model_kind="video-gen", capabilities=["video-gen"]),
            LoadedModel(id="unloaded-chat-llm", status="unloaded", model_kind="llm", capabilities=[]),
        ],
    )
    assert pc_for_chat.telemetry is not None
    pc_for_chat.telemetry.engine_healthy = True
    pc_for_chat.telemetry.vram_free_mb = 20480.0
    pc_for_chat.telemetry.storage_mounted = True

    chat_decision, chat_reasons = resolve_route(
        endpoint="/v1/chat/completions",
        requested_model="auto",
        body={"messages": [{"role": "user", "content": "hi"}]},
        nodes={"pc-chat": pc_for_chat},
        aliases={},
        control=ControlState(),
        guards=GuardConfig(),
    )
    assert chat_decision is not None, chat_reasons
    assert chat_decision.target_model == "unloaded-chat-llm"

    # _select_auto_alias on chat must skip 'embed' alias even if it appears first in dict
    only_embed_first = {
        "embed": AliasConfig(alias="embed", task_kind="embed", primary_node="pc", primary_model="m-emb"),
        "heavy": AliasConfig(alias="heavy", task_kind="chat", primary_node="pc", primary_model="m-heavy"),
    }
    assert _select_auto_alias(
        "/v1/chat/completions",
        {"messages": [{"role": "user", "content": "hi"}]},
        only_embed_first,
        12000,
    ) == "heavy"


def test_loaded_4b_does_not_hijack_heavy_and_vram_fit_wins_and_shards_filtered() -> None:
    from backend.agent.telemetry_poller import _normalize_models

    raw_payload = {
        "data": [
            {"id": "Qwen3-4B-Q4_K_M", "status": {"value": "loaded"}},
            {"id": "Qwen3-Coder-30B-A3B-Instruct-UD-Q4_K_XL", "status": {"value": "unloaded"}},
            {"id": "Qwen3.8-27B-UD-Q4_K_XL", "status": {"value": "unloaded"}},
            {"id": "Qwen3.8-Flash-Next-GSQ-RCO-IQ2_XS-00001-of-00002", "status": {"value": "unloaded"}},
            {"id": "Qwen3.8-Flash-Next-GSQ-RCO-IQ2_XS-00002-of-00002", "status": {"value": "unloaded"}},
            {"id": "Broken-Model", "status": {"value": "failed"}},
        ]
    }
    norm = _normalize_models(raw_payload)
    ids = [m.id for m in norm]
    assert "Qwen3.8-Flash-Next-GSQ-RCO-IQ2_XS-00002-of-00002" not in ids
    broken = next(m for m in norm if m.id == "Broken-Model")
    assert broken.status == "unloaded"

    pc = _make_node(
        "pc",
        vram_total_mb=24576.0,
        models=[
            LoadedModel(
                id="Qwen3-4B-Q4_K_M",
                status="loaded",
                params_b=4.0,
                quant="Q4_K_M",
                size_bytes=int(2.33 * 1024**3),
                capabilities=[],
            ),
            LoadedModel(
                id="Qwen3-Coder-30B-A3B-Instruct-UD-Q4_K_XL",
                status="unloaded",
                params_b=30.0,
                quant="Q4_K_M",
                size_bytes=int(16.45 * 1024**3),
                capabilities=["coder", "moe"],
            ),
            LoadedModel(
                id="Qwen3.8-27B-UD-Q4_K_XL",
                status="unloaded",
                params_b=27.0,
                quant="Q4_K_M",
                size_bytes=int(16.45 * 1024**3),
                capabilities=["vision"],
            ),
            LoadedModel(
                id="Qwen3.8-Flash-Next-GSQ-RCO-IQ2_XS-00001-of-00002",
                status="unloaded",
                params_b=None,
                quant="IQ2_XS",
                size_bytes=int(63.35 * 1024**3),
                capabilities=["vision", "moe"],
            ),
        ],
    )
    aliases: dict[str, AliasConfig] = {}
    recompute_auto_aliases({"pc": pc}, aliases)
    assert aliases["fast"].primary_model == "Qwen3-4B-Q4_K_M"
    assert aliases["coder"].primary_model == "Qwen3-Coder-30B-A3B-Instruct-UD-Q4_K_XL"
    assert aliases["heavy"].primary_model in (
        "Qwen3-Coder-30B-A3B-Instruct-UD-Q4_K_XL",
        "Qwen3.8-27B-UD-Q4_K_XL",
    )
    assert aliases["vision"].primary_model == "Qwen3.8-27B-UD-Q4_K_XL"


def test_llama_server_text_only_modalities_suppresses_false_vision_and_reclaimable_llm_vram() -> None:
    from backend.agent.telemetry_poller import _normalize_models
    from backend.router.config import GuardConfig
    from backend.router.policy import resolve_route
    from backend.shared.models import ControlState, GpuProcess

    norm = _normalize_models(
        {
            "data": [
                {
                    "id": "Qwen3.8-27B-UD-Q4_K_XL",
                    "status": {"value": "unloaded"},
                    "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]},
                },
                {
                    "id": "Qwen3.8-VL-27B",
                    "status": {"value": "unloaded"},
                    "architecture": {"input_modalities": ["text", "image"], "output_modalities": ["text"]},
                },
            ]
        }
    )
    by_id = {m.id: m for m in norm}
    assert "vision" not in by_id["Qwen3.8-27B-UD-Q4_K_XL"].capabilities
    assert "vision" in by_id["Qwen3.8-VL-27B"].capabilities

    # When an idle LLM occupies 21 GB of a 24 GB GPU, auto-routing to another model
    # must reclaim that idle LLM VRAM instead of failing with pc_vram_low.
    pc = _make_node(
        "pc",
        vram_total_mb=24576.0,
        models=[
            LoadedModel(
                id="Qwen3.8-Flash-Next-GSQ-RCO-IQ2_XS-00001-of-00002",
                status="loaded",
                size_bytes=21 * 1024**3,
                capabilities=["moe"],
            ),
            LoadedModel(
                id="Qwen3-4B-Q4_K_M",
                status="unloaded",
                params_b=4.0,
                size_bytes=int(2.4 * 1024**3),
                capabilities=[],
            ),
        ],
    )
    assert pc.telemetry is not None
    pc.telemetry.engine = "llama-server"
    pc.telemetry.engine_healthy = True
    pc.telemetry.storage_mounted = True
    pc.telemetry.vram_free_mb = 2000.0
    pc.telemetry.gpu_processes = [
        GpuProcess(pid=1234, name="llama-server", vram_mb=21500.0, is_llm=True)
    ]

    aliases = {
        "fast": AliasConfig(
            alias="fast",
            task_kind="chat",
            primary_node="pc",
            primary_model="Qwen3-4B-Q4_K_M",
        )
    }
    decision, reasons = resolve_route(
        endpoint="/v1/chat/completions",
        requested_model="auto",
        body={"messages": [{"role": "user", "content": "hi"}]},
        nodes={"pc": pc},
        aliases=aliases,
        control=ControlState(),
        guards=GuardConfig(),
    )
    assert decision is not None, reasons
    assert decision.target_model == "Qwen3-4B-Q4_K_M"


def test_auto_chat_with_image_fails_fast_when_no_vision_model_capable(tmp_path: Path) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from backend.router.chat_api import build_chat_router
    from backend.router.config import NodeConfig, SplitchConfig
    from backend.router.telemetry import ClusterState
    from backend.shared.models import ChatSendRequest

    cfg = SplitchConfig(
        nodes=[
            NodeConfig(
                id="pc",
                display_name="PC",
                role="gpu",
                agent_url="http://127.0.0.1:19991",
                engine_url="http://127.0.0.1:19992",
            )
        ]
    )
    cluster = ClusterState(cfg, data_dir=tmp_path)
    cluster.nodes["pc"].online = True
    cluster.nodes["pc"].telemetry = NodeTelemetry(
        node_id="pc",
        platform="linux",
        timestamp=1700000000.0,
        engine="llama-server",
        engine_healthy=True,
        storage_mounted=True,
        vram_total_mb=24576.0,
        vram_free_mb=20000.0,
        models=[
            LoadedModel(id="Qwen3.8-27B-UD-Q4_K_XL", status="loaded", capabilities=[]),
        ],
    )
    cluster.aliases["vision"] = AliasConfig(
        alias="vision",
        task_kind="vision",
        primary_node="pc",
        primary_model="Qwen3.8-27B-UD-Q4_K_XL",
        managed_by="manual",
    )

    skills_dir = tmp_path / "skills"
    skills_dir.mkdir(exist_ok=True)
    app = FastAPI()
    app.include_router(build_chat_router(cluster, tmp_path, skills_dir))
    with TestClient(app) as tc:
        conv = tc.post("/api/chat/conversations", json={"title": "vis", "model": "auto"}).json()
        req = ChatSendRequest(
            content="what is this?",
            images=["data:image/png;base64,iVBORw0KGgo="],
            model="auto",
        )
        r = tc.post(
            f"/api/chat/conversations/{conv['id']}/send",
            json=req.model_dump(),
        )
        assert r.status_code == 200
        assert "lacks vision/mmproj support" in r.text


def test_auto_alias_prefers_non_abliterated_on_equal_score() -> None:
    pc = _make_node(
        "pc",
        vram_total_mb=32768.0,
        models=[
            # Alphabetically earlier, abliterated variant
            LoadedModel(
                id="Huihui-Qwen3.8-27B-abliterated-UD-Q4_K_XL",
                status="unloaded",
                params_b=27.0,
                quant="Q4_K_M",
                size_bytes=16 * 1024**3,
                capabilities=["vision"],
            ),
            # Standard non-abliterated variant
            LoadedModel(
                id="Qwen3.8-27B-UD-Q4_K_XL",
                status="unloaded",
                params_b=27.0,
                quant="Q4_K_M",
                size_bytes=16 * 1024**3,
                capabilities=["vision"],
            ),
        ],
    )
    s_ablit = score_candidate("heavy", pc, pc.telemetry.models[0])  # type: ignore[union-attr]
    s_std = score_candidate("heavy", pc, pc.telemetry.models[1])  # type: ignore[union-attr]
    assert s_ablit is not None and s_std is not None
    assert s_ablit[0] == s_std[0]

    aliases: dict[str, AliasConfig] = {}
    changed, _ = recompute_auto_aliases({"pc": pc}, aliases)
    assert changed is True
    assert aliases["heavy"].primary_model == "Qwen3.8-27B-UD-Q4_K_XL"
    assert aliases["fast"].primary_model == "Qwen3.8-27B-UD-Q4_K_XL"
    assert aliases["vision"].primary_model == "Qwen3.8-27B-UD-Q4_K_XL"


def test_auto_alias_recent_download_promotion_stale_hysteresis_manual_and_force(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("SPLITCH_RECENT_DOWNLOAD_WINDOW_S", "900")
    now = 1_750_000_000.0

    # Two competitive models within HYSTERESIS_MARGIN (5.0)
    existing_model = LoadedModel(
        id="Qwen3.8-27B-UD-Q4_K_XL",
        status="unloaded",
        params_b=27.0,
        quant="Q4_K_M",
        downloaded_at=now - 7200.0,
    )
    fresh_model = LoadedModel(
        id="Gemma3-27B-Instruct-Q4_K_M",
        status="unloaded",
        params_b=27.0,
        quant="Q4_K_M",
        downloaded_at=now - 120.0,  # within 900s window
    )
    pc = _make_node("pc", vram_total_mb=32768.0, models=[existing_model, fresh_model])
    s_ex = score_candidate("heavy", pc, existing_model)
    s_new = score_candidate("heavy", pc, fresh_model)
    assert s_ex is not None and s_new is not None
    assert abs(s_new[0] - s_ex[0]) < 5.0

    # 1. Recent download promotes past HYSTERESIS_MARGIN
    aliases: dict[str, AliasConfig] = {
        "heavy": AliasConfig(
            alias="heavy",
            task_kind="chat",
            primary_node="pc",
            primary_model="Qwen3.8-27B-UD-Q4_K_XL",
            managed_by="auto",
            auto_score=s_ex[0],
        )
    }
    changed, updated = recompute_auto_aliases({"pc": pc}, aliases, now_ts=now)
    assert changed is True
    assert "heavy" in updated
    assert aliases["heavy"].primary_model == "Gemma3-27B-Instruct-Q4_K_M"

    # 2. Stale download respects HYSTERESIS_MARGIN and keeps existing primary
    stale_model = LoadedModel(
        id="Gemma3-27B-Instruct-Q4_K_M",
        status="unloaded",
        params_b=27.0,
        quant="Q4_K_M",
        downloaded_at=now - 3600.0,  # outside 900s window
    )
    slightly_stronger_stale = LoadedModel(
        id="Qwen3-30B-A3B-Q4_K_M",
        status="unloaded",
        params_b=30.0,
        quant="Q4_K_M",
        capabilities=["moe"],
        downloaded_at=now - 3600.0,
    )
    pc_stale = _make_node(
        "pc",
        vram_total_mb=32768.0,
        models=[existing_model, stale_model, slightly_stronger_stale],
    )
    s_30b = score_candidate("heavy", pc_stale, slightly_stronger_stale)
    assert s_30b is not None
    assert 0.0 < (s_30b[0] - s_ex[0]) < 5.0
    aliases_stale: dict[str, AliasConfig] = {
        "heavy": AliasConfig(
            alias="heavy",
            task_kind="chat",
            primary_node="pc",
            primary_model="Qwen3.8-27B-UD-Q4_K_XL",
            managed_by="auto",
            auto_score=s_ex[0],
        )
    }
    changed_stale, updated_stale = recompute_auto_aliases(
        {"pc": pc_stale}, aliases_stale, now_ts=now
    )
    assert changed_stale is False or "heavy" not in updated_stale
    assert aliases_stale["heavy"].primary_model == "Qwen3.8-27B-UD-Q4_K_XL"

    # 3. Manual alias is never overwritten even when a fresh higher-scoring model exists
    aliases_manual: dict[str, AliasConfig] = {
        "heavy": AliasConfig(
            alias="heavy",
            task_kind="chat",
            primary_node="pc",
            primary_model="custom-pinned-heavy",
            managed_by="manual",
        )
    }
    recompute_auto_aliases({"pc": pc}, aliases_manual, force=True, now_ts=now)
    assert aliases_manual["heavy"].primary_model == "custom-pinned-heavy"
    assert aliases_manual["heavy"].managed_by == "manual"

    # 4. force=True via recompute_auto_aliases AND ClusterState.sync_auto_aliases(force=True)
    # bypasses HYSTERESIS_MARGIN even for stale candidates.
    changed_forced, updated_forced = recompute_auto_aliases(
        {"pc": pc_stale}, aliases_stale, force=True, now_ts=now
    )
    assert changed_forced is True
    assert "heavy" in updated_forced
    assert aliases_stale["heavy"].primary_model == "Qwen3-30B-A3B-Q4_K_M"

    cfg = SplitchConfig(
        nodes=[
            NodeConfig(
                id="pc",
                display_name="PC",
                role="gpu",
                agent_url="http://127.0.0.1:19991",
                engine_url="http://127.0.0.1:19992",
            )
        ]
    )
    cluster = ClusterState(cfg, data_dir=tmp_path)
    cluster.nodes["pc"].online = True
    cluster.nodes["pc"].telemetry = pc_stale.telemetry
    cluster.aliases["heavy"] = AliasConfig(
        alias="heavy",
        task_kind="chat",
        primary_node="pc",
        primary_model="Qwen3.8-27B-UD-Q4_K_XL",
        managed_by="auto",
        auto_score=s_ex[0],
    )
    cluster_updated = asyncio.run(cluster.sync_auto_aliases(force=True))
    assert "heavy" in cluster_updated
    assert cluster.aliases["heavy"].primary_model == "Qwen3-30B-A3B-Q4_K_M"





