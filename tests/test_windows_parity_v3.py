"""Independent spec-first acceptance tests for Splitch v0.78.0 Windows 11 parity (W2-1 through W2-8)."""

from __future__ import annotations

import hashlib
import http.server
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# W2-1: PDH Process VRAM & Multi-GPU CIM PCI Bus ID
# ---------------------------------------------------------------------------


def test_w2_1_pdh_process_memory_classification_and_dedicated_preference() -> None:
    from backend.shared.gpu_probe import parse_windows_pdh_process_memory

    gib = 1024**3
    samples = [
        # Managed process (PID 100) — classified as is_llm=True via managed_pids
        {
            "path": r"\GPU Process Memory(pid_100_luid_0x00000000_0x0000abcd_phys_0)\Dedicated Usage",
            "instance": "pid_100_luid_0x00000000_0x0000abcd_phys_0",
            "value": 4 * gib,
        },
        # Unmanaged llama-server.exe by name (PID 200) — also is_llm=True
        {
            "path": r"\GPU Process Memory(pid_200_luid_0x00000000_0x0000abcd_phys_0)\Dedicated Usage",
            "instance": "pid_200_luid_0x00000000_0x0000abcd_phys_0",
            "value": 2 * gib,
        },
        # Game process (PID 300): both Dedicated Usage (8 GiB) and Local Usage (10 GiB)
        # Must prefer Dedicated Usage over Local Usage for same (pid, luid).
        {
            "path": r"\GPU Process Memory(pid_300_luid_0x00000000_0x0000abcd_phys_0)\Local Usage",
            "instance": "pid_300_luid_0x00000000_0x0000abcd_phys_0",
            "value": 10 * gib,
        },
        {
            "path": r"\GPU Process Memory(pid_300_luid_0x00000000_0x0000abcd_phys_0)\Dedicated Usage",
            "instance": "pid_300_luid_0x00000000_0x0000abcd_phys_0",
            "value": 8 * gib,
        },
        # PID 0 system idle entry must be ignored
        {
            "path": r"\GPU Process Memory(pid_0_luid_0x00000000_0x0000abcd_phys_0)\Dedicated Usage",
            "instance": "pid_0_luid_0x00000000_0x0000abcd_phys_0",
            "value": 1 * gib,
        },
    ]

    pid_names = {
        100: "python.exe",
        200: "llama-server.exe",
        300: "Cyberpunk2077.exe",
    }

    procs, non_llm_vram_mb = parse_windows_pdh_process_memory(
        samples,
        managed_pids={100},
        pid_name_lookup=pid_names.get,
    )

    assert non_llm_vram_mb == pytest.approx(8192.0)
    by_pid = {p.pid: p for p in procs}
    assert by_pid[100].is_llm is True
    assert by_pid[200].is_llm is True
    assert by_pid[300].is_llm is False
    assert by_pid[300].vram_mb == pytest.approx(8192.0)


def test_w2_1_cim_json_parses_location_info_to_bus_id() -> None:
    from backend.shared.gpu_probe import parse_windows_cim_json

    raw_json = json.dumps(
        [
            {
                "Name": "NVIDIA GeForce RTX 4090",
                "PNPDeviceID": r"PCI\VEN_10DE&DEV_2684&SUBSYS_123410DE&REV_A1\4&1234&0&0008",
                "AdapterRAM": 4293918720,
                "LocationInfo": "PCI bus 1, device 0, function 0",
            },
            {
                "Name": "NVIDIA GeForce RTX 3090",
                "PNPDeviceID": r"PCI\VEN_10DE&DEV_2204&SUBSYS_123410DE&REV_A1\4&5678&0&0010",
                "AdapterRAM": 4293918720,
                "LocationInfo": "PCI bus 65, device 2, function 1",
            },
        ]
    )

    gpus = parse_windows_cim_json(raw_json)
    assert len(gpus) >= 2
    assert gpus[0].bus_id == "0000:01:00.0"
    assert gpus[1].bus_id == "0000:41:02.1"


# ---------------------------------------------------------------------------
# W2-2 & W2-3: Log Rotation, Windows `splitch service`, `splitch logs`, `install_llama_service`
# ---------------------------------------------------------------------------


