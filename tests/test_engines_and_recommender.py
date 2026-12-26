"""Zero-mock tests for Splitch P4.3 — AMD ROCm/iGPU, Hardware Model Recommender & Colibri Sidecar."""

from __future__ import annotations

import json
import socket
import stat
import sys
import threading
import time
from pathlib import Path

import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.agent.colibri_routes import build_colibri_agent_router, colibri_manager
from backend.router.colibri_api import build_colibri_router
from backend.router.config import SplitchConfig
from backend.router.models_api import build_models_router
from backend.router.telemetry import ClusterState
from backend.shared.colibri_manager import assess_colibri_fit
from backend.shared.engines import select_llama_assets
from backend.shared.gpu_probe import _is_amd_igpu, parse_amd_smi_json, probe_linux_drm_sysfs
from backend.shared.model_recommender import estimate_gguf_fit, recommend_models_for_node
from backend.shared.models import GpuDevice, LoadedModel, NodeStatus, NodeTelemetry


def _free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _make_node(
    node_id: str,
    *,
    vram_total_mb: float,
    ram_total_mb: float = 32768.0,
    backend: str = "cuda",
    is_unified: bool = False,
    mlx_installed: bool = False,
    models: list[LoadedModel] | None = None,
    agent_url: str = "http://127.0.0.1:18090",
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
            storage_mounted=True,
            vram_total_mb=vram_total_mb,
            vram_free_mb=vram_total_mb * 0.9,
            ram_total_mb=ram_total_mb,
            recommended_backend=backend,
            mlx_installed=mlx_installed,
            gpus=[
                GpuDevice(
                    index=0,
                    vendor="amd" if backend == "rocm" else ("apple" if backend == "metal" else "nvidia"),
                    name="Test GPU",
                    vram_total_mb=vram_total_mb,
                    vram_free_mb=vram_total_mb * 0.9,
                    is_unified=is_unified,
                    backend_hint=backend,
                )
            ],
            models=models or [],
        ),
    )


# ── 1. AMD ROCm 6/7 `amd-smi`, AMD iGPU & HIP Asset Matching ────────────────


def test_parse_amd_smi_json_discrete_and_igpu() -> None:
    raw = json.dumps(
        {
            "gpu_data": [
                {
                    "asic": {"market_name": "AMD Radeon RX 7900 XTX"},
                    "bus": {"bdf": "0000:03:00.0"},
                    "mem_usage": {"total_vram": {"value": 24576}, "used_vram": {"value": 2048}},
                    "usage": {"gfx_activity": {"value": 15}},
                    "temperature": {"edge": {"value": 48}},
                },
                {
                    "asic": {"market_name": "AMD Radeon Graphics (Raphael)"},
                    "bus": {"bdf": "0000:10:00.0"},
                    "mem_usage": {"total_vram": {"value": 512}, "used_vram": {"value": 64}},
                    "usage": {"gfx_activity": {"value": 2}},
                    "temperature": {"edge": {"value": 40}},
                },
            ]
        }
    )
    gpus = parse_amd_smi_json(raw)
    assert len(gpus) == 2
    assert gpus[0].vendor == "amd"
    assert gpus[0].backend_hint == "rocm"
    assert gpus[0].vram_total_mb == 24576.0
    assert gpus[0].is_unified is False
    assert gpus[0].temp_c == 48.0

    # Raphael APU with 512 MB UMA carveout gets promoted to unified shared-RAM budget (> 512 MB)
    assert gpus[1].is_unified is True
    assert gpus[1].vram_total_mb > 512.0

    assert _is_amd_igpu("AMD Radeon 780M", 512.0) is True
    assert _is_amd_igpu("AMD Radeon Graphics", 512.0) is True
    assert _is_amd_igpu("AMD Radeon RX 7900 XTX", 24576.0) is False


