"""Regression tests for live-cluster fixes discovered during v0.89.0 validation.

Covers:
  1. `ClusterState.update_control(gaming_mode=True)` passing `node.telemetry` to
     `_auto_evict_loaded_models` without `TypeError` (HTTP 500 regression).
  2. `reconcile_os_services()` migrating Linux systemd drop-in
     `splitch-llama.service.d/99-splitch-runtime.conf` from `--host 0.0.0.0` to `127.0.0.1`.
  3. Mixed NVIDIA discrete + AMD Raphael Radeon 610M iGPU Linux DRM sysfs probing
     marking the 610M as `is_unified=True` and keeping `recommend_backend_from_gpus() == "cuda"`.
"""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

import pytest

from backend.router.config import SplitchConfig
from backend.router.telemetry import ClusterState
from backend.shared.gpu_probe import (
    _is_amd_igpu,
    probe_linux_drm_sysfs,
    recommend_backend_from_gpus,
)
from backend.shared.models import LoadedModel, NodeStatus, NodeTelemetry
from backend.shared.updater import reconcile_os_services


def test_update_control_gaming_mode_true_does_not_crash_on_yielding_node(
    tmp_path: Path,
) -> None:
    async def _run() -> None:
        cfg = SplitchConfig()
        cfg.router.state_file = str(tmp_path / "control_state.json")
        cluster = ClusterState(cfg, data_dir=tmp_path / "data")
        cluster.nodes["pc"] = NodeStatus(
            node_id="pc",
            display_name="PC",
            role="gpu",
            yield_on_gaming=True,
            agent_url="http://127.0.0.1:18099",
            engine_url="http://127.0.0.1:18081",
            online=True,
            telemetry=NodeTelemetry(
                node_id="pc",
                role="gpu",
                platform="linux",
                timestamp=time.time(),
                online=True,
                engine="llama-server",
                engine_healthy=True,
                models=[LoadedModel(id="qwen-27b", status="loaded")],
            ),
        )
        ctrl = await cluster.update_control(gaming_mode=True)
        assert ctrl.gaming_mode is True
        # Give spawned background eviction task a tick to start cleanly without TypeError
        await asyncio.sleep(0.05)

    asyncio.run(_run())