def test_w2_2_rotate_log_if_large(tmp_path: Path) -> None:
    from backend.cli import _rotate_log_if_large

    log_path = tmp_path / "agent.log"

    # Below threshold -> should not rotate
    log_path.write_bytes(b"a" * 50)
    _rotate_log_if_large(log_path, max_bytes=100, backups=2)
    assert log_path.exists()
    assert not (tmp_path / "agent.log.1").exists()

    # Rotate 1: .log (>= 100) -> .log.1
    log_path.write_bytes(b"first" * 25)
    _rotate_log_if_large(log_path, max_bytes=100, backups=2)
    assert not log_path.exists()
    assert (tmp_path / "agent.log.1").read_bytes() == b"first" * 25

    # Rotate 2: .log.1 -> .log.2, new .log -> .log.1
    log_path.write_bytes(b"second" * 20)
    _rotate_log_if_large(log_path, max_bytes=100, backups=2)
    assert not log_path.exists()
    assert (tmp_path / "agent.log.1").read_bytes() == b"second" * 20
    assert (tmp_path / "agent.log.2").read_bytes() == b"first" * 25

    # Rotate 3: keeps max 2 backups (no .log.3)
    log_path.write_bytes(b"third" * 25)
    _rotate_log_if_large(log_path, max_bytes=100, backups=2)
    assert (tmp_path / "agent.log.1").read_bytes() == b"third" * 25
    assert (tmp_path / "agent.log.2").read_bytes() == b"second" * 20
    assert not (tmp_path / "agent.log.3").exists()


def test_w2_3_install_llama_service_windows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from backend.shared.engines import install_llama_service

    calls: list[list[str]] = []

    def fake_run(cmd, *args, **kwargs):
        calls.append(list(cmd) if isinstance(cmd, (list, tuple)) else [str(cmd)])
        return subprocess.CompletedProcess(cmd, 0, stdout="OK\n", stderr="")

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(shutil, "which", lambda name: str(tmp_path / f"{name}.exe"))

    res = install_llama_service(start_now=False)
    assert res.ok is True
    assert len(calls) >= 1
    joined = " ".join(" ".join(c).lower() for c in calls)
    assert "powershell" in joined or "schtasks" in joined


