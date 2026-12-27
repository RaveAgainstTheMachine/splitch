"""Independent spec-first acceptance tests for Splitch Windows 11 Linux-Parity (WP-1 through WP-5).

Zero internal mocks: uses real backend modules, real temporary directories,
custom `httpx.AsyncBaseTransport` loopbacks, and OS-boundary stubs only
(`sys.platform`, `shutil.which`, env vars).
"""

from __future__ import annotations

import ast
import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from fastapi import HTTPException

from backend.agent.engine_config_routes import resolve_llama_service_target
from backend.agent.jeveration_routes import jeveration_engine_dir, probe_jeveration_health
from backend.agent.media_routes import _media_lib_env
from backend.agent.telemetry_poller import (
    _collect_engine_models,
    _probe_mlx_sidecar,
    _probe_strata_sidecar,
)
from backend.agent.tools import (
    ToolExecRequest,
    _is_protected_git_path,
    exec_fs_tool,
    resolve_workspace_path,
)
from backend.agent.workspace_acl import _norm_subpath
from backend.desktop.shortcuts import resolve_splitch_gui_cmd
from backend.shared.gpu_probe import (
    LLM_PROCESS_TOKENS,
    parse_windows_cim_json,
    parse_windows_pdh_samples,
    recommend_backend_from_gpus,
    summarize_gpus,
)
from backend.shared.models import GpuDevice
from backend.shared.subproc import win_async_subprocess_kwargs

REPO_ROOT = Path(__file__).resolve().parent.parent


# ── WP-1: Windows GPU Telemetry & Loopback Stall Elimination ─────────────────


def test_parse_windows_cim_json_reg_binary_and_amd_apu() -> None:
    vc_payload = json.dumps(
        [
            {
                "Name": "NVIDIA GeForce RTX 4090",
                "AdapterRAM": 4293918720,  # 4 GB uint32 WMI cap
                "PNPDeviceID": "PCI\\VEN_10DE&DEV_2684&SUBSYS_00000000&REV_A1\\4&1234",
            },
            {
                "Name": "AMD Radeon(TM) Graphics",
                "AdapterRAM": 512 * 1024 * 1024,  # 512 MB UMA carve-out
                "PNPDeviceID": "PCI\\VEN_1002&DEV_164E&SUBSYS_00000000&REV_C4\\4&5678",
            },
        ]
    )
    # REG_BINARY little-endian byte list for 24 GiB (6 * 2^32 bytes = 24576 MB)
    reg_payload = json.dumps(
        [
            {
                "DriverDesc": "NVIDIA GeForce RTX 4090",
                "qwMemorySize": [0, 0, 0, 0, 6, 0, 0, 0],
            },
            {
                "DriverDesc": "AMD Radeon(TM) Graphics",
                "qwMemorySize": 512 * 1024 * 1024,
            },
        ]
    )

    gpus = parse_windows_cim_json(vc_payload, reg_payload)
    by_name = {g.name: g for g in gpus}

    rtx = by_name["NVIDIA GeForce RTX 4090"]
    assert rtx.vendor == "nvidia"
    assert rtx.is_unified is False
    assert rtx.vram_total_mb == pytest.approx(24576.0, abs=1.0)

    apu = by_name["AMD Radeon(TM) Graphics"]
    assert apu.vendor == "amd"
    assert apu.is_unified is True
    assert apu.vram_total_mb > 1000.0


def test_hybrid_laptop_cuda_recommendation_and_vram_summary() -> None:
    gpus = [
        GpuDevice(
            index=0,
            vendor="intel",
            name="Intel(R) Iris(R) Xe Graphics",
            vram_total_mb=16384.0,
            vram_used_mb=512.0,
            vram_free_mb=15872.0,
            is_unified=True,
        ),
        GpuDevice(
            index=1,
            vendor="nvidia",
            name="NVIDIA GeForce RTX 4070 Laptop GPU",
            vram_total_mb=8192.0,
            vram_used_mb=256.0,
            vram_free_mb=7936.0,
            is_unified=False,
        ),
    ]

    assert recommend_backend_from_gpus(gpus, os_name="Windows", arch="AMD64") == "cuda"
    assert recommend_backend_from_gpus(gpus, os_name="Linux", arch="x86_64") == "cuda"

    summary = summarize_gpus(gpus)
    assert summary["vram_total_mb"] == pytest.approx(8192.0, abs=0.1)


