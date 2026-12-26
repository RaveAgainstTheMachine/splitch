"""Spec-first independent verification tests for v0.75.1 Windows Standalone fixes (WF-1..WF-5).

Follows AGENTS.md §4 strictly:
- Zero standard-library fake/stub framework imports or usage.
- Zero monkeypatch.setattr on internal backend.* functions/methods (only runtime
  config/env constants and true OS/stdlib boundaries).
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import shutil
import sys
from pathlib import Path

import pytest

from backend import cli
from backend.desktop.shortcuts import resolve_desktop_api_key

REPO_ROOT = Path(__file__).resolve().parent.parent
CLI_PY = REPO_ROOT / "backend" / "cli.py"
INSTALL_PS1 = REPO_ROOT / "install.ps1"


def _isolate_desktop_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Clear ambient auth env vars and redirect data/config roots into tmp_path."""
    data_root = tmp_path / "data_root"
    data_root.mkdir(parents=True, exist_ok=True)
    xdg_cfg = tmp_path / "xdg_config"
    xdg_cfg.mkdir(parents=True, exist_ok=True)
    fake_home = tmp_path / "home"
    fake_home.mkdir(parents=True, exist_ok=True)

    monkeypatch.delenv("SPLITCH_API_KEY", raising=False)
    monkeypatch.delenv("SPLITCH_DATA_DIR", raising=False)
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(data_root))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_cfg))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    return data_root


def _write_desktop_json(data_root: Path, *, mode: str, router_url: str) -> None:
    (data_root / "desktop.json").write_text(
        json.dumps({"mode": mode, "router_url": router_url}),
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# WF-1: Tray Auto-Auth Against Local Auto-Generated Router Key
# ---------------------------------------------------------------------------


def test_resolve_desktop_api_key_reads_local_router_api_key_file_default_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_root = _isolate_desktop_env(tmp_path, monkeypatch)
    _write_desktop_json(data_root, mode="local", router_url="https://127.0.0.1:8080")
    key_file = data_root / "data" / "router_api_key.key"
    key_file.parent.mkdir(parents=True, exist_ok=True)
    key_file.write_text("spl-local-key-123\n", encoding="utf-8")

    assert resolve_desktop_api_key() == "spl-local-key-123"


def test_resolve_desktop_api_key_reads_splitch_data_dir_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_root = _isolate_desktop_env(tmp_path, monkeypatch)
    _write_desktop_json(data_root, mode="local", router_url="https://127.0.0.1:8080")
    custom_data = tmp_path / "custom_data"
    custom_data.mkdir(parents=True, exist_ok=True)
    (custom_data / "router_api_key.key").write_text("spl-custom-dir-456\n", encoding="utf-8")
    monkeypatch.setenv("SPLITCH_DATA_DIR", str(custom_data))

    assert resolve_desktop_api_key() == "spl-custom-dir-456"


@pytest.mark.parametrize(
    "router_url",
    [
        "http://127.0.0.1:8080",
        "https://localhost:8080",
        "https://[::1]:8080",
    ],
)
def test_resolve_desktop_api_key_loopback_url_reads_local_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, router_url: str
) -> None:
    data_root = _isolate_desktop_env(tmp_path, monkeypatch)
    _write_desktop_json(data_root, mode="remote", router_url=router_url)
    key_file = data_root / "data" / "router_api_key.key"
    key_file.parent.mkdir(parents=True, exist_ok=True)
    key_file.write_text("spl-loopback-key\n", encoding="utf-8")

    assert resolve_desktop_api_key() == "spl-loopback-key"


