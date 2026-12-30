"""Spec-first acceptance tests for v0.91.0 Backend Modularization (AGENTS.md §4).

Verifies:
1. Package layouts for `backend/shared/engines/`, `backend/shared/updater/`,
   and `backend/cli_commands/` (with `backend/cli.py` retained as thin facade).
2. Strict <= 750-line modularity ceiling for every file in the modularized packages
   and `backend/cli.py`.
3. 100% public and tested-private symbol parity at `backend.shared.engines`,
   `backend.shared.updater`, and `backend.cli` (plus `install_llama_service` host default).
4. Zero circular imports — every submodule imports cleanly in an isolated fresh
   Python subprocess.
5. CLI entrypoint (`python -m backend.cli version`) and PyInstaller spec compatibility.
6. `scripts/check-release-gate.sh` enforcement for modularized sensitive submodule paths.
"""

from __future__ import annotations

import importlib
import inspect
import shutil
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from backend.version import __version__

REPO_ROOT = Path(__file__).resolve().parents[1]
MAX_MODULE_LINES = 750

EXPECTED_ENGINES_SUBMODULES = (
    "__init__.py",
    "models.py",
    "common.py",
    "detect.py",
    "llama.py",
    "service.py",
    "sd.py",
    "mlx_ollama.py",
    "install.py",
)

EXPECTED_UPDATER_SUBMODULES = (
    "__init__.py",
    "models.py",
    "env.py",
    "probes.py",
    "doctor.py",
    "services.py",
    "bundle.py",
    "git_ops.py",
)

EXPECTED_CLI_COMMANDS_SUBMODULES = (
    "__init__.py",
    "common.py",
    "runtime.py",
    "services.py",
    "tls.py",
    "ops.py",
    "desktop.py",
)

EXPECTED_ENGINES_SYMBOLS = (
    "EngineBackend",
    "EngineTarget",
    "LLAMA_RELEASES_API",
    "SD_RELEASES_API",
    "MLX_LM_PYPI_API",
    "LLAMA_REQUIRED_FLAGS",
    "_LOADER_ERROR_MARKERS",
    "EngineBinaryInfo",
    "EngineStatus",
    "EngineActionResult",
    "_engine_meta_path",
    "_managed_llama_dir",
    "_managed_sd_dir",
    "_sd_meta_path",
    "_managed_mlx_dir",
    "_mlx_meta_path",
    "read_mlx_engine_meta",
    "write_mlx_engine_meta",
    "read_sd_engine_meta",
    "write_sd_engine_meta",
    "read_engine_meta",
    "write_engine_meta",
    "_run_cmd",
    "_norm_os",
    "_norm_arch",
    "list_supported_backends_for_host",
    "detect_engine_hardware",
    "parse_llama_build_tag",
    "_parse_ver_tuple",
    "_find_binary_in_dir",
    "detect_installed_engines",
    "select_llama_assets",
    "fetch_latest_llama_release",
    "_compare_build_tags",
    "get_engine_status",
    "_engine_lib_env",
    "smoke_check_llama_binary",
    "smoke_check_sd_binary",
    "_stop_windows_managed_engine_procs",
    "_write_llama_shim",
    "_reset_windows_dir_acls",
    "install_llama_from_archives",
    "install_llama_service",
    "sha256_file",
    "_extract_asset_sha256",
    "_download_file",
    "select_sd_assets",
    "fetch_latest_sd_release",
    "_write_named_shim",
    "install_sd_from_archives",
    "install_or_update_engine",
    "fetch_latest_mlx_version",
    "_write_mlx_shim",
    "_install_or_update_mlx",
    "_install_or_update_ollama",
)