def test_parse_amd_smi_json_edge_cases_and_flat_list() -> None:
    assert parse_amd_smi_json("") == []
    assert parse_amd_smi_json("{not-valid-json") == []
    assert parse_amd_smi_json("123") == []
    assert parse_amd_smi_json("[]") == []
    assert parse_amd_smi_json(json.dumps({"gpu_data": []})) == []
    assert parse_amd_smi_json(json.dumps({"gpu_data": "unexpected"})) == []

    flat_raw = json.dumps(
        [
            "ignore-non-dict",
            {
                "market_name": "AMD Radeon RX 7900 XT",
                "bdf": "0000:03:00.0",
                "vram": {"size": "20480 MB"},
                "mem_usage": {"used_vram": 1024},
                "usage": {"gfx_activity": 22},
                "temperature": {"hotspot": 57.5},
            },
            {
                "market_name": "AMD Radeon 780M",
                "bdf": "0000:10:00.0",
                "mem_usage": {"total_vram": {"value": 512}, "used_vram": {"value": 64}},
            },
        ]
    )
    gpus = parse_amd_smi_json(flat_raw)
    assert len(gpus) == 2
    assert gpus[0].name == "AMD Radeon RX 7900 XT"
    assert gpus[0].vram_total_mb == 20480.0
    assert gpus[0].vram_used_mb == 1024.0
    assert gpus[0].vram_free_mb == 19456.0
    assert gpus[0].is_unified is False
    assert gpus[0].temp_c == 57.5
    assert gpus[1].is_unified is True
    assert gpus[1].vram_total_mb > 512.0


def test_probe_linux_drm_sysfs_amd_igpu_gtt_budget(tmp_path: Path) -> None:
    dev = tmp_path / "card0" / "device"
    dev.mkdir(parents=True)
    (dev / "vendor").write_text("0x1002\n", encoding="utf-8")
    (dev / "uevent").write_text("PCI_SLOT_NAME=0000:10:00.0\nDRIVER=amdgpu\n", encoding="utf-8")
    (dev / "product_name").write_text("AMD Radeon 780M\n", encoding="utf-8")
    (dev / "mem_info_vram_total").write_text(str(512 * 1024 * 1024), encoding="utf-8")
    (dev / "mem_info_vram_used").write_text(str(64 * 1024 * 1024), encoding="utf-8")
    (dev / "mem_info_gtt_total").write_text(str(16384 * 1024 * 1024), encoding="utf-8")
    (dev / "mem_info_gtt_used").write_text(str(2048 * 1024 * 1024), encoding="utf-8")

    gpus = probe_linux_drm_sysfs(drm_root=tmp_path)
    assert len(gpus) == 1
    assert gpus[0].vendor == "amd"
    assert gpus[0].is_unified is True
    assert gpus[0].vram_total_mb == 16384.0
    assert gpus[0].vram_used_mb == 2048.0
    assert gpus[0].vram_free_mb == 14336.0


def test_select_llama_release_asset_excludes_hip_for_cpu_backend() -> None:
    win_assets = [
        {"name": "llama-b5000-bin-win-hip-radeon-x64.zip", "browser_download_url": "https://example/hip.zip"},
        {"name": "llama-b5000-bin-win-vulkan-x64.zip", "browser_download_url": "https://example/vk.zip"},
        {"name": "llama-b5000-bin-win-cpu-x64.zip", "browser_download_url": "https://example/cpu.zip"},
    ]
    chosen_win, _ = select_llama_assets(win_assets, os_name="windows", arch="x64", backend="cpu")
    assert chosen_win is not None
    assert "hip" not in chosen_win["name"]
    assert "cpu" in chosen_win["name"]

    linux_assets = [
        {"name": "llama-b5000-bin-ubuntu-hip-x64.tar.gz", "browser_download_url": "https://example/hip.tar.gz"},
        {"name": "llama-b5000-bin-ubuntu-x64.tar.gz", "browser_download_url": "https://example/cpu.tar.gz"},
    ]
    chosen_linux, _ = select_llama_assets(linux_assets, os_name="linux", arch="x64", backend="cpu")
    assert chosen_linux is not None
    assert chosen_linux["name"] == "llama-b5000-bin-ubuntu-x64.tar.gz"


def test_select_llama_release_asset_matches_hip_for_rocm() -> None:
    assets = [
        {"name": "llama-b5000-bin-win-cpu-x64.zip", "browser_download_url": "https://example/cpu.zip"},
        {"name": "llama-b5000-bin-win-hip-radeon-x64.zip", "browser_download_url": "https://example/hip.zip"},
        {"name": "llama-b5000-bin-win-vulkan-x64.zip", "browser_download_url": "https://example/vk.zip"},
    ]
    chosen, _ = select_llama_assets(assets, os_name="windows", arch="x64", backend="rocm")
    assert chosen is not None
    assert "hip" in chosen["name"]


# ── 2. Hardware-Aware Model & GGUF Recommender ───────────────────────────────


