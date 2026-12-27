"""Spec-first independent verification tests for v0.74.0 Windows & Installer Hardening (WI-1..WI-5).

Follows AGENTS.md §4 strictly:
- Zero standard-lib mock imports or usage.
- Zero monkeypatch.setattr on internal backend.* functions/methods (only runtime
  config/env constants and true OS/stream/network boundaries).
"""

from __future__ import annotations

import ast
import io
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from backend.shared.engines import EngineBinaryInfo, detect_installed_engines
from backend.shared.runtime_manifest import PINNED_NODE_SHA256, PINNED_NODE_VERSION

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_DIR = REPO_ROOT / "backend"
INSTALL_SH = REPO_ROOT / "install.sh"
INSTALL_PS1 = REPO_ROOT / "install.ps1"

EXPECTED_NODE_PLATFORMS = {
    "linux-x64",
    "linux-arm64",
    "darwin-x64",
    "darwin-arm64",
    "win-x64",
    "win-arm64",
}

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_CREATE_NO_WINDOW = 0x08000000
_STARTF_USESHOWWINDOW = 1


# ---------------------------------------------------------------------------
# Helpers for fake OS subprocess boundary classes on non-Windows hosts
# ---------------------------------------------------------------------------


class _FakeStartupInfo:
    def __init__(self) -> None:
        self.dwFlags = 0
        self.wShowWindow = -1