EXPECTED_UPDATER_SYMBOLS = (
    "CheckStatus",
    "DEFAULT_REPO_URL",
    "LEGACY_PLACEHOLDER_REPO_URLS",
    "DoctorCheck",
    "DoctorReport",
    "UpdateStatus",
    "UpdateResult",
    "_meta_path",
    "read_install_meta",
    "write_install_meta",
    "resolve_app_dir",
    "_run",
    "_find_node_bin",
    "_find_git_bin",
    "_parse_major",
    "_detect_accelerator",
    "_detect_gpu_summary",
    "_probe_local_engines",
    "_probe_local_media_engines",
    "_extract_slot_save_path_from_args",
    "_read_active_llama_exec_args",
    "_check_engine_services",
    "run_doctor",
    "_resolve_update_remote",
    "check_update",
    "_should_include_desktop_extra",
    "_dirty_entries",
    "_only_benign_drift",
    "_restore_benign_drift",
    "_uv_sync_cmd",
    "_restart_detached_process",
    "_restart_detached_agent",
    "_touch_tray_restart_stamp",
    "reconcile_os_services",
    "_WIN_ALLOWED_TASKS",
    "_build_win_task_restart_script",
    "_restart_win_scheduled_tasks",
    "_restart_active_services",
    "_rollback_git",
    "_rebuild_dashboard_bundle",
    "verify_sha256_file",
    "parse_sha256sums",
    "write_windows_update_helper",
    "_has_other_venv_python_procs",
    "_SAFE_BUNDLE_TAG_RE",
    "_MAX_BUNDLE_ZIP_BYTES",
    "_HEX_SHA_RE",
    "_perform_bundle_update",
    "_is_benign_uv_lock_error",
    "perform_update",
    "perform_rollback",
    "fix_doctor_issues",
)

EXPECTED_CLI_SYMBOLS = (
    "main",
    "ensure_utf8_stdio",
    "_ensure_std_streams",
    "_detect_local_engine",
    "_guess_lan_ip",
    "_slugify",
    "_cmd_init",
    "_uvicorn_tls_and_proxy_kwargs",
    "_enforce_auth_on_exposed_bind",
    "_ensure_local_router_keys",
    "_cmd_router",
    "_cmd_agent",
    "_build_local_agent_cmd",
    "_resolve_local_llama_binary",
    "_maybe_start_local_llama_server",
    "_MAX_LOG_BYTES",
    "_MAX_LOG_BACKUPS",
    "_rotate_log_if_large",
    "_win_register_task",
    "_cmd_service",
    "_cmd_logs",
    "_cmd_up",
    "_cmd_tls",
    "_cmd_version",
    "_cmd_bench",
    "_cmd_launch",
    "_cmd_tray",
    "_cmd_join",
    "_cmd_stop",
    "_cmd_desktop",
    "_cmd_doctor",
    "_cmd_engine",
    "_cmd_update",
    "_cmd_secret",
    "_cmd_rollback",
)


# ---------------------------------------------------------------------------
# 1. Target Package Layouts
# ---------------------------------------------------------------------------


def test_engines_package_layout() -> None:
    monolith = REPO_ROOT / "backend" / "shared" / "engines.py"
    pkg_dir = REPO_ROOT / "backend" / "shared" / "engines"

    assert not monolith.exists(), "backend/shared/engines.py monolith must be removed"
    assert pkg_dir.is_dir(), "backend/shared/engines/ package directory must exist"

    missing = [name for name in EXPECTED_ENGINES_SUBMODULES if not (pkg_dir / name).is_file()]
    assert not missing, f"Missing expected engines submodules: {missing}"


def test_updater_package_layout() -> None:
    monolith = REPO_ROOT / "backend" / "shared" / "updater.py"
    pkg_dir = REPO_ROOT / "backend" / "shared" / "updater"

    assert not monolith.exists(), "backend/shared/updater.py monolith must be removed"
    assert pkg_dir.is_dir(), "backend/shared/updater/ package directory must exist"

    missing = [name for name in EXPECTED_UPDATER_SUBMODULES if not (pkg_dir / name).is_file()]
    assert not missing, f"Missing expected updater submodules: {missing}"


def test_cli_facade_and_commands_package_layout() -> None:
    cli_file = REPO_ROOT / "backend" / "cli.py"
    pkg_dir = REPO_ROOT / "backend" / "cli_commands"

    assert cli_file.is_file(), "backend/cli.py must remain a file for PyInstaller and console_scripts"
    assert pkg_dir.is_dir(), "backend/cli_commands/ package directory must exist"

    missing = [name for name in EXPECTED_CLI_COMMANDS_SUBMODULES if not (pkg_dir / name).is_file()]
    assert not missing, f"Missing expected cli_commands submodules: {missing}"


# ---------------------------------------------------------------------------
# 2. Modularity Line-Count Ceilings (<= 750 lines per file)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("label", "pkg_rel"),
    [
        ("engines", Path("backend/shared/engines")),
        ("updater", Path("backend/shared/updater")),
        ("cli_commands", Path("backend/cli_commands")),
    ],
)
def test_modularized_package_line_ceilings(label: str, pkg_rel: Path) -> None:
    pkg_dir = REPO_ROOT / pkg_rel
    assert pkg_dir.is_dir(), f"{pkg_rel} package directory must exist"

    py_files = sorted(pkg_dir.rglob("*.py"))
    assert py_files, f"{pkg_rel} must contain Python modules"

    violations: list[str] = []
    for path in py_files:
        line_count = len(path.read_text(encoding="utf-8").splitlines())
        if line_count > MAX_MODULE_LINES:
            rel = path.relative_to(REPO_ROOT)
            violations.append(f"{rel}: {line_count} lines (max {MAX_MODULE_LINES})")

    assert not violations, f"{label} line-count ceiling violations:\n" + "\n".join(violations)