def test_model_recommender_tiers_and_router_endpoint(tmp_path: Path) -> None:
    tier_gpu, gb_gpu = estimate_gguf_fit(
        vram_mb=24576, ram_mb=65536, is_unified=False, params_b=8.0, quant="Q8_0"
    )
    assert tier_gpu == "full_gpu"
    assert gb_gpu > 8.0

    tier_big, _ = estimate_gguf_fit(
        vram_mb=8192, ram_mb=16384, is_unified=False, params_b=70.0, quant="Q8_0"
    )
    assert tier_big == "too_large"

    pc_node = _make_node(
        "pc",
        vram_total_mb=24576,
        ram_total_mb=65536,
        backend="cuda",
        models=[LoadedModel(id="Qwen3-8B-Q4_K_M.gguf", status="loaded")],
    )
    mac_node = _make_node(
        "mac",
        vram_total_mb=12288,
        ram_total_mb=16384,
        backend="metal",
        is_unified=True,
        mlx_installed=True,
    )

    pc_recs = recommend_models_for_node(pc_node)
    assert pc_recs.backend == "cuda"
    assert len(pc_recs.recommendations) >= 4
    fast_pick = next(r for r in pc_recs.recommendations if r.role == "fast")
    assert fast_pick.installed is True
    assert fast_pick.fit_tier == "full_gpu"

    mac_recs = recommend_models_for_node(mac_node)
    assert mac_recs.is_unified is True
    mac_fast = next(r for r in mac_recs.recommendations if r.role == "fast")
    assert mac_fast.recommended_quant.startswith("MLX-")
    assert mac_fast.hf_repo.startswith("mlx-community/")

    # Router GET /api/models/recommendations endpoint
    cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
    cluster.nodes["pc"] = pc_node
    cluster.nodes["mac"] = mac_node
    app = FastAPI()
    app.include_router(build_models_router(cluster, tmp_path))
    client = TestClient(app)

    r_all = client.get("/api/models/recommendations")
    assert r_all.status_code == 200
    assert len(r_all.json()) == 2

    r_one = client.get("/api/models/recommendations?node_id=pc")
    assert r_one.status_code == 200
    assert r_one.json()[0]["node_id"] == "pc"

    assert client.get("/api/models/recommendations?node_id=unknown").status_code == 404


def test_recommend_models_cpu_only_and_offline_telemetry_none(tmp_path: Path) -> None:
    cpu_node = _make_node("cpu-box", vram_total_mb=0.0, ram_total_mb=16384.0, backend="cpu")
    cpu_recs = recommend_models_for_node(cpu_node)
    assert cpu_recs.backend == "cpu"
    assert cpu_recs.vram_total_gb == 0.0
    assert cpu_recs.ram_total_gb == 16.0
    assert cpu_recs.is_unified is False
    assert len(cpu_recs.recommendations) >= 4
    assert all(r.fit_tier == "cpu_only" for r in cpu_recs.recommendations)
    assert all(r.params_b < 30.0 for r in cpu_recs.recommendations)

    offline_node = NodeStatus(
        node_id="offline-box",
        display_name="OFFLINE",
        role="gpu",
        agent_url="http://127.0.0.1:18099",
        engine_url="http://127.0.0.1:18089",
        online=False,
        telemetry=None,
    )
    off_recs = recommend_models_for_node(offline_node)
    assert off_recs.node_id == "offline-box"
    assert off_recs.backend == "cpu"
    assert off_recs.vram_total_gb == 0.0
    assert off_recs.ram_total_gb == 0.0
    assert off_recs.recommendations == []

    cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
    cluster.nodes["cpu-box"] = cpu_node
    cluster.nodes["offline-box"] = offline_node
    app = FastAPI()
    app.include_router(build_models_router(cluster, tmp_path))
    client = TestClient(app)

    r_all = client.get("/api/models/recommendations")
    assert r_all.status_code == 200
    assert [n["node_id"] for n in r_all.json()] == ["cpu-box"]

    r_off = client.get("/api/models/recommendations?node_id=offline-box")
    assert r_off.status_code == 200
    assert r_off.json()[0]["recommendations"] == []


# ── 3. Colibri Engine Manager Real Process Lifecycle & Router Proxy ──────────