def test_w2_2_windows_splitch_service_cli(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from backend.cli import main

    calls: list[list[str]] = []

    def fake_run(cmd, *args, **kwargs):
        calls.append(list(cmd) if isinstance(cmd, (list, tuple)) else [str(cmd)])
        return subprocess.CompletedProcess(cmd, 0, stdout='"SplitchAgent","Ready"\n', stderr="")

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(sys, "argv", ["splitch", "service", "status", "agent"])

    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "SplitchAgent" in out
    assert any("schtasks" in " ".join(c).lower() for c in calls)


def test_w2_2_splitch_logs_tail(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from backend.cli import main

    logs_dir = tmp_path / "logs"
    logs_dir.mkdir(parents=True)
    agent_log = logs_dir / "agent.log"
    agent_log.write_text("\n".join(f"log-line-{i}" for i in range(1, 11)) + "\n", encoding="utf-8")

    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["splitch", "logs", "agent", "--tail", "5"])

    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 0
    out = capsys.readouterr().out
    for i in range(6, 11):
        assert f"log-line-{i}" in out
    for i in range(1, 6):
        assert f"log-line-{i}\n" not in out


# ---------------------------------------------------------------------------
# W2-4: Lock-Safe Updater & Bundle Mode SHA-256 Verification
# ---------------------------------------------------------------------------


def test_w2_4_sha256_parsing_and_verification(tmp_path: Path) -> None:
    from backend.shared.updater import parse_sha256sums, verify_sha256_file

    target = tmp_path / "Splitch-v0.78.0-win64.zip"
    payload = b"splitch-release-archive-bytes"
    target.write_bytes(payload)
    expected_digest = hashlib.sha256(payload).hexdigest()
    wrong_digest = "0" * 64

    sums_text = (
        f"{'a' * 64}  other-splitch-v0.78.0-win64.zip\n"
        f"{expected_digest.upper()} *splitch-v0.78.0-win64.zip\n"
        f"{'b' * 64}  splitch-v0.78.0-win64.zip.sig\n"
    )

    parsed = parse_sha256sums(sums_text, "Splitch-v0.78.0-win64.zip")
    assert parsed is not None
    assert parsed.lower() == expected_digest.lower()

    assert parse_sha256sums(sums_text, "missing.zip") is None
    # Malformed 63-char hex must not be accepted
    assert parse_sha256sums(f"{'f' * 63}  Splitch-v0.78.0-win64.zip\n", "Splitch-v0.78.0-win64.zip") is None

    # Correct digest passes
    assert verify_sha256_file(target, parsed) is True

    # Wrong digest or short digest must fail closed
    assert verify_sha256_file(target, wrong_digest) is False
    assert verify_sha256_file(target, "f" * 63) is False


def test_w2_4_write_windows_update_helper_and_benign_lock_error(tmp_path: Path) -> None:
    from backend.shared.updater import (
        _is_benign_uv_lock_error,
        write_windows_update_helper,
    )

    helper_path = tmp_path / "update_helper.ps1"
    out_path = write_windows_update_helper(
        app_dir=tmp_path / "app",
        caller_pid=98765,
        uv_cmd=["uv", "sync", "--frozen"],
        helper_path=helper_path,
    )
    assert out_path == helper_path
    assert out_path.exists()
    script = out_path.read_text(encoding="utf-8")
    assert "98765" in script
    assert "uv" in script and "sync" in script
    assert "_restart_active_services()" in script

    assert _is_benign_uv_lock_error("[WinError 5] Access is denied: 'splitch.exe'") is True
    assert _is_benign_uv_lock_error("[WinError 32] The process cannot access the file") is True
    assert _is_benign_uv_lock_error("Access is denied") is True
    assert _is_benign_uv_lock_error("No space left on device") is False


# ---------------------------------------------------------------------------
# W2-5: Graceful Tray Stop
# ---------------------------------------------------------------------------


def test_w2_5_check_tray_stop_needed(tmp_path: Path) -> None:
    from backend.desktop.tray import _check_tray_stop_needed

    started_at = time.time()
    stop_file = tmp_path / "tray_stop.ts"

    # Absent -> False
    assert _check_tray_stop_needed(started_at, tmp_path) is False

    # Older -> False
    older = started_at - 15.0
    stop_file.write_text(f"{older}\n", encoding="utf-8")
    os.utime(stop_file, (older, older))
    assert _check_tray_stop_needed(started_at, tmp_path) is False

    # Newer -> True
    newer = started_at + 15.0
    stop_file.write_text(f"{newer}\n", encoding="utf-8")
    os.utime(stop_file, (newer, newer))
    assert _check_tray_stop_needed(started_at, tmp_path) is True

    # Corrupt timestamp -> False (fail safe)
    stop_file.write_text("not-a-timestamp\n", encoding="utf-8")
    assert _check_tray_stop_needed(started_at, tmp_path) is False


# ---------------------------------------------------------------------------
# W2-6: Win32 AppContainer & WSL bwrap Sandbox
# ---------------------------------------------------------------------------


def test_w2_6_win_sandbox_stdout_limit_and_wsl_bwrap(tmp_path: Path) -> None:
    from backend.agent.win_sandbox import MAX_CMD_STDOUT_BYTES, build_wsl_bwrap_argv

    assert MAX_CMD_STDOUT_BYTES == 64 * 1024

    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / ".git").mkdir()

    argv_with_git = build_wsl_bwrap_argv(["echo", "hello"], ws, ws)
    joined_with_git = " ".join(str(a) for a in argv_with_git)
    assert "--tmpfs" in argv_with_git
    assert "/root" in argv_with_git
    assert "/home" in argv_with_git
    assert "--ro-bind" in argv_with_git
    assert ".git" in joined_with_git

    ws_nogit = tmp_path / "workspace_nogit"
    ws_nogit.mkdir()
    argv_nogit = build_wsl_bwrap_argv(["echo", "hello"], ws_nogit, ws_nogit)
    assert "--tmpfs" in argv_nogit
    assert "/root" in argv_nogit
    assert "/home" in argv_nogit
    assert ".git" not in " ".join(str(a) for a in argv_nogit)