def test_reconcile_os_services_migrates_linux_systemd_dropin_to_loopback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "home"
    unit_dir = fake_home / ".config" / "systemd" / "user"
    dropin_dir = unit_dir / "splitch-llama.service.d"
    dropin_dir.mkdir(parents=True)

    llama_unit = unit_dir / "splitch-llama.service"
    llama_unit.write_text(
        "[Unit]\nDescription=Llama\n[Service]\n"
        'Environment="LLAMA_CACHE=/tmp/cache"\n'
        "ExecStart=/usr/bin/llama-server --host 127.0.0.1 --port 8081\n",
        encoding="utf-8",
    )
    dropin = dropin_dir / "99-splitch-runtime.conf"
    dropin.write_text(
        "[Service]\nExecStart=\n"
        "ExecStart=/usr/bin/llama-server --host 0.0.0.0 --port 8081 --ctx-size 32768\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setattr(sys, "platform", "linux")

    changes = reconcile_os_services(data_root=tmp_path / "data")
    assert any("99-splitch-runtime.conf" in c for c in changes)
    updated = dropin.read_text(encoding="utf-8")
    assert "--host 127.0.0.1" in updated
    assert "--host 0.0.0.0" not in updated


def test_mixed_nvidia_rtx_and_amd_radeon_610m_igpu_keeps_cuda_backend(
    tmp_path: Path,
) -> None:
    assert _is_amd_igpu("AMD Radeon 610M", 2048.0) is True
    assert _is_amd_igpu("AMD Raphael", 512.0) is True

    drm = tmp_path / "drm"
    # card0: AMD Raphael Radeon 610M iGPU (512 MiB UMA carveout + 16 GiB GTT)
    c0 = drm / "card0" / "device"
    c0.mkdir(parents=True)
    (c0 / "vendor").write_text("0x1002\n", encoding="utf-8")
    (c0 / "device").write_text("0x164e\n", encoding="utf-8")
    (c0 / "uevent").write_text("DRIVER=amdgpu\nPCI_SLOT_NAME=0000:0f:00.0\n", encoding="utf-8")
    (c0 / "product_name").write_text("AMD Radeon 610M\n", encoding="utf-8")
    (c0 / "mem_info_vram_total").write_text(str(512 * 1024 * 1024), encoding="utf-8")
    (c0 / "mem_info_vram_used").write_text(str(64 * 1024 * 1024), encoding="utf-8")
    (c0 / "mem_info_gtt_total").write_text(str(16384 * 1024 * 1024), encoding="utf-8")
    (c0 / "mem_info_gtt_used").write_text(str(512 * 1024 * 1024), encoding="utf-8")

    # card1: NVIDIA RTX 4090 discrete GPU (24 GiB VRAM)
    c1 = drm / "card1" / "device"
    c1.mkdir(parents=True)
    (c1 / "vendor").write_text("0x10de\n", encoding="utf-8")
    (c1 / "device").write_text("0x2684\n", encoding="utf-8")
    (c1 / "uevent").write_text("DRIVER=nvidia\nPCI_SLOT_NAME=0000:01:00.0\n", encoding="utf-8")
    (c1 / "product_name").write_text("NVIDIA GeForce RTX 4090\n", encoding="utf-8")
    (c1 / "mem_info_vram_total").write_text(str(24564 * 1024 * 1024), encoding="utf-8")

    gpus = probe_linux_drm_sysfs(drm)
    assert len(gpus) == 2
    by_vendor = {g.vendor: g for g in gpus}
    assert by_vendor["amd"].is_unified is True
    assert by_vendor["nvidia"].is_unified is False
    assert recommend_backend_from_gpus(gpus, os_name="Linux", arch="x86_64") == "cuda"


def test_parse_rocm_json_tolerates_rocm10_warning_prefix_and_marks_raphael_unified() -> None:
    from backend.shared.gpu_probe import parse_rocm_json

    raw_stdout = (
        "WARNING: ROCm-SMI is fully deprecated as of ROCm 10.1. Please switch to AMD-SMI.\n"
        '{"card0": {"Temperature (Sensor edge) (C)": "34.0", "GPU use (%)": "0", '
        '"PCI Bus": "0000:0F:00.0", "VRAM Total Memory (B)": "536870912", '
        '"VRAM Total Used Memory (B)": "20889600", '
        '"Card Series": "AMD Ryzen 7 7800X3D 8-Core Processor", '
        '"Card SKU": "RAPHAEL", "GFX Version": "gfx1036"}}\n'
    )
    gpus = parse_rocm_json(raw_stdout)
    assert len(gpus) == 1
    assert gpus[0].vendor == "amd"
    assert gpus[0].bus_id == "0000:0f:00.0"
    assert gpus[0].is_unified is True
    assert gpus[0].temp_c == 34.0


def test_mlx_model_manager_auto_unloads_after_idle_timeout(tmp_path: Path) -> None:
    from backend.shared.mlx_server import MlxModelManager

    mgr = MlxModelManager(tmp_path, idle_timeout_s=60.0)
    mgr.active_model_id = "qwen-9b-mlx"
    mgr.model = object()
    mgr.tokenizer = object()
    mgr.last_used_ts = 100.0

    # Before idle timeout: stays loaded
    assert mgr.evict_if_idle(now=130.0) is False
    assert mgr.active_model_id == "qwen-9b-mlx"

    # Past idle timeout: auto-unloads and drops model/tokenizer refs
    assert mgr.evict_if_idle(now=161.0) is True
    assert mgr.active_model_id is None
    assert mgr.model is None
    assert mgr.tokenizer is None


def test_parse_mac_ioaccelerator_util() -> None:
    from backend.shared.gpu_probe import parse_mac_ioaccelerator_util

    sample = '"PerformanceStatistics" = {"Alloc system memory"=10207838208,"Device Utilization %"=42,"In use system memory"=25444352}'
    assert parse_mac_ioaccelerator_util(sample) == 42.0
    assert parse_mac_ioaccelerator_util("") == 0.0


def test_vram_pressure_early_yield_prevents_game_pcie_spill() -> None:
    """When a 20 GB LLM is loaded on a 24 GB GPU, early-yield fires before VRAM exhaustion."""
    from backend.router.config import GuardConfig
    from backend.router.policy import check_node_eligibility, is_external_vram_busy
    from backend.shared.models import ControlState, NodeStatus, NodeTelemetry

    guards = GuardConfig(non_llm_vram_threshold_mb=4096.0)
    control = ControlState()

    def _make_node(non_llm_mb: float, vram_free_mb: float, loaded: bool) -> NodeStatus:
        tel = NodeTelemetry(
            node_id="pc",
            platform="linux",
            timestamp=1700000000.0,
            engine="llama-server",
            engine_healthy=True,
            vram_total_mb=24564.0,
            vram_used_mb=24564.0 - vram_free_mb,
            vram_free_mb=vram_free_mb,
            non_llm_vram_mb=non_llm_mb,
            gpu_util_percent=12.0,
            models=[{"id": "Qwen3.8-27B", "status": "loaded" if loaded else "unloaded"}],
        )
        return NodeStatus(
            node_id="pc",
            display_name="PC",
            role="gpu",
            agent_url="https://127.0.0.1:8090",
            engine_url="http://127.0.0.1:8081",
            yield_on_gaming=True,
            online=True,
            telemetry=tel,
        )

    # 1. Launching 3D game grabs 1.8 GB non-LLM VRAM with only 1.6 GB free -> early-yield fires!
    launching = _make_node(non_llm_mb=1800.0, vram_free_mb=1600.0, loaded=True)
    assert is_external_vram_busy(launching, guards) is True
    assert check_node_eligibility(launching, "Qwen3.8-27B", control, guards) == "pc_gpu_busy_app"

    # 2. Idle desktop (950 MB non-LLM) does NOT falsely yield even when VRAM headroom is tight
    idle_desktop = _make_node(non_llm_mb=950.0, vram_free_mb=1600.0, loaded=True)
    assert is_external_vram_busy(idle_desktop, guards) is False
    assert check_node_eligibility(idle_desktop, "Qwen3.8-27B", control, guards) is None

    # 3. Plenty of free VRAM (3500 MB) does NOT trigger early-yield below 4096 MB threshold
    plenty_free = _make_node(non_llm_mb=1800.0, vram_free_mb=3500.0, loaded=True)
    assert is_external_vram_busy(plenty_free, guards) is False

    # 4. No LLM loaded -> early-yield does not fire below standard 4096 MB threshold
    no_llm = _make_node(non_llm_mb=2200.0, vram_free_mb=1600.0, loaded=False)
    assert is_external_vram_busy(no_llm, guards) is False