def test_parse_windows_pdh_samples() -> None:
    samples = [
        {"path": r"\\WINHOST\GPU Engine(pid_100_eng_0_engtype_3D)\Utilization Percentage", "value": 18.5},
        {"path": r"\\WINHOST\GPU Engine(pid_200_eng_1_engtype_Compute)\Utilization Percentage", "value": 74.2},
        {"path": r"\\WINHOST\GPU Adapter Memory(luid_0x0_0x1_phys_0)\Dedicated Usage", "value": 2048 * 1024 * 1024},
        {"path": r"\\WINHOST\GPU Adapter Memory(luid_0x0_0x1_phys_0)\Shared Usage", "value": 512 * 1024 * 1024},
    ]
    parsed = parse_windows_pdh_samples(samples)
    assert parsed["util_percent"] == pytest.approx(74.2, abs=0.1)
    assert parsed["dedicated_used_mb"] == pytest.approx(2048.0, abs=0.1)
    assert parsed["shared_used_mb"] == pytest.approx(512.0, abs=0.1)

    capped = parse_windows_pdh_samples(
        [{"path": r"\\WINHOST\GPU Engine(pid_100_eng_0)\Utilization Percentage", "value": 142.0}]
    )
    assert capped["util_percent"] == pytest.approx(100.0, abs=0.1)


def test_llm_process_tokens_includes_colibri() -> None:
    assert "colibri" in LLM_PROCESS_TOKENS


class _FailOnHttpTransport(httpx.AsyncBaseTransport):
    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"should not probe closed port: {request.url}")


def test_closed_loopback_ports_skip_http_probes(tmp_path: Path) -> None:
    async def _run() -> None:
        async with httpx.AsyncClient(transport=_FailOnHttpTransport()) as client:
            online, _kind, models, _pid = await _collect_engine_models(
                client,
                engine_url="http://127.0.0.1:8081",
                open_ports=set(),
            )
            assert online is False
            assert models == []

            s_online, _s_err, s_models = await _probe_strata_sidecar(
                client,
                strata_url="http://127.0.0.1:8092",
                engine_url="http://127.0.0.1:8081",
                open_ports=set(),
            )
            assert s_online is False
            assert s_models == []

            m_online, _m_err, m_models = await _probe_mlx_sidecar(
                client,
                mlx_url="http://127.0.0.1:8093",
                engine_url="http://127.0.0.1:8081",
                engine_kind="llama_cpp",
                storage_path=str(tmp_path),
                mlx_installed=True,
                open_ports=set(),
            )
            assert m_online is False
            assert m_models == []

            j_ok, _j_lat = await probe_jeveration_health(
                client,
                8095,
                open_ports=set(),
            )
            assert j_ok is False

    asyncio.run(_run())


# ── WP-2: Engine Runtime Config, Subprocess & Lifecycle Parity ───────────────


def test_resolve_llama_service_target_win32(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))

    llama_exe = tmp_path / "engines" / "llama.cpp" / "llama-server.exe"
    llama_exe.parent.mkdir(parents=True, exist_ok=True)
    llama_exe.write_bytes(b"MZ")

    kind, target, runtime_path = resolve_llama_service_target()
    assert kind == "managed_process"
    assert target == "llama-server.exe"
    assert runtime_path == tmp_path / "engine_runtime.json"


def test_win_async_subprocess_kwargs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    assert win_async_subprocess_kwargs() == {}

    monkeypatch.setattr(sys, "platform", "win32")
    create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    assert win_async_subprocess_kwargs() == {"creationflags": create_no_window}


def test_jeveration_engine_dir_win32(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))

    assert jeveration_engine_dir() == tmp_path / "engines" / "jeveration"


def test_media_lib_env_prepends_binary_parent_on_win32(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    binary = tmp_path / "engines" / "sd" / "sd-cli.exe"
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.write_bytes(b"MZ")

    env = _media_lib_env(binary)
    path_val = env.get("PATH", "")
    first_entry = path_val.split(os.pathsep)[0].split(";")[0]
    assert first_entry == str(binary.parent)


# ── WP-3: Desktop, Shortcuts & Packaging Parity ──────────────────────────────


def test_resolve_splitch_gui_cmd_prefers_pythonw_over_cmd_shim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))
    monkeypatch.setattr(shutil, "which", lambda _name: None)

    pythonw = tmp_path / "app" / ".venv" / "Scripts" / "pythonw.exe"
    pythonw.parent.mkdir(parents=True, exist_ok=True)
    pythonw.write_bytes(b"MZ")

    exe, args = resolve_splitch_gui_cmd(r"C:\Users\test\AppData\Local\splitch\bin\splitch.cmd")
    assert exe == str(pythonw)
    assert args == ["-m", "backend.cli"]
    assert not exe.lower().endswith(".cmd")


def test_windows_pyinstaller_spec_includes_tzdata() -> None:
    spec_text = (REPO_ROOT / "infra" / "windows" / "splitch.spec").read_text(encoding="utf-8")
    assert "collect_data_files" in spec_text
    assert re.search(r"['\"]tzdata['\"]", spec_text), (
        "infra/windows/splitch.spec must include 'tzdata' in collect_data_files"
    )