def _write_fake_colibri_script(path: Path, *, fail_immediately: bool = False) -> Path:
    """Create a real executable child process implementing `colibri serve --host ... --port ...`."""
    if sys.platform == "win32":
        py_script = path.with_suffix(".py")
        cmd_script = path.with_suffix(".cmd")
        code = (
            "import sys\n"
            "if '--version' in sys.argv:\n"
            "    print('colibri v0.1.0')\n"
            "    sys.exit(0)\n"
            "sys.stderr.write('colibri boot error\\n')\n"
            "sys.exit(2)\n"
            if fail_immediately
            else (
                "import sys\n"
                "if '--version' in sys.argv:\n"
                "    print('colibri v0.1.0')\n"
                "    sys.exit(0)\n"
                "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
                "port = int(sys.argv[sys.argv.index('--port') + 1])\n"
                "class H(BaseHTTPRequestHandler):\n"
                "    def log_message(self, *a): pass\n"
                "    def do_GET(self):\n"
                "        self.send_response(200)\n"
                "        self.end_headers()\n"
                "        self.wfile.write(b'{\"status\":\"ok\"}')\n"
                "HTTPServer(('127.0.0.1', port), H).serve_forever()\n"
            )
        )
        py_script.write_text(code, encoding="utf-8")
        cmd_script.write_text(f'@echo off\r\n"{sys.executable}" "{py_script}" %*\r\n', encoding="utf-8")
        return cmd_script

    code = (
        f"#!{sys.executable}\n"
        "import sys\n"
        "if '--version' in sys.argv:\n"
        "    print('colibri v0.1.0')\n"
        "    sys.exit(0)\n"
        "sys.stderr.write('colibri boot error\\n')\n"
        "sys.exit(2)\n"
        if fail_immediately
        else (
            f"#!{sys.executable}\n"
            "import sys\n"
            "if '--version' in sys.argv:\n"
            "    print('colibri v0.1.0')\n"
            "    sys.exit(0)\n"
            "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
            "port = int(sys.argv[sys.argv.index('--port') + 1])\n"
            "class H(BaseHTTPRequestHandler):\n"
            "    def log_message(self, *a): pass\n"
            "    def do_GET(self):\n"
            "        self.send_response(200)\n"
            "        self.end_headers()\n"
            "        self.wfile.write(b'{\"status\":\"ok\"}')\n"
            "HTTPServer(('127.0.0.1', port), H).serve_forever()\n"
        )
    )
    path.write_text(code, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def test_colibri_real_process_lifecycle_and_router_endpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    good_bin = _write_fake_colibri_script(tmp_path / "fake_colibri")
    bad_bin = _write_fake_colibri_script(tmp_path / "bad_colibri", fail_immediately=True)
    monkeypatch.setenv("SPLITCH_DATA_DIR", str(tmp_path))

    class _DummyMain:
        NODE_ID = "pc"

    agent_port = _free_port()
    agent_app = FastAPI()
    agent_app.include_router(build_colibri_agent_router(lambda: _DummyMain()))
    srv = uvicorn.Server(uvicorn.Config(agent_app, host="127.0.0.1", port=agent_port, log_level="error"))
    threading.Thread(target=srv.run, daemon=True).start()
    deadline = time.time() + 5.0
    while not srv.started and time.time() < deadline:
        time.sleep(0.02)

    try:
        cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
        cluster.nodes["pc"] = _make_node(
            "pc", vram_total_mb=24576, agent_url=f"http://127.0.0.1:{agent_port}"
        )
        router_app = FastAPI()
        router_app.include_router(build_colibri_router(cluster))
        client = TestClient(router_app)

        # 1. Fit endpoint
        fit = client.get("/api/colibri/nodes/pc/fit?params_b=8&quant=Q4_K_M")
        assert fit.status_code == 200
        assert fit.json()["fit_tier"] == "full_gpu"
        assert fit.json()["recommended_gpu_layers"] == -1
        assert assess_colibri_fit(cluster.nodes["pc"], params_b=70, quant="Q8_0").fit_tier == "too_large"

        # 2. Real healthy child process start -> status -> stop
        monkeypatch.setenv("SPLITCH_COLIBRI_BIN", str(good_bin))
        col_port = _free_port()
        r_start = client.post(
            "/api/colibri/nodes/pc/start",
            json={"model": "Qwen3-8B", "port": col_port},
        )
        assert r_start.status_code == 200
        body = r_start.json()
        assert body["installed"] is True
        assert body["running"] is True
        assert body["healthy"] is True
        assert body["endpoint_url"] == f"http://127.0.0.1:{col_port}/v1"

        r_status = client.get("/api/colibri/status")
        assert r_status.status_code == 200
        assert r_status.json()[0]["healthy"] is True

        r_stop = client.post("/api/colibri/nodes/pc/stop")
        assert r_stop.status_code == 200
        assert r_stop.json()["running"] is False

        # 3. Non-zero exit capture on failing binary
        monkeypatch.setenv("SPLITCH_COLIBRI_BIN", str(bad_bin))
        r_fail = client.post(
            "/api/colibri/nodes/pc/start",
            json={"model": "BrokenModel", "port": _free_port()},
        )
        assert r_fail.status_code == 200
        fail_body = r_fail.json()
        assert fail_body["running"] is False
        assert "exited early (code 2)" in fail_body["error"]
        assert "colibri boot error" in fail_body["error"]
    finally:
        import asyncio

        asyncio.run(colibri_manager.stop("pc"))
        srv.should_exit = True


def test_colibri_missing_binary_offline_node_and_fit_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_bin_dir = tmp_path / "empty_bin"
    empty_bin_dir.mkdir(parents=True)
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv("SPLITCH_COLIBRI_BIN", "")
    monkeypatch.setenv("PATH", str(empty_bin_dir))

    class _DummyMain:
        NODE_ID = "pc"

    agent_port = _free_port()
    agent_app = FastAPI()
    agent_app.include_router(build_colibri_agent_router(lambda: _DummyMain()))
    srv = uvicorn.Server(uvicorn.Config(agent_app, host="127.0.0.1", port=agent_port, log_level="error"))
    threading.Thread(target=srv.run, daemon=True).start()
    deadline = time.time() + 5.0
    while not srv.started and time.time() < deadline:
        time.sleep(0.02)

    try:
        cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
        cluster.nodes["pc"] = _make_node(
            "pc", vram_total_mb=24576, agent_url=f"http://127.0.0.1:{agent_port}"
        )
        cluster.nodes["offline"] = NodeStatus(
            node_id="offline",
            display_name="OFFLINE",
            role="gpu",
            agent_url="http://127.0.0.1:18098",
            engine_url="http://127.0.0.1:18088",
            online=False,
            telemetry=None,
        )
        cluster.nodes["unreachable"] = _make_node(
            "unreachable", vram_total_mb=8192, agent_url=f"http://127.0.0.1:{_free_port()}"
        )

        router_app = FastAPI()
        router_app.include_router(build_colibri_router(cluster))
        client = TestClient(router_app)

        # Missing binary returns installed=False and clean error message
        r_missing_bin = client.post(
            "/api/colibri/nodes/pc/start",
            json={"model": "Qwen3-8B", "port": _free_port()},
        )
        assert r_missing_bin.status_code == 200
        body = r_missing_bin.json()
        assert body["installed"] is False
        assert body["running"] is False
        assert body["healthy"] is False
        assert "not found" in body["error"].lower()

        # Offline or unknown node start/stop returns 503
        assert (
            client.post("/api/colibri/nodes/offline/start", json={"model": "Qwen3-8B"}).status_code
            == 503
        )
        assert (
            client.post("/api/colibri/nodes/missing/start", json={"model": "Qwen3-8B"}).status_code
            == 503
        )
        assert client.post("/api/colibri/nodes/offline/stop").status_code == 503

        # Fit endpoint 404 & 422 validation
        assert client.get("/api/colibri/nodes/missing/fit?params_b=8").status_code == 404
        assert client.get("/api/colibri/nodes/pc/fit?params_b=-1").status_code == 422
        assert client.get("/api/colibri/nodes/pc/fit?params_b=0").status_code == 422
        assert client.get("/api/colibri/nodes/pc/fit?params_b=1001").status_code == 422

        # Cluster status includes unreachable agent fallback error and excludes offline nodes
        r_status = client.get("/api/colibri/status")
        assert r_status.status_code == 200
        by_id = {row["node_id"]: row for row in r_status.json()}
        assert set(by_id) == {"pc", "unreachable"}
        assert by_id["unreachable"]["error"] == "Agent unreachable"
        assert by_id["unreachable"]["running"] is False
    finally:
        import asyncio

        asyncio.run(colibri_manager.stop("pc"))
        srv.should_exit = True