# ---------------------------------------------------------------------------
# W2-7: Gaming Yield Completeness
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_w2_7_schedule_runner_gaming_yield_and_media_stop(tmp_path: Path) -> None:
    from backend.router.config import NodeConfig, SplitchConfig
    from backend.router.schedule_runner import ScheduleRunner
    from backend.router.telemetry import ClusterState
    from backend.shared.models import NodeStatus, NodeTelemetry

    posted_paths: list[str] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length > 0:
                self.rfile.read(length)
            posted_paths.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok":true}')

        def log_message(self, format, *args):
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        cfg = SplitchConfig(
            nodes=[
                NodeConfig(
                    id="win-1",
                    display_name="win-1",
                    agent_url=f"http://127.0.0.1:{port}",
                    engine_url="http://127.0.0.1:8081",
                    yield_on_gaming=True,
                )
            ]
        )
        cfg.router.state_file = str(tmp_path / "state.json")
        cluster = ClusterState(cfg, data_dir=tmp_path)
        cluster._poll_client = httpx.AsyncClient()

        runner = ScheduleRunner.__new__(ScheduleRunner)
        runner.cluster = cluster

        now = time.time()
        tel_idle = NodeTelemetry(
            node_id="win-1",
            platform="win32",
            timestamp=now,
            non_llm_vram_mb=512.0,
            media_healthy=True,
        )
        node_idle = NodeStatus(
            node_id="win-1",
            display_name="win-1",
            agent_url=f"http://127.0.0.1:{port}",
            engine_url="http://127.0.0.1:8081",
            online=True,
            yield_on_gaming=True,
            telemetry=tel_idle,
        )
        assert runner._is_node_gaming_yielded(node_idle, now) is False

        node_high_vram = node_idle.model_copy(
            update={
                "telemetry": tel_idle.model_copy(update={"non_llm_vram_mb": 4096.0})
            }
        )
        assert runner._is_node_gaming_yielded(node_high_vram, now) is True

        node_reason = node_idle.model_copy(update={"busy_reason": "gaming_yield"})
        assert runner._is_node_gaming_yielded(node_reason, now) is True

        node_no_yield = node_high_vram.model_copy(update={"yield_on_gaming": False})
        assert runner._is_node_gaming_yielded(node_no_yield, now) is False

        # Verify gaming yield eviction actually POSTs /media/engine/stop when media_healthy=True
        await cluster._auto_evict_loaded_models(node_high_vram, node_high_vram.telemetry)
        await cluster._poll_client.aclose()
        assert "/media/engine/stop" in posted_paths
        assert node_high_vram.telemetry.media_healthy is False
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------------------
# W2-8: Packaging
# ---------------------------------------------------------------------------


def test_w2_8_windows_packaging_artifacts() -> None:
    root = _repo_root()

    iss_text = (root / "infra" / "windows" / "splitch.iss").read_text(encoding="utf-8")
    for token in ("skipifsilent", "install_meta.json", "sd-cli.exe", "pythonw.exe"):
        assert token in iss_text, f"Missing {token!r} in infra/windows/splitch.iss"

    spec_text = (root / "infra" / "windows" / "splitch.spec").read_text(encoding="utf-8")
    assert "PerMonitorV2" in spec_text
    assert "splitchw" in spec_text

    workflow_text = (root / ".github" / "workflows" / "release-windows.yml").read_text(encoding="utf-8")
    assert "pyinstaller" in workflow_text.lower()


def test_w2_9_merge_windows_pdh_processes_backfills_wddm_vram() -> None:
    from backend.shared.gpu_probe import _merge_windows_pdh_processes
    from backend.shared.models import GpuProcess

    # Windows 11 WDDM nvidia-smi pmon reports 0.0 MiB ('-') for all processes
    nv_procs = [
        GpuProcess(pid=12396, name="llama-server.ex", vram_mb=0.0, is_llm=True, gpu_index=0, gpu_bus_id="0000:01:00.0"),
        GpuProcess(pid=2600, name="firefox.exe", vram_mb=0.0, is_llm=False, gpu_index=0, gpu_bus_id="0000:01:00.0"),
    ]
    pdh_procs = [
        GpuProcess(pid=12396, name="llama-server.exe", vram_mb=14756.3, is_llm=True, gpu_index=0),
        GpuProcess(pid=2600, name="firefox.exe", vram_mb=204.2, is_llm=False, gpu_index=0),
        GpuProcess(pid=2024, name="dwm.exe", vram_mb=884.9, is_llm=False, gpu_index=0),
    ]

    merged = _merge_windows_pdh_processes(nv_procs, pdh_procs)
    by_pid = {p.pid: p for p in merged}
    assert by_pid[12396].vram_mb == 14756.3
    assert by_pid[12396].is_llm is True
    assert by_pid[12396].gpu_bus_id == "0000:01:00.0"
    assert by_pid[2600].vram_mb == 204.2
    assert by_pid[2600].is_llm is False
    assert by_pid[2024].vram_mb == 884.9
    assert by_pid[2024].is_llm is False

    # Non-zero nvidia-smi VRAM (e.g. Linux TCC/NVML) is preserved verbatim
    linux_nv = [GpuProcess(pid=99, name="llama-server", vram_mb=12000.0, is_llm=True, gpu_index=0)]
    assert _merge_windows_pdh_processes(linux_nv, [])[0].vram_mb == 12000.0
    assert _merge_windows_pdh_processes([], pdh_procs) == pdh_procs