# ── WP-4: Windows Security, Workspace Tools & Sandbox Hardening ──────────────


def test_resolve_workspace_path_blocks_unc_paths(tmp_path: Path) -> None:
    ws_root = tmp_path / "ws"
    ws_root.mkdir()

    for unc in (r"\\attacker\share\file", "//attacker/share/file"):
        with pytest.raises(HTTPException) as exc_sub:
            resolve_workspace_path(str(ws_root), unc, ".")
        assert exc_sub.value.status_code == 403

        with pytest.raises(HTTPException) as exc_rel:
            resolve_workspace_path(str(ws_root), "", unc)
        assert exc_rel.value.status_code == 403


def test_is_protected_git_path_case_insensitive(tmp_path: Path) -> None:
    ws_root = tmp_path / "ws"
    ws_root.mkdir()

    assert _is_protected_git_path(ws_root / ".GIT" / "hooks" / "pre-commit", ws_root) is True
    assert _is_protected_git_path(ws_root / ".Git" / "config", ws_root) is True
    assert _is_protected_git_path(ws_root / "src" / "main.py", ws_root) is False


def test_exec_fs_tool_grep_search_skips_sensitive_files_and_escaping_symlinks(tmp_path: Path) -> None:
    ws_root = tmp_path / "ws"
    outside = tmp_path / "outside"
    (ws_root / "src").mkdir(parents=True)
    outside.mkdir(parents=True)

    token = "WIN_PARITY_GREP_NEEDLE_7391"
    (ws_root / "src" / "app.py").write_text(f"val = '{token}'\n", encoding="utf-8")
    (ws_root / ".env").write_text(f"SECRET={token}\n", encoding="utf-8")
    (ws_root / ".master.key").write_text(f"{token}\n", encoding="utf-8")
    (ws_root / "secret.pem").write_text(f"{token}\n", encoding="utf-8")
    (outside / "leak.txt").write_text(f"{token}\n", encoding="utf-8")

    symlink_created = False
    try:
        (ws_root / "escape_link.txt").symlink_to(outside / "leak.txt")
        symlink_created = True
    except OSError:
        pass

    res = exec_fs_tool(
        ToolExecRequest(tool="grep_search", arguments={"query": token, "path": "."}),
        str(ws_root),
    )
    assert res.ok is True
    assert "src/app.py" in res.output
    assert "src\\app.py" not in res.output
    assert ".env" not in res.output
    assert ".master.key" not in res.output
    assert "secret.pem" not in res.output
    if symlink_created:
        assert "escape_link.txt" not in res.output
        assert "leak.txt" not in res.output


def test_norm_subpath_lowercases_on_win32(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    assert _norm_subpath("Private-Secrets") == "private-secrets"
    assert _norm_subpath("Private-Secrets") == _norm_subpath("private-secrets")


def test_win_sandbox_acl_static_checks() -> None:
    src = (REPO_ROOT / "backend" / "agent" / "win_sandbox.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    fn_node = next(
        (n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_ensure_workspace_acl"),
        None,
    )
    assert fn_node is not None, "_ensure_workspace_acl not found in win_sandbox.py"
    fn_src = ast.get_source_segment(src, fn_node) or ""

    assert ".ssh" in fn_src
    assert re.search(r"AppData.*Local.*splitch", fn_src, re.IGNORECASE | re.DOTALL)
    assert re.search(r"\.git", fn_src)
    assert "is_dir()" in fn_src or "is_file()" in fn_src
    # Directory .git uses (OI)(CI)(W,D), while file .git (worktree/submodule) uses (W,D) without (OI)(CI)
    assert re.search(r"\(OI\)\(CI\)\(W,\s*D\)", fn_src)
    assert re.search(r":\(W,\s*D\)", fn_src)


# ── WP-5: install.ps1 Parity Static Checks ───────────────────────────────────


def test_install_ps1_parity_static_checks() -> None:
    ps1 = (REPO_ROOT / "install.ps1").read_text(encoding="utf-8")

    assert '[Alias("EngineBackend")]' in ps1
    for param_name in ("$AgentPort", "$EnginePort", "$InstallService", "$BinDir"):
        assert param_name in ps1, f"Missing parameter {param_name} in install.ps1"

    assert "install.json" in ps1
    assert "SPLITCH_JOIN_TOKEN" in ps1
    assert not re.search(r"Start-Process[^\n]*--join-token", ps1), (
        "install.ps1 must pass SPLITCH_JOIN_TOKEN via env var, not --join-token CLI arg to Start-Process"
    )

    for proc in ("splitchw", "sd-cli", "node"):
        assert proc in ps1, f"install.ps1 must stop stale process {proc!r}"
