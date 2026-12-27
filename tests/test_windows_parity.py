"""Independent verification tests for Windows-to-Linux Full Parity (v0.65.0)."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend import cli
from backend.agent.tools import detect_effective_sandbox
from backend.agent.win_sandbox import (
    build_wsl_bwrap_argv,
    probe_appcontainer_works,
    reset_win_sandbox_caches,
    run_in_appcontainer,
    win_path_to_wsl,
)
from backend.desktop.shortcuts import resolve_splitch_gui_cmd, send_desktop_notification
from backend.shared.engines import select_llama_assets, select_sd_assets
from backend.shared.gpu_probe import (
    classify_vendor,
    detect_gpus_sync,
    parse_windows_cim_json,
    parse_xpu_smi_stats_json,
    reset_static_gpu_caches,
)
from backend.shared.updater import check_update, write_install_meta

REPO_ROOT = Path(__file__).resolve().parents[1]


# ── Phase 1: Frozen EXE, Windowless splitchw.exe, Icons, Tray, Notifications ──


def test_build_local_agent_cmd_frozen_vs_source(tmp_path: Path, monkeypatch) -> None:
    fake_exe = str(tmp_path / "splitch.exe")
    monkeypatch.setattr(sys, "executable", fake_exe)

    args = argparse.Namespace(
        agent_port=8095,
        behind_proxy=True,
        enable_tools=True,
        workspace=str(tmp_path / "ws"),
    )

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    cmd_frozen = cli._build_local_agent_cmd(args, "http://127.0.0.1:8081", {})
    assert cmd_frozen[0] == fake_exe
    assert cmd_frozen[1] == "agent"
    assert "-m" not in cmd_frozen
    assert "uvicorn" not in cmd_frozen
    assert "--host" in cmd_frozen and cmd_frozen[cmd_frozen.index("--host") + 1] == "127.0.0.1"
    assert "--port" in cmd_frozen and cmd_frozen[cmd_frozen.index("--port") + 1] == "8095"
    assert "--engine-url" in cmd_frozen
    assert cmd_frozen[cmd_frozen.index("--engine-url") + 1] == "http://127.0.0.1:8081"
    assert "--behind-proxy" in cmd_frozen
    assert "--enable-tools" in cmd_frozen
    assert "--workspace" in cmd_frozen and cmd_frozen[cmd_frozen.index("--workspace") + 1] == str(tmp_path / "ws")

    cmd_frozen_tls = cli._build_local_agent_cmd(
        args,
        "http://127.0.0.1:8081",
        {"ssl_certfile": "cert.pem", "ssl_keyfile": "key.pem"},
    )
    assert "--ssl-certfile" in cmd_frozen_tls and "cert.pem" in cmd_frozen_tls
    assert "--ssl-keyfile" in cmd_frozen_tls and "key.pem" in cmd_frozen_tls
    assert "--behind-proxy" not in cmd_frozen_tls

    monkeypatch.setattr(sys, "frozen", False, raising=False)
    cmd_source = cli._build_local_agent_cmd(
        args,
        "http://127.0.0.1:8081",
        {"ssl_certfile": "cert.pem", "ssl_keyfile": "key.pem"},
    )
    assert cmd_source[:5] == [fake_exe, "-m", "uvicorn", "backend.agent.main:app", "--host"]
    assert cmd_source[cmd_source.index("--port") + 1] == "8095"
    assert "--ssl-certfile" in cmd_source and "--ssl-keyfile" in cmd_source


def test_ensure_std_streams_replaces_none_with_devnull(monkeypatch) -> None:
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    opened: list[object] = []
    try:
        cli._ensure_std_streams()
        assert sys.stdout is not None
        assert sys.stderr is not None
        opened.extend([sys.stdout, sys.stderr])
        assert getattr(sys.stdout, "name", None) == os.devnull
        assert getattr(sys.stderr, "name", None) == os.devnull
        sys.stdout.write("stdout check\n")
        sys.stderr.write("stderr check\n")
        sys.stdout.flush()
        sys.stderr.flush()
    finally:
        for stream in opened:
            try:
                stream.close()  # type: ignore[attr-defined]
            except OSError:
                pass


def test_resolve_splitch_gui_cmd_win32_precedence(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    data_root = tmp_path / "data_root"
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(data_root))

    # 1. Frozen install prefers sibling splitchw.exe
    frozen_dir = tmp_path / "frozen"
    frozen_dir.mkdir()
    frozen_cli = frozen_dir / "splitch.exe"
    frozen_gui = frozen_dir / "splitchw.exe"
    frozen_cli.write_bytes(b"")
    frozen_gui.write_bytes(b"")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(frozen_cli))
    exe, prefix = resolve_splitch_gui_cmd()
    assert exe == str(frozen_gui) and prefix == []

    # 2. Non-frozen prefers <data_root>/bin-bundle/splitchw.exe
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    nonfrozen_dir = tmp_path / "py_env"
    nonfrozen_dir.mkdir()
    nonfrozen_py = nonfrozen_dir / "python.exe"
    nonfrozen_py.write_bytes(b"")
    monkeypatch.setattr(sys, "executable", str(nonfrozen_py))

    bundle_gui = data_root / "bin-bundle" / "splitchw.exe"
    bundle_gui.parent.mkdir(parents=True)
    bundle_gui.write_bytes(b"")
    exe2, prefix2 = resolve_splitch_gui_cmd()
    assert exe2 == str(bundle_gui) and prefix2 == []

    # 3. Without bin-bundle/splitchw.exe, prefers venv pythonw.exe -m backend.cli
    bundle_gui.unlink()
    venv_pyw = data_root / "app" / ".venv" / "Scripts" / "pythonw.exe"
    venv_pyw.parent.mkdir(parents=True)
    venv_pyw.write_bytes(b"")
    exe3, prefix3 = resolve_splitch_gui_cmd()
    assert exe3 == str(venv_pyw) and prefix3 == ["-m", "backend.cli"]

    # 4. Without venv pythonw.exe, falls back to sibling pythonw.exe -m backend.cli
    venv_pyw.unlink()
    cur_pyw = nonfrozen_dir / "pythonw.exe"
    cur_pyw.write_bytes(b"")
    exe4, prefix4 = resolve_splitch_gui_cmd()
    assert exe4 == str(cur_pyw) and prefix4 == ["-m", "backend.cli"]


def test_send_desktop_notification_windows_branch(monkeypatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name: "C:\\Windows\\System32\\powershell.exe" if name in ("powershell", "pwsh") else None,
    )
    launched: list[tuple[list[str], dict]] = []

    class _FakePopen:
        def __init__(self, argv: list[str], **kwargs):
            launched.append((argv, kwargs))

    monkeypatch.setattr(subprocess, "Popen", _FakePopen)

    send_desktop_notification("Splitch <Alert>", "It's ready & live")
    assert len(launched) == 1
    argv, kwargs = launched[0]
    assert argv[0].endswith("powershell.exe")
    assert "-NoProfile" in argv
    assert "-WindowStyle" in argv and argv[argv.index("-WindowStyle") + 1] == "Hidden"
    script = argv[argv.index("-Command") + 1]
    assert "ToastNotificationManager" in script
    assert "Splitch &lt;Alert&gt;" in script
    assert "It''s ready &amp; live" in script
    assert kwargs.get("creationflags") == getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)


def test_windows_packaging_artifacts_spec_iss_and_workflow() -> None:
    spec_path = REPO_ROOT / "infra" / "windows" / "splitch.spec"
    iss_path = REPO_ROOT / "infra" / "windows" / "splitch.iss"
    wf_path = REPO_ROOT / ".github" / "workflows" / "release-windows.yml"

    assert spec_path.is_file()
    assert iss_path.is_file()
    assert wf_path.is_file()

    # splitch.spec assertions
    spec_txt = spec_path.read_text(encoding="utf-8")
    assert "splitch.ico" in spec_txt
    assert re.search(r'name\s*=\s*"splitch"[\s\S]*?console\s*=\s*True', spec_txt)
    assert re.search(r'name\s*=\s*"splitchw"[\s\S]*?console\s*=\s*False', spec_txt)
    assert "COLLECT(" in spec_txt and "exe_cli" in spec_txt and "exe_gui" in spec_txt

    # splitch.iss assertions: BOM-free pure ASCII + content invariants
    iss_bytes = iss_path.read_bytes()
    assert not iss_bytes.startswith(b"\xef\xbb\xbf"), "splitch.iss must not have a UTF-8 BOM"
    iss_txt = iss_bytes.decode("ascii")  # enforces pure ASCII
    assert "SetupIconFile=" in iss_txt and "splitch.ico" in iss_txt
    assert "https://127.0.0.1:8080" in iss_txt
    for req_cmd in ("secret init-keys", "tls init", "tls trust", "desktop install"):
        assert req_cmd in iss_txt, f"Missing '{req_cmd}' in splitch.iss"
    assert re.search(r"taskkill\.exe.*splitchw\.exe", iss_txt)
    assert "StopRunningSplitchProcesses" in iss_txt

    # [Icons] and [Run] sections must use splitchw.exe + launch/tray, never splitch.exe up
    icons_sec = re.search(r"\[Icons\]([\s\S]*?)\n\[", iss_txt)
    run_sec = re.search(r"\[Run\]([\s\S]*?)\n\[", iss_txt)
    assert icons_sec and run_sec
    assert "splitchw.exe" in icons_sec.group(1)
    assert 'Parameters: "launch"' in icons_sec.group(1)
    assert 'Parameters: "tray"' in icons_sec.group(1)
    assert "splitchw.exe" in run_sec.group(1)
    assert 'Parameters: "launch"' in run_sec.group(1)
    assert not re.search(r'splitch\.exe"[^;\r\n]*Parameters:\s*"up\b', icons_sec.group(1) + run_sec.group(1))

    # release-windows.yml assertions
    wf_txt = wf_path.read_text(encoding="utf-8")
    assert "build/splitch.ico" in wf_txt and "render_ico_bytes" in wf_txt
    assert "infra/windows/splitch.spec" in wf_txt
    assert "splitch.exe" in wf_txt and "splitchw.exe" in wf_txt
    assert "up --http" in wf_txt and "/health" in wf_txt


# ── Phase 2: Full Intel GPU & Windows Telemetry + sycl ───────────────────────


def test_classify_vendor_intel_variants() -> None:
    for name in (
        "Intel(R) UHD Graphics 770",
        "Intel(R) Iris(R) Xe Graphics",
        "Intel(R) Xe Graphics",
        "Intel(R) Arc(TM) A770 Graphics",
        "Intel(R) Arc(TM) Graphics",
    ):
        assert classify_vendor(None, name) == "intel", f"Expected intel for {name}"
        assert classify_vendor("0x8086", name) == "intel"


def test_parse_windows_cim_json_64bit_registry_vram_and_igpu_shared_budget() -> None:
    # WMI AdapterRAM caps uint32 at 4 GB (~4293918720 bytes). Registry qwMemorySize provides true 64-bit VRAM.
    vc_payload = json.dumps(
        [
            {
                "Name": "Intel(R) Arc(TM) A770 Graphics",
                "AdapterRAM": 4293918720,
                "PNPDeviceID": "PCI\\VEN_8086&DEV_56A0&SUBSYS_10298086&REV_08\\6&1234",
            },
            {
                "Name": "Intel(R) Arc(TM) B580 Graphics",
                "AdapterRAM": 4293918720,
                "PNPDeviceID": "PCI\\VEN_8086&DEV_E20B&SUBSYS_10008086&REV_00\\6&5678",
            },
            {
                "Name": "Intel(R) UHD Graphics 770",
                "AdapterRAM": 134217728,  # 128 MB WMI stub
                "PNPDeviceID": "PCI\\VEN_8086&DEV_A780&SUBSYS_00000000&REV_04\\3&11583659",
            },
            {
                "Name": "Intel(R) Iris(R) Xe Graphics",
                "AdapterRAM": 134217728,
                "PNPDeviceID": "PCI\\VEN_8086&DEV_46A6&SUBSYS_00000000&REV_0C\\3&11583659",
            },
            {
                "Name": "Intel(R) Arc(TM) Graphics",
                "AdapterRAM": 134217728,  # Core Ultra iGPU (<2 GB dedicated)
                "PNPDeviceID": "PCI\\VEN_8086&DEV_7D55&SUBSYS_00000000&REV_08\\3&11583659",
            },
            {
                "Name": "Microsoft Basic Display Adapter",
                "AdapterRAM": 0,
                "PNPDeviceID": "ROOT\\BASICDISPLAY\\0000",
            },
        ]
    )
    reg_payload = json.dumps(
        [
            {"DriverDesc": "Intel(R) Arc(TM) A770 Graphics", "qwMemorySize": 16 * 1024**3},
            {"DriverDesc": "Intel(R) Arc(TM) B580 Graphics", "qwMemorySize": 12 * 1024**3},
            {"DriverDesc": "Intel(R) UHD Graphics 770", "qwMemorySize": 128 * 1024**2},
        ]
    )

    gpus = parse_windows_cim_json(vc_payload, reg_payload)
    assert len(gpus) == 5
    by_name = {g.name: g for g in gpus}

    a770 = by_name["Intel(R) Arc(TM) A770 Graphics"]
    assert a770.vendor == "intel"
    assert a770.is_unified is False
    assert a770.vram_total_mb == pytest.approx(16384.0, abs=1.0)

    b580 = by_name["Intel(R) Arc(TM) B580 Graphics"]
    assert b580.vendor == "intel"
    assert b580.is_unified is False
    assert b580.vram_total_mb == pytest.approx(12288.0, abs=1.0)

    for igpu_name in (
        "Intel(R) UHD Graphics 770",
        "Intel(R) Iris(R) Xe Graphics",
        "Intel(R) Arc(TM) Graphics",
    ):
        igpu = by_name[igpu_name]
        assert igpu.vendor == "intel"
        assert igpu.is_unified is True
        assert igpu.vram_total_mb > 1000.0, f"{igpu_name} must use shared RAM budget, not 128 MB stub"


def test_parse_xpu_smi_stats_json() -> None:
    sample = json.dumps(
        {
            "device_id": 0,
            "device_level": [
                {"metrics_type": "XPUM_STATS_GPU_UTILIZATION", "value": 42.34},
                {"metrics_type": "XPUM_STATS_GPU_MEMORY_USED", "value": 4096.5},
                {"metrics_type": "XPUM_STATS_GPU_CORE_TEMPERATURE", "value": 63.0},
            ],
        }
    )
    parsed = parse_xpu_smi_stats_json(sample)
    assert parsed["util_percent"] == pytest.approx(42.3)
    assert parsed["vram_used_mb"] == pytest.approx(4096.5)
    assert parsed["temp_c"] == pytest.approx(63.0)
    assert parse_xpu_smi_stats_json("") == {}
    assert parse_xpu_smi_stats_json("not-json") == {}


def test_detect_gpus_sync_includes_windows_cim_on_win32(monkeypatch) -> None:
    reset_static_gpu_caches()
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name: "C:\\Windows\\System32\\powershell.exe" if name in ("powershell", "pwsh") else None,
    )
    combined = json.dumps(
        {
            "vc": [
                {
                    "Name": "Intel(R) Arc(TM) B580 Graphics",
                    "AdapterRAM": 4293918720,
                    "PNPDeviceID": "PCI\\VEN_8086&DEV_E20B\\0",
                }
            ],
            "reg": [
                {"DriverDesc": "Intel(R) Arc(TM) B580 Graphics", "qwMemorySize": 12 * 1024**3}
            ],
        }
    )
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(returncode=0, stdout=combined, stderr=""),
    )

    try:
        gpus, cuda_ver = detect_gpus_sync()
        assert cuda_ver is None
        assert len(gpus) == 1
        assert gpus[0].vendor == "intel"
        assert gpus[0].name == "Intel(R) Arc(TM) B580 Graphics"
        assert gpus[0].vram_total_mb == pytest.approx(12288.0, abs=1.0)
    finally:
        reset_static_gpu_caches()


def test_select_llama_and_sd_assets_sycl_and_vulkan_fallback() -> None:
    llama_sycl_assets = [
        {"name": "llama-b12627-bin-win-sycl-x64.zip"},
        {"name": "llama-b12627-bin-win-vulkan-x64.zip"},
        {"name": "llama-b12627-bin-win-cpu-x64.zip"},
        {"name": "llama-b12627-bin-ubuntu-sycl-x64.tar.gz"},
        {"name": "llama-b12627-bin-ubuntu-vulkan-x64.tar.gz"},
        {"name": "llama-b12627-bin-ubuntu-x64.tar.gz"},
    ]
    m_win, rt_win = select_llama_assets(llama_sycl_assets, os_name="Windows", arch="AMD64", backend="sycl")
    assert m_win and m_win["name"] == "llama-b12627-bin-win-sycl-x64.zip" and rt_win is None

    m_lin, rt_lin = select_llama_assets(llama_sycl_assets, os_name="linux", arch="x86_64", backend="sycl")
    assert m_lin and m_lin["name"] == "llama-b12627-bin-ubuntu-sycl-x64.tar.gz" and rt_lin is None

    llama_no_sycl = [a for a in llama_sycl_assets if "-sycl-" not in a["name"]]
    m_win_fb, _ = select_llama_assets(llama_no_sycl, os_name="Windows", arch="AMD64", backend="sycl")
    assert m_win_fb and m_win_fb["name"] == "llama-b12627-bin-win-vulkan-x64.zip"

    sd_sycl_assets = [
        {"name": "sd-master-bin-win-sycl-x64.zip"},
        {"name": "sd-master-bin-win-vulkan-x64.zip"},
        {"name": "sd-master-bin-win-avx2-x64.zip"},
        {"name": "sd-master-bin-ubuntu-sycl-x64.tar.gz"},
        {"name": "sd-master-bin-ubuntu-vulkan-x64.tar.gz"},
    ]
    sd_win, sd_rt = select_sd_assets(sd_sycl_assets, os_name="Windows", arch="AMD64", backend="sycl")
    assert sd_win and sd_win["name"] == "sd-master-bin-win-sycl-x64.zip" and sd_rt is None

    sd_lin, _ = select_sd_assets(sd_sycl_assets, os_name="linux", arch="x86_64", backend="sycl")
    assert sd_lin and sd_lin["name"] == "sd-master-bin-ubuntu-sycl-x64.tar.gz"

    sd_no_sycl = [a for a in sd_sycl_assets if "-sycl" not in a["name"]]
    sd_fb, _ = select_sd_assets(sd_no_sycl, os_name="Windows", arch="AMD64", backend="sycl")
    assert sd_fb and sd_fb["name"] == "sd-master-bin-win-vulkan-x64.zip"


# ── Phase 3: splitch tls trust & Bundle Update Check ─────────────────────────


def test_cli_tls_trust_creates_ca_and_invokes_store_on_win32(tmp_path: Path, monkeypatch, capsys) -> None:
    certs_dir = tmp_path / "certs"
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path / "data_root"))

    # First verify native CLI path generates CA & exits 0 (Linux prints guidance; Windows/macOS runs tool)
    if sys.platform.startswith("linux"):
        monkeypatch.setattr(sys, "argv", ["splitch", "tls", "trust", "--out-dir", str(certs_dir)])
        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 0
        assert (certs_dir / "cluster-ca.pem").is_file()
        assert "Cluster Root CA:" in capsys.readouterr().out

    # Verify Windows certutil invocation contract
    certs_win = tmp_path / "certs_win"
    calls: list[list[str]] = []
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name: "C:\\Windows\\System32\\certutil.exe" if name == "certutil" else None,
    )

    def _fake_run(argv, **kwargs):
        calls.append(list(argv))
        return SimpleNamespace(returncode=0, stdout="OK", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    monkeypatch.setattr(sys, "argv", ["splitch", "tls", "trust", "--out-dir", str(certs_win)])
    with pytest.raises(SystemExit) as exc2:
        cli.main()
    assert exc2.value.code == 0
    assert (certs_win / "cluster-ca.pem").is_file()
    certutil_calls = [c for c in calls if c and "certutil" in c[0].lower()]
    assert certutil_calls == [
        [
            "C:\\Windows\\System32\\certutil.exe",
            "-user",
            "-addstore",
            "Root",
            str(certs_win / "cluster-ca.pem"),
        ]
    ]


def test_check_update_bundle_mode_has_no_git_checkout_error(tmp_path: Path, monkeypatch) -> None:
    data_root = tmp_path / "data_root"
    bundle_dir = tmp_path / "bundle_app"
    bundle_dir.mkdir(parents=True)
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(data_root))

    # Case A: install_meta.json marks bundle mode (non-git checkout)
    write_install_meta({"mode": "bundle", "app_dir": str(bundle_dir)})
    st_meta = check_update(app_dir=bundle_dir, fetch_remote=False)
    assert st_meta.install_mode == "bundle"
    assert st_meta.is_git_repo is False
    assert st_meta.error is None

    # Case B: sys.frozen=True even without install_meta.json
    (data_root / "install_meta.json").unlink()
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    st_frozen = check_update(app_dir=bundle_dir, fetch_remote=False)
    assert st_frozen.install_mode == "bundle"
    assert st_frozen.is_git_repo is False
    assert st_frozen.error is None


# ── Phase 4: Windows AppContainer & WSL2 wsl-bwrap Sandbox ───────────────────


def test_win_path_to_wsl_and_build_wsl_bwrap_argv() -> None:
    assert win_path_to_wsl(r"C:\Users\alice\repo") == "/mnt/c/Users/alice/repo"
    assert win_path_to_wsl("D:\\") == "/mnt/d"
    assert win_path_to_wsl("E:") == "/mnt/e"
    assert win_path_to_wsl("c:/work/proj") == "/mnt/c/work/proj"

    ws = Path(r"C:\Users\alice\repo")
    cwd = Path(r"C:\Users\alice\repo\sub")

    argv_no_net = build_wsl_bwrap_argv("echo hi", ws, cwd, allow_net=False)
    assert argv_no_net[:3] == ["wsl.exe", "--", "bwrap"]
    assert "--unshare-net" in argv_no_net
    assert argv_no_net[argv_no_net.index("--bind") + 1] == "/mnt/c/Users/alice/repo"
    assert argv_no_net[argv_no_net.index("--chdir") + 1] == "/mnt/c/Users/alice/repo/sub"
    assert argv_no_net[-4:] == ["--", "/bin/sh", "-c", "echo hi"]

    argv_net = build_wsl_bwrap_argv("echo hi", ws, cwd, allow_net=True)
    assert argv_net[:3] == ["wsl.exe", "--", "bwrap"]
    assert "--unshare-net" not in argv_net


def test_appcontainer_sandbox_cross_platform(tmp_path: Path) -> None:
    reset_win_sandbox_caches()
    if sys.platform == "win32":
        assert probe_appcontainer_works() is True
        assert detect_effective_sandbox("required") == "appcontainer"
        assert detect_effective_sandbox("required", allow_net=True) == "appcontainer+net"
        res = run_in_appcontainer("echo hello_appcontainer", tmp_path, tmp_path)
        assert res.ok is True
        assert "hello_appcontainer" in res.output
        assert res.sandbox == "appcontainer"
    else:
        assert probe_appcontainer_works() is False
        res = run_in_appcontainer("echo hello_appcontainer", tmp_path, tmp_path)
        assert res.ok is False
        assert res.sandbox == "error"
        assert detect_effective_sandbox("host") == "host"