def _install_fake_win_subprocess_attrs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Expose Windows-only subprocess constants/types when testing win32 code paths on POSIX."""
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", _CREATE_NO_WINDOW, raising=False)
    monkeypatch.setattr(subprocess, "STARTF_USESHOWWINDOW", _STARTF_USESHOWWINDOW, raising=False)
    monkeypatch.setattr(subprocess, "STARTUPINFO", _FakeStartupInfo, raising=False)


# ---------------------------------------------------------------------------
# WI-1: Zero Flashing cmd.exe Windows (backend/shared/subproc.py)
# ---------------------------------------------------------------------------


def test_win_subprocess_kwargs_non_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    from backend.shared.subproc import win_subprocess_kwargs

    monkeypatch.setattr(sys, "platform", "linux")
    assert win_subprocess_kwargs() == {}


def test_win_subprocess_kwargs_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    from backend.shared.subproc import win_subprocess_kwargs

    _install_fake_win_subprocess_attrs(monkeypatch)
    kwargs = win_subprocess_kwargs()
    assert isinstance(kwargs, dict)
    assert "creationflags" in kwargs
    assert kwargs["creationflags"] & _CREATE_NO_WINDOW
    si = kwargs.get("startupinfo")
    assert si is not None
    assert si.dwFlags & _STARTF_USESHOWWINDOW
    assert si.wShowWindow == 0


def test_run_hidden_non_windows_executes_real_command() -> None:
    from backend.shared.subproc import run_hidden

    proc = run_hidden(
        [sys.executable, "-c", "print('hidden-run-ok')"],
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    assert proc.stdout.strip() == "hidden-run-ok"


def test_run_hidden_merges_creationflags_on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    from backend.shared.subproc import run_hidden

    _install_fake_win_subprocess_attrs(monkeypatch)
    captured: dict[str, Any] = {}

    def fake_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured["args"] = args
        captured["kwargs"] = kwargs
        return subprocess.CompletedProcess(args[0], 0, stdout="ok", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    caller_flag = 0x00000200  # e.g. CREATE_NEW_PROCESS_GROUP
    result = run_hidden(["echo", "hi"], creationflags=caller_flag, capture_output=True, text=True)
    assert result.returncode == 0
    assert captured["kwargs"]["creationflags"] & caller_flag
    assert captured["kwargs"]["creationflags"] & _CREATE_NO_WINDOW
    si = captured["kwargs"]["startupinfo"]
    assert si.dwFlags & _STARTF_USESHOWWINDOW
    assert si.wShowWindow == 0


def test_popen_hidden_non_windows_executes_real_command() -> None:
    from backend.shared.subproc import popen_hidden

    proc = popen_hidden(
        [sys.executable, "-c", "print('hidden-popen-ok')"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    out, err = proc.communicate(timeout=10)
    assert proc.returncode == 0
    assert out.strip() == "hidden-popen-ok"
    assert err == ""


def test_popen_hidden_merges_creationflags_on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    from backend.shared.subproc import popen_hidden

    _install_fake_win_subprocess_attrs(monkeypatch)
    captured: dict[str, Any] = {}

    def fake_popen(*args: Any, **kwargs: Any) -> object:
        captured["args"] = args
        captured["kwargs"] = kwargs
        return object()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    caller_flag = 0x00000200
    popen_hidden(["echo", "hi"], creationflags=caller_flag)
    assert captured["kwargs"]["creationflags"] & caller_flag
    assert captured["kwargs"]["creationflags"] & _CREATE_NO_WINDOW
    si = captured["kwargs"]["startupinfo"]
    assert si.dwFlags & _STARTF_USESHOWWINDOW
    assert si.wShowWindow == 0


def _call_uses_hidden_kwargs(node: ast.Call) -> bool:
    for kw in node.keywords:
        if kw.arg is None and isinstance(kw.value, ast.Call):
            fn = kw.value.func
            if isinstance(fn, ast.Name) and fn.id == "win_subprocess_kwargs":
                return True
            if isinstance(fn, ast.Attribute) and fn.attr == "win_subprocess_kwargs":
                return True
        if kw.arg == "creationflags":
            src = ast.unparse(kw.value)
            if "CREATE_NO_WINDOW" in src:
                return True
    return False


def test_no_raw_subprocess_run_or_popen_in_backend() -> None:
    violations: list[str] = []
    subproc_helper = (BACKEND_DIR / "shared" / "subproc.py").resolve()

    for py_file in sorted(BACKEND_DIR.rglob("*.py")):
        if py_file.resolve() == subproc_helper:
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if (
                isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name)
                and func.value.id == "subprocess"
                and func.attr in {"run", "Popen"}
                and not _call_uses_hidden_kwargs(node)
            ):
                rel = py_file.relative_to(REPO_ROOT)
                violations.append(f"{rel}:{node.lineno}: subprocess.{func.attr}(...)")

    assert not violations, (
        "Raw subprocess.run/Popen calls must use run_hidden/popen_hidden or "
        "pass **win_subprocess_kwargs() / creationflags=...CREATE_NO_WINDOW:\n"
        + "\n".join(violations)
    )


# ---------------------------------------------------------------------------
# WI-2: UTF-8 Output in backend/cli.py and install.ps1
# ---------------------------------------------------------------------------


def test_ensure_utf8_stdio_reconfigures_cp1252_streams(monkeypatch: pytest.MonkeyPatch) -> None:
    from backend.cli import ensure_utf8_stdio

    out_buf = io.BytesIO()
    err_buf = io.BytesIO()
    fake_out = io.TextIOWrapper(out_buf, encoding="cp1252", errors="strict")
    fake_err = io.TextIOWrapper(err_buf, encoding="cp1252", errors="strict")

    monkeypatch.setattr(sys, "stdout", fake_out)
    monkeypatch.setattr(sys, "stderr", fake_err)

    ensure_utf8_stdio()

    assert fake_out.encoding.lower() == "utf-8"
    assert fake_out.errors == "replace"
    assert fake_err.encoding.lower() == "utf-8"
    assert fake_err.errors == "replace"

    print("✓ ─", file=sys.stdout)
    print("✓ ─", file=sys.stderr)
    sys.stdout.flush()
    sys.stderr.flush()
    assert "✓ ─" in out_buf.getvalue().decode("utf-8")
    assert "✓ ─" in err_buf.getvalue().decode("utf-8")


def test_ensure_utf8_stdio_tolerates_streams_without_reconfigure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from backend.cli import ensure_utf8_stdio

    class _MinimalStream:
        def write(self, data: str) -> int:
            return len(data)

    monkeypatch.setattr(sys, "stdout", _MinimalStream())
    monkeypatch.setattr(sys, "stderr", _MinimalStream())
    ensure_utf8_stdio()


def test_install_ps1_sets_pythonutf8_and_clears_progress() -> None:
    text = INSTALL_PS1.read_text(encoding="utf-8")
    utf8_idx = text.find('$env:PYTHONUTF8 = "1"')
    assert utf8_idx != -1, 'install.ps1 must set $env:PYTHONUTF8 = "1"'

    progress_clear = 'Write-Progress -Activity "Splitch Installer" -Completed'
    clear_idx = text.find(progress_clear)
    assert clear_idx != -1, f"install.ps1 must call `{progress_clear}`"

    # Must appear before running child Python/uv commands (skip header comments).
    code_only = "\n".join(
        ln for ln in text.splitlines() if not ln.lstrip().startswith("#")
    )
    utf8_code_idx = code_only.find('$env:PYTHONUTF8 = "1"')
    for marker in ("& $UvBin", "uv sync"):
        idx = code_only.find(marker)
        if idx != -1:
            assert utf8_code_idx < idx, (
                f'$env:PYTHONUTF8 = "1" must appear before child command `{marker}`'
            )


# ---------------------------------------------------------------------------
# WI-3: Node.js 22 LTS Bump (runtime_manifest.py, install.sh, install.ps1)
# ---------------------------------------------------------------------------


def _version_tuple(raw: str) -> tuple[int, int, int]:
    parts = raw.split(".")
    assert len(parts) == 3, f"Expected semver X.Y.Z, got {raw!r}"
    return (int(parts[0]), int(parts[1]), int(parts[2]))


def test_pinned_node_version_is_at_least_22_22_2() -> None:
    assert _version_tuple(PINNED_NODE_VERSION) >= (22, 22, 2), (
        f"PINNED_NODE_VERSION={PINNED_NODE_VERSION!r} must be >= 22.22.2"
    )


def test_pinned_node_version_matches_installers() -> None:
    sh_text = INSTALL_SH.read_text(encoding="utf-8")
    ps1_text = INSTALL_PS1.read_text(encoding="utf-8")

    sh_match = re.search(
        r'SPLITCH_NODE_VERSION="\$\{SPLITCH_NODE_VERSION:-([0-9]+\.[0-9]+\.[0-9]+)\}"',
        sh_text,
    )
    assert sh_match, "Could not find SPLITCH_NODE_VERSION default in install.sh"
    assert sh_match.group(1) == PINNED_NODE_VERSION

    ps1_match = re.search(
        r'\$NodeVersion\s*=\s*if\s*\(\$env:SPLITCH_NODE_VERSION\)\s*\{[^}]+\}\s*else\s*\{\s*"([0-9]+\.[0-9]+\.[0-9]+)"\s*\}',
        ps1_text,
    )
    assert ps1_match, "Could not find $NodeVersion default in install.ps1"
    assert ps1_match.group(1) == PINNED_NODE_VERSION


def test_pinned_node_sha256_all_six_platforms_valid_and_synced() -> None:
    assert len(PINNED_NODE_SHA256) == 6
    sh_text = INSTALL_SH.read_text(encoding="utf-8")
    ps1_text = INSTALL_PS1.read_text(encoding="utf-8")

    found_platforms: set[str] = set()
    for archive, digest in PINNED_NODE_SHA256.items():
        assert PINNED_NODE_VERSION in archive, (
            f"Archive {archive!r} does not match PINNED_NODE_VERSION={PINNED_NODE_VERSION!r}"
        )
        assert _SHA256_RE.match(digest), (
            f"Digest for {archive!r} must be 64 lowercase hex chars, got {digest!r}"
        )
        for plat in EXPECTED_NODE_PLATFORMS:
            if f"-{plat}" in archive:
                found_platforms.add(plat)
                if plat.startswith("win-"):
                    assert digest in ps1_text, (
                        f"SHA-256 for {archive!r} ({digest}) missing from install.ps1"
                    )
                else:
                    assert digest in sh_text, (
                        f"SHA-256 for {archive!r} ({digest}) missing from install.sh"
                    )

    assert found_platforms == EXPECTED_NODE_PLATFORMS


# ---------------------------------------------------------------------------
# WI-4: Windows Engine Dedup & Honest Doctor Diagnostics
# ---------------------------------------------------------------------------


def test_detect_installed_engines_dedups_case_variant_shim_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_root = tmp_path / "data"
    managed_dir = data_root / "engines" / "llama.cpp"
    managed_dir.mkdir(parents=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()

    # Real minimal executable script so _run_cmd returns a version line.
    managed_bin = managed_dir / "llama-server"
    managed_bin.write_text("#!/usr/bin/env sh\necho 'version: 13581 (abc1234)'\n", encoding="utf-8")
    managed_bin.chmod(0o755)

    shim_lower = bin_dir / "llama-server.cmd"
    shim_upper = bin_dir / "llama-server.CMD"
    shim_lower.write_text("#!/usr/bin/env sh\necho 'version: 13581 (abc1234)'\n", encoding="utf-8")
    shim_lower.chmod(0o755)

    (data_root / "engine_meta.json").write_text(
        json.dumps(
            {
                "backend": "vulkan",
                "tag": "b13581",
                "shim_path": str(shim_upper),
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(data_root))
    # Simulate case-insensitive Windows os.path.normcase behavior on POSIX.
    monkeypatch.setattr(os.path, "normcase", lambda p: str(p).lower())

    orig_which = shutil.which

    def fake_which(name: str) -> str | None:
        if name == "llama-server":
            return str(shim_lower)
        if name == "ollama":
            return None
        return orig_which(name)

    monkeypatch.setattr(shutil, "which", fake_which)

    engines = detect_installed_engines()
    llama_entries = [e for e in engines if e.engine == "llama.cpp"]
    assert len(llama_entries) == 1, f"Expected 1 deduplicated llama.cpp entry, got: {llama_entries}"
    assert llama_entries[0].managed is True


@pytest.mark.parametrize("engine_name", ["llama.cpp", "ollama"])
def test_probe_local_engines_idle_installed_returns_info(
    engine_name: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from backend.shared.updater import _probe_local_engines

    def fail_connect(*args: Any, **kwargs: Any) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(httpx, "get", fail_connect)

    installed = [
        EngineBinaryInfo(
            engine=engine_name,
            path="/fake/bin/" + engine_name,
            version="1.0.0",
            managed=True,
            backend="vulkan",
        )
    ]
    check = _probe_local_engines(installed_engines=installed)
    assert check.status == "info"
    summary_l = check.summary.lower()
    assert "idle" in summary_l or "installed" in summary_l


@pytest.mark.parametrize("installed", [None, []])
def test_probe_local_engines_none_installed_returns_warn(
    installed: list[EngineBinaryInfo] | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from backend.shared.updater import _probe_local_engines

    def fail_connect(*args: Any, **kwargs: Any) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(httpx, "get", fail_connect)

    check = _probe_local_engines(installed_engines=installed)
    assert check.status == "warn"


@pytest.mark.parametrize(
    ("backend", "expected_label"),
    [("vulkan", "vulkan"), ("sycl", "sycl")],
)
def test_detect_accelerator_reports_vulkan_or_sycl_when_no_nvidia_or_rocm(
    backend: str,
    expected_label: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from backend.shared.updater import _detect_accelerator

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(shutil, "which", lambda _name: None)

    installed = [
        EngineBinaryInfo(
            engine="llama.cpp",
            path="/fake/llama-server",
            version="b13581",
            managed=True,
            backend=backend,
        )
    ]
    check = _detect_accelerator(installed_engines=installed)
    summary_l = check.summary.lower()
    assert expected_label in summary_l
    assert "cpu-only host" not in summary_l


# ---------------------------------------------------------------------------
# WI-5: Pre-Install Space Check, Dependency Consent Gate & Rollback
# ---------------------------------------------------------------------------


def test_install_sh_contains_consent_space_and_rollback_contracts() -> None:
    text = INSTALL_SH.read_text(encoding="utf-8")
    assert "--yes" in text
    assert "SPLITCH_YES" in text
    assert "rollback_install" in text
    # Safety margin / disk space calculation + upfront dependency summary
    assert re.search(r"500", text), "install.sh must include 500 MB disk-space safety margin"
    assert re.search(r"\bdf\b", text), "install.sh must check free disk space via df"
    assert re.search(r"python|uv", text, re.IGNORECASE)


def test_install_ps1_contains_consent_space_and_rollback_contracts() -> None:
    text = INSTALL_PS1.read_text(encoding="utf-8")
    assert "[switch]$Yes" in text or "$Yes" in text
    assert "SPLITCH_YES" in text
    assert "Invoke-InstallRollback" in text
    assert re.search(r"500", text), "install.ps1 must include 500 MB disk-space safety margin"
    assert re.search(r"Get-PSDrive|DriveInfo|Free", text, re.IGNORECASE)


def test_install_sh_declined_consent_creates_no_files(tmp_path: Path) -> None:
    data_root = tmp_path / "data"
    app_dir = tmp_path / "app"
    bin_dir = tmp_path / "bin"

    env = os.environ.copy()
    env.update(
        {
            "SPLITCH_DATA_ROOT": str(data_root),
            "SPLITCH_HOME": str(app_dir),
            "SPLITCH_BIN_DIR": str(bin_dir),
            "SPLITCH_YES": "0",
        }
    )

    proc = subprocess.run(
        ["sh", str(INSTALL_SH), "--local"],
        input="n\n",
        text=True,
        capture_output=True,
        env=env,
        cwd=str(REPO_ROOT),
        timeout=30,
        check=False,
    )
    # Whether declined interactively or rejected due to non-TTY without --yes,
    # zero files may be created inside app_dir.
    assert not app_dir.exists() or not any(app_dir.iterdir()), (
        f"Declined install must leave {app_dir} empty; rc={proc.returncode}, "
        f"stdout={proc.stdout!r}, stderr={proc.stderr!r}"
    )


def test_all_async_subprocesses_pass_win_async_subprocess_kwargs() -> None:
    """Every cross-platform asyncio.create_subprocess_{exec,shell} in backend/ must unpack win_async_subprocess_kwargs()."""
    posix_only_commands = {"systemctl", "launchctl"}
    posix_only_files = {"mlx_routes.py"}
    offenders: list[str] = []

    for py_file in sorted(BACKEND_DIR.rglob("*.py")):
        if py_file.name in posix_only_files:
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if not (
                isinstance(func, ast.Attribute)
                and func.attr in ("create_subprocess_exec", "create_subprocess_shell")
            ):
                continue
            if (
                node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
                and node.args[0].value in posix_only_commands
            ):
                continue
            has_win_kwargs = any(
                kw.arg is None
                and isinstance(kw.value, ast.Call)
                and (
                    (isinstance(kw.value.func, ast.Name) and kw.value.func.id == "win_async_subprocess_kwargs")
                    or (isinstance(kw.value.func, ast.Attribute) and kw.value.func.attr == "win_async_subprocess_kwargs")
                )
                for kw in node.keywords
            )
            if not has_win_kwargs:
                rel = py_file.relative_to(REPO_ROOT)
                offenders.append(f"{rel}:{node.lineno}")

    assert not offenders, (
        "Async subprocess calls missing **win_async_subprocess_kwargs() (flashes console windows on Windows): "
        + ", ".join(offenders)
    )