def test_resolve_desktop_api_key_does_not_return_local_key_for_remote_router(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_root = _isolate_desktop_env(tmp_path, monkeypatch)
    _write_desktop_json(data_root, mode="remote", router_url="https://192.0.2.50:8080")
    key_file = data_root / "data" / "router_api_key.key"
    key_file.parent.mkdir(parents=True, exist_ok=True)
    key_file.write_text("spl-secret-local-999\n", encoding="utf-8")

    assert resolve_desktop_api_key() == ""


def test_resolve_desktop_api_key_missing_desktop_json_defaults_local(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_root = _isolate_desktop_env(tmp_path, monkeypatch)
    key_file = data_root / "data" / "router_api_key.key"
    key_file.parent.mkdir(parents=True, exist_ok=True)
    key_file.write_text("spl-default-local\n", encoding="utf-8")

    assert resolve_desktop_api_key() == "spl-default-local"


def test_resolve_desktop_api_key_env_and_tray_env_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_root = _isolate_desktop_env(tmp_path, monkeypatch)
    _write_desktop_json(data_root, mode="local", router_url="https://127.0.0.1:8080")
    key_file = data_root / "data" / "router_api_key.key"
    key_file.parent.mkdir(parents=True, exist_ok=True)
    key_file.write_text("from-key-file\n", encoding="utf-8")

    tray_env = tmp_path / "xdg_config" / "splitch" / "tray.env"
    tray_env.parent.mkdir(parents=True, exist_ok=True)
    tray_env.write_text("SPLITCH_API_KEY=from-tray-env\n", encoding="utf-8")
    assert resolve_desktop_api_key() == "from-tray-env"

    monkeypatch.setenv("SPLITCH_API_KEY", "from-env")
    assert resolve_desktop_api_key() == "from-env"


# ---------------------------------------------------------------------------
# WF-2: Local splitch-agent Logging & pythonw.exe Guard
# ---------------------------------------------------------------------------


def _agent_args() -> argparse.Namespace:
    return argparse.Namespace(
        agent_port=8090,
        behind_proxy=False,
        enable_tools=False,
        workspace=None,
    )


def test_build_local_agent_cmd_swaps_pythonw_for_sibling_python_on_win32(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scripts_dir = tmp_path / ".venv" / "Scripts"
    scripts_dir.mkdir(parents=True)
    pyw = scripts_dir / "pythonw.exe"
    py = scripts_dir / "python.exe"
    pyw.write_bytes(b"")
    py.write_bytes(b"")

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.setattr(sys, "executable", str(pyw))

    cmd = cli._build_local_agent_cmd(_agent_args(), "http://127.0.0.1:8081", {})
    assert cmd[0] == str(py)


def test_build_local_agent_cmd_preserves_pythonw_when_no_sibling_python_on_win32(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scripts_dir = tmp_path / ".venv" / "Scripts"
    scripts_dir.mkdir(parents=True)
    pyw = scripts_dir / "pythonw.exe"
    pyw.write_bytes(b"")

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.setattr(sys, "executable", str(pyw))

    cmd = cli._build_local_agent_cmd(_agent_args(), "http://127.0.0.1:8081", {})
    assert cmd[0] == str(pyw)


def test_build_local_agent_cmd_preserves_pythonw_on_non_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scripts_dir = tmp_path / ".venv" / "Scripts"
    scripts_dir.mkdir(parents=True)
    pyw = scripts_dir / "pythonw.exe"
    py = scripts_dir / "python.exe"
    pyw.write_bytes(b"")
    py.write_bytes(b"")

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.setattr(sys, "executable", str(pyw))

    cmd = cli._build_local_agent_cmd(_agent_args(), "http://127.0.0.1:8081", {})
    assert cmd[0] == str(pyw)


def test_cmd_up_logs_agent_output_and_checks_early_exit() -> None:
    src = CLI_PY.read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(CLI_PY))
    cmd_up_node = next(
        (n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_cmd_up"),
        None,
    )
    assert cmd_up_node is not None, "_cmd_up not found in backend/cli.py"

    seg = ast.get_source_segment(src, cmd_up_node) or ""
    assert "logs" in seg and "agent.log" in seg, (
        "_cmd_up must open agent.log inside <data_root>/logs/"
    )

    popen_calls = [
        node
        for node in ast.walk(cmd_up_node)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "popen_hidden"
    ]
    assert popen_calls, "_cmd_up must launch local agent via popen_hidden"
    kw_names = {kw.arg for kw in popen_calls[0].keywords if kw.arg}
    assert "stdout" in kw_names and "stderr" in kw_names, (
        "popen_hidden in _cmd_up must pass stdout= and stderr="
    )

    poll_calls = [
        node
        for node in ast.walk(cmd_up_node)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "poll"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "agent_proc"
    ]
    assert poll_calls, "_cmd_up must check agent_proc.poll() for early-exit diagnostics"


# ---------------------------------------------------------------------------
# WF-3: Windows Git Detection (backend/shared/updater.py & install.ps1)
# ---------------------------------------------------------------------------


def test_find_git_bin_prefers_shutil_which(monkeypatch: pytest.MonkeyPatch) -> None:
    from backend.shared.updater import _find_git_bin

    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/git" if name == "git" else None)
    assert _find_git_bin() == "/usr/bin/git"


@pytest.mark.parametrize(
    ("env_var", "rel_path"),
    [
        ("ProgramFiles", Path("Git") / "cmd" / "git.exe"),
        ("ProgramFiles(x86)", Path("Git") / "cmd" / "git.exe"),
        ("LOCALAPPDATA", Path("Programs") / "Git" / "cmd" / "git.exe"),
    ],
)
def test_find_git_bin_win32_probes_standard_locations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    env_var: str,
    rel_path: Path,
) -> None:
    from backend.shared.updater import _find_git_bin

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(shutil, "which", lambda name: None)
    empty_dir = tmp_path / "_empty"
    for var in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        monkeypatch.setenv(var, str(empty_dir))

    monkeypatch.setenv(env_var, str(tmp_path))
    git_exe = tmp_path / rel_path
    git_exe.parent.mkdir(parents=True, exist_ok=True)
    git_exe.write_bytes(b"")

    assert _find_git_bin() == str(git_exe)


def test_find_git_bin_non_windows_returns_none_when_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from backend.shared.updater import _find_git_bin

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setenv("ProgramFiles", str(tmp_path))
    git_exe = tmp_path / "Git" / "cmd" / "git.exe"
    git_exe.parent.mkdir(parents=True, exist_ok=True)
    git_exe.write_bytes(b"")

    assert _find_git_bin() is None


def test_install_ps1_defines_resolve_git_exe_and_upgrades_archive_install() -> None:
    ps1 = INSTALL_PS1.read_text(encoding="utf-8")

    assert re.search(r"(?m)^\s*function\s+Resolve-GitExe\b", ps1), (
        "install.ps1 must define Resolve-GitExe"
    )
    assert "Get-Command git" in ps1
    assert "ProgramFiles" in ps1
    assert "ProgramFiles(x86)" in ps1
    assert "LOCALAPPDATA" in ps1
    assert r"Git\cmd\git.exe" in ps1
    assert re.search(r"archive", ps1, re.IGNORECASE) and re.search(
        r"upgrad|re-?clon|convert", ps1, re.IGNORECASE
    ), "install.ps1 must upgrade prior archive installs without .git when Git is available"


# ---------------------------------------------------------------------------
# WF-4 & WF-5: uv Trampoline Verification & Tray Auto-Start (install.ps1)
# ---------------------------------------------------------------------------


def test_install_ps1_smoke_tests_shim_and_falls_back_to_stdlib_venv() -> None:
    ps1 = INSTALL_PS1.read_text(encoding="utf-8")

    assert re.search(r"\$ShimPath\b[^\r\n]*\bversion\b", ps1), (
        "install.ps1 must smoke-test `$ShimPath version`"
    )
    assert "$LASTEXITCODE -eq 0" in ps1 or "$LASTEXITCODE -ne 0" in ps1
    assert re.search(r"python\s+find", ps1), (
        "install.ps1 must fall back to concrete `uv python find`"
    )
    assert re.search(r"(?m)^\s*function\s+Resolve-ConcreteUvPython\b", ps1)
    assert re.search(r"(?m)^\s*function\s+Invoke-StdlibVenvFallback\b", ps1)
    assert "ReparsePoint" in ps1
    assert "-m venv" in ps1
    assert "pip install --python" in ps1


def test_install_ps1_stops_processes_before_removing_app_dir() -> None:
    ps1 = INSTALL_PS1.read_text(encoding="utf-8")
    upgrade_idx = ps1.find("Upgrading prior archive installation")
    assert upgrade_idx != -1
    upgrade_block = ps1[upgrade_idx : upgrade_idx + 260]
    assert "Stop-SplitchProcesses $AppDir" in upgrade_block
    assert upgrade_block.index("Stop-SplitchProcesses $AppDir") < upgrade_block.index(
        "Remove-Item -Recurse -Force $AppDir"
    )


def test_install_ps1_auto_launches_tray_hidden_on_standalone_install() -> None:
    ps1 = INSTALL_PS1.read_text(encoding="utf-8")

    assert re.search(
        r"-not\s+\$AgentOnly\s+-and\s+-not\s+\$NoDesktop\s+-and\s+-not\s+\$Join",
        ps1,
    ), "install.ps1 must guard tray auto-launch with `-not $AgentOnly -and -not $NoDesktop -and -not $Join`"
    assert re.search(r"-WindowStyle\s+Hidden", ps1), (
        "install.ps1 must launch splitch tray with `-WindowStyle Hidden`"
    )
    assert re.search(r"\btray\b", ps1), "install.ps1 must invoke `tray`"


def test_desktop_shortcuts_recreate_endpoint_headless_and_desktop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient

    from backend.router import app as router_app

    _isolate_desktop_env(tmp_path, monkeypatch)
    monkeypatch.setenv("SPLITCH_NO_DESKTOP", "1")
    client = TestClient(router_app.app)

    r_headless = client.post("/api/desktop/shortcuts/recreate")
    assert r_headless.status_code == 400
    assert "headless" in r_headless.json()["detail"].lower()

    monkeypatch.delenv("SPLITCH_NO_DESKTOP", raising=False)
    monkeypatch.setenv("DISPLAY", ":99")
    r_patch = client.patch("/api/desktop/config", json={"desktop_icon": False})
    assert r_patch.status_code == 200
    assert r_patch.json()["desktop_icon"] is False

    r_recreate = client.post("/api/desktop/shortcuts/recreate")
    assert r_recreate.status_code == 200
    body = r_recreate.json()
    assert body["ok"] is True
    assert body["desktop_icon"] is True
    assert isinstance(body["created"], list)


def test_cmd_up_prefers_cluster_ca_pem_over_leaf_router_crt() -> None:
    src = CLI_PY.read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(CLI_PY))
    cmd_up_node = next(
        (n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_cmd_up"),
        None,
    )
    assert cmd_up_node is not None
    seg = ast.get_source_segment(src, cmd_up_node) or ""
    assert "cluster-ca.pem" in seg, (
        "_cmd_up must resolve sibling cluster-ca.pem for SPLITCH_CA_BUNDLE instead of leaf router.crt"
    )
    assert "_maybe_start_local_llama_server" in seg, (
        "_cmd_up must auto-start managed llama-server when no local engine is listening"
    )


def test_maybe_start_local_llama_server_skips_when_disabled_or_remote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SPLITCH_NO_AUTO_ENGINE", "1")
    proc, fh = cli._maybe_start_local_llama_server("http://127.0.0.1:8081", tmp_path)
    assert proc is None and fh is None

    monkeypatch.delenv("SPLITCH_NO_AUTO_ENGINE", raising=False)
    proc2, fh2 = cli._maybe_start_local_llama_server("http://192.0.2.50:8081", tmp_path)
    assert proc2 is None and fh2 is None


def test_maybe_start_local_llama_server_skips_when_port_already_listening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import socket

    monkeypatch.delenv("SPLITCH_NO_AUTO_ENGINE", raising=False)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        proc, fh = cli._maybe_start_local_llama_server(f"http://127.0.0.1:{port}", tmp_path)
        assert proc is None and fh is None


def test_engines_resets_windows_dir_acls_after_swap_and_cli_catches_oserror() -> None:
    engines_src = (REPO_ROOT / "backend" / "shared" / "engines.py").read_text(encoding="utf-8")
    assert "def _reset_windows_dir_acls(" in engines_src
    assert '"/reset"' in engines_src
    assert engines_src.count("_reset_windows_dir_acls(managed_dir)") >= 2

    cli_src = CLI_PY.read_text(encoding="utf-8")
    tree = ast.parse(cli_src, filename=str(CLI_PY))
    fn = next(
        (n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_resolve_local_llama_binary"),
        None,
    )
    assert fn is not None
    seg = ast.get_source_segment(cli_src, fn) or ""
    assert "except OSError" in seg


def test_loopback_port_precheck_skips_closed_and_allows_open() -> None:
    import socket

    from backend.shared.loopback import is_loopback_url_listening, listening_loopback_ports

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        open_port = srv.getsockname()[1]
        ports = listening_loopback_ports()
        if ports is not None:
            assert open_port in ports
            assert is_loopback_url_listening(f"http://127.0.0.1:{open_port}", ports) is True
        # None falls back safely to probing directly
        assert is_loopback_url_listening("http://127.0.0.1:1", None) is True
        # Non-loopback URLs always return True
        assert is_loopback_url_listening("http://192.0.2.50:8081", set()) is True
        # Closed loopback port is skipped
        assert is_loopback_url_listening("http://127.0.0.1:65534", {open_port}) is False