def test_cli_entrypoint_line_ceiling() -> None:
    cli_file = REPO_ROOT / "backend" / "cli.py"
    assert cli_file.is_file()
    line_count = len(cli_file.read_text(encoding="utf-8").splitlines())
    assert line_count <= MAX_MODULE_LINES, (
        f"backend/cli.py has {line_count} lines (max {MAX_MODULE_LINES})"
    )


# ---------------------------------------------------------------------------
# 3. 100% Public & Tested-Private Symbol Parity
# ---------------------------------------------------------------------------


def test_engines_symbol_parity_and_signature() -> None:
    mod = importlib.import_module("backend.shared.engines")
    missing = [name for name in EXPECTED_ENGINES_SYMBOLS if not hasattr(mod, name)]
    assert not missing, f"backend.shared.engines missing symbols: {missing}"

    sig = inspect.signature(mod.install_llama_service)
    assert "host" in sig.parameters, "install_llama_service must accept 'host' parameter"
    assert sig.parameters["host"].default == "127.0.0.1"


def test_updater_symbol_parity() -> None:
    mod = importlib.import_module("backend.shared.updater")
    missing = [name for name in EXPECTED_UPDATER_SYMBOLS if not hasattr(mod, name)]
    assert not missing, f"backend.shared.updater missing symbols: {missing}"


def test_cli_symbol_parity() -> None:
    mod = importlib.import_module("backend.cli")
    missing = [name for name in EXPECTED_CLI_SYMBOLS if not hasattr(mod, name)]
    assert not missing, f"backend.cli missing symbols: {missing}"


# ---------------------------------------------------------------------------
# 4. Zero Circular Imports & Isolated Fresh Submodule Importability
# ---------------------------------------------------------------------------


def _import_in_fresh_python(module_name: str) -> tuple[str, int, str]:
    proc = subprocess.run(
        [sys.executable, "-c", f"import {module_name}"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    return module_name, proc.returncode, (proc.stderr or proc.stdout).strip()


def _discover_package_module_names(pkg_rel: Path, pkg_import: str) -> list[str]:
    pkg_dir = REPO_ROOT / pkg_rel
    assert pkg_dir.is_dir(), f"{pkg_rel} package directory must exist"

    modules = [pkg_import]
    for path in sorted(pkg_dir.rglob("*.py")):
        if path.name == "__init__.py":
            continue
        rel_parts = path.relative_to(pkg_dir).with_suffix("").parts
        modules.append(".".join((pkg_import, *rel_parts)))
    return modules


@pytest.mark.parametrize(
    ("pkg_rel", "pkg_import"),
    [
        (Path("backend/shared/engines"), "backend.shared.engines"),
        (Path("backend/shared/updater"), "backend.shared.updater"),
        (Path("backend/cli_commands"), "backend.cli_commands"),
    ],
)
def test_submodules_import_cleanly_in_isolated_subprocesses(
    pkg_rel: Path,
    pkg_import: str,
) -> None:
    module_names = _discover_package_module_names(pkg_rel, pkg_import)
    assert len(module_names) > 1, f"{pkg_rel} must expose submodules beyond __init__.py"

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_import_in_fresh_python, module_names))

    failures = [
        f"{name} (exit {rc}): {err}"
        for name, rc, err in results
        if rc != 0
    ]
    assert not failures, "Submodule fresh-import failures:\n" + "\n".join(failures)


# ---------------------------------------------------------------------------
# 5. CLI Entrypoint & PyInstaller Compatibility
# ---------------------------------------------------------------------------


def test_cli_entrypoint_and_pyinstaller_compatibility() -> None:
    cli_file = REPO_ROOT / "backend" / "cli.py"
    spec_file = REPO_ROOT / "infra" / "windows" / "splitch.spec"
    pyproject_file = REPO_ROOT / "pyproject.toml"

    assert cli_file.is_file(), "backend/cli.py must exist as a file"
    assert spec_file.is_file(), "infra/windows/splitch.spec must exist"
    spec_text = spec_file.read_text(encoding="utf-8")
    assert '"backend" / "cli.py"' in spec_text or "backend/cli.py" in spec_text, (
        "infra/windows/splitch.spec must reference backend/cli.py"
    )
    pyproject_text = pyproject_file.read_text(encoding="utf-8")
    assert 'splitch = "backend.cli:main"' in pyproject_text

    proc = subprocess.run(
        [sys.executable, "-m", "backend.cli", "version"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"python -m backend.cli version failed: {proc.stderr}"
    assert __version__ in proc.stdout, (
        f"Expected version {__version__!r} in stdout, got: {proc.stdout!r}"
    )


def test_write_mlx_shim_resolves_existing_mlx_server(tmp_path: Path) -> None:
    """Ensure `_write_mlx_shim` resolves `backend/shared/mlx_server.py` after package split."""
    from backend.shared.engines import _write_mlx_shim

    expected_server = (REPO_ROOT / "backend" / "shared" / "mlx_server.py").resolve()
    assert expected_server.is_file(), f"Expected MLX server script at {expected_server}"

    venv_py = tmp_path / "venv" / "bin" / "python"
    bin_dir = tmp_path / "bin"
    shim = _write_mlx_shim(venv_py, bin_dir)

    assert shim == bin_dir / "splitch-mlx-server"
    assert shim.is_file()
    if sys.platform != "win32":
        assert shim.stat().st_mode & stat.S_IXUSR

    content = shim.read_text(encoding="utf-8")
    assert f'exec "{venv_py}" "{expected_server}" "$@"' in content

    sh_bin = shutil.which("sh")
    if sh_bin:
        syntax = subprocess.run(
            [sh_bin, "-n", str(shim)],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert syntax.returncode == 0, f"Generated MLX shim failed sh -n: {syntax.stderr}"


# ---------------------------------------------------------------------------
# 6. Security Release Gate (`scripts/check-release-gate.sh`) Enforcement
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )


def _init_gate_test_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "gate_repo"
    repo.mkdir()
    src_script = REPO_ROOT / "scripts" / "check-release-gate.sh"
    dst_script = repo / "scripts" / "check-release-gate.sh"
    dst_script.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src_script, dst_script)

    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Spec Verifier")
    _git(repo, "config", "user.email", "verifier@example.com")
    _git(repo, "add", "scripts/check-release-gate.sh")
    _git(repo, "commit", "-m", "chore: initial baseline")
    _git(repo, "checkout", "-b", "dev")
    return repo


@pytest.mark.parametrize(
    "sensitive_rel_path",
    [
        "backend/shared/updater/git_ops.py",
        "backend/shared/engines/install.py",
        "backend/cli_commands/tls.py",
        "backend/cli_commands/secrets.py",
    ],
)
def test_release_gate_enforces_review_on_modularized_sensitive_submodules(
    tmp_path: Path,
    sensitive_rel_path: str,
) -> None:
    repo = _init_gate_test_repo(tmp_path)
    target = repo / sensitive_rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("# sensitive modularized submodule\nVALUE = 1\n", encoding="utf-8")

    _git(repo, "add", sensitive_rel_path)
    _git(repo, "commit", "-m", f"refactor: touch {sensitive_rel_path}")

    # Without Reviewed-By: must be BLOCKED specifically as a security-sensitive path.
    blocked = subprocess.run(
        ["sh", "scripts/check-release-gate.sh", "main"],
        cwd=repo,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert blocked.returncode != 0, (
        f"Expected release gate to block unreviewed change to {sensitive_rel_path}"
    )
    assert "BLOCKED" in blocked.stderr
    assert "Security-sensitive paths changed" in blocked.stderr, (
        f"Gate did not classify {sensitive_rel_path} as security-sensitive.\n"
        f"stdout: {blocked.stdout}\nstderr: {blocked.stderr}"
    )
    assert sensitive_rel_path in blocked.stderr

    # With a commit carrying Reviewed-By: covering the sensitive change, must pass.
    _git(
        repo,
        "commit",
        "--allow-empty",
        "-m",
        "chore: record review\n\nReviewed-By: independent-spec-verifier",
    )
    allowed = subprocess.run(
        ["sh", "scripts/check-release-gate.sh", "main"],
        cwd=repo,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert allowed.returncode == 0, (
        f"Expected release gate to allow reviewed change to {sensitive_rel_path}.\n"
        f"stdout: {allowed.stdout}\nstderr: {allowed.stderr}"
    )
    assert "Sensitive paths modified and review recorded" in allowed.stdout
