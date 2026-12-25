"""Independent verification suite for Splitch S1 (breadcrumb, frozen uv sync, doctor, KV guard)."""

from __future__ import annotations

import json
import os
import plistlib
import shlex
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from backend.agent.engine_config_routes import apply_engine_runtime_config
from backend.router.config import default_data_root
from backend.shared.breadcrumb import (
    _parse_shim_app_dir,
    breadcrumb_path,
    discover_install,
    read_breadcrumb,
    write_breadcrumb,
)
from backend.shared.models import EngineRuntimeConfig
from backend.shared.updater import (
    _check_engine_services,
    _only_benign_drift,
    _uv_sync_cmd,
    check_update,
    fix_doctor_issues,
    perform_update,
    write_install_meta,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.setdefault("GIT_AUTHOR_NAME", "Splitch Verifier")
    env.setdefault("GIT_AUTHOR_EMAIL", "verifier@example.com")
    env.setdefault("GIT_COMMITTER_NAME", "Splitch Verifier")
    env.setdefault("GIT_COMMITTER_EMAIL", "verifier@example.com")
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )


def _make_fake_app(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / "pyproject.toml").write_text('[project]\nname = "splitch"\nversion = "0.71.1"\n', encoding="utf-8")
    return path.resolve()


def _init_git_remote_and_clone(tmp_path: Path) -> tuple[Path, Path]:
    bare = tmp_path / "remote.git"
    _git(tmp_path, "init", "--bare", str(bare))

    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-b", "main")
    (seed / "pyproject.toml").write_text('[project]\nname = "splitch"\nversion = "0.71.1"\n', encoding="utf-8")
    (seed / "uv.lock").write_text('version = 1\n\n[[package]]\nname = "splitch"\nversion = "0.71.1"\n', encoding="utf-8")
    (seed / "install.sh").write_text("#!/usr/bin/env sh\necho ok\n", encoding="utf-8")
    (seed / "backend").mkdir()
    (seed / "backend" / "version.py").write_text('__version__ = "0.71.1"\n', encoding="utf-8")
    (seed / "dashboard" / "dist").mkdir(parents=True)
    (seed / "dashboard" / "dist" / "index.html").write_text("<html></html>\n", encoding="utf-8")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-m", "initial")
    _git(seed, "remote", "add", "origin", str(bare))
    _git(seed, "push", "-u", "origin", "main")

    clone = tmp_path / "app_clone"
    _git(tmp_path, "clone", "--branch", "main", str(bare), str(clone))
    _git(clone, "config", "core.fileMode", "true")
    return bare, clone


# ---------------------------------------------------------------------------
# 1. Canonical per-user breadcrumb & 6-step discover_install()
# ---------------------------------------------------------------------------


def test_breadcrumb_path_posix_and_windows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_home = tmp_path / "u_home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))

    monkeypatch.setattr(sys, "platform", "linux")
    custom_xdg = tmp_path / "custom_xdg"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(custom_xdg))
    assert breadcrumb_path() == custom_xdg / "splitch" / "install.json"

    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    assert breadcrumb_path() == fake_home / ".config" / "splitch" / "install.json"

    monkeypatch.setattr(sys, "platform", "win32")
    custom_appdata = tmp_path / "win_appdata"
    monkeypatch.setenv("APPDATA", str(custom_appdata))
    assert breadcrumb_path() == custom_appdata / "splitch" / "install.json"

    monkeypatch.delenv("APPDATA", raising=False)
    assert breadcrumb_path() == fake_home / "AppData" / "Roaming" / "splitch" / "install.json"


def test_write_breadcrumb_atomic_chmod_and_preserves_non_empty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    xdg = tmp_path / "xdg"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))

    target = write_breadcrumb(
        {
            "data_root": str(tmp_path / "data"),
            "install_dir": str(tmp_path / "app"),
            "storage_path": "/mnt/models",
            "branch": "main",
            "mode": "managed",
        }
    )
    assert target.is_file()
    assert not target.with_suffix(".json.tmp").exists()
    if sys.platform != "win32":
        assert stat.S_IMODE(target.stat().st_mode) == 0o600

    first = read_breadcrumb()
    assert first["schema_version"] == 1
    assert isinstance(first["updated_at"], float)
    assert first["storage_path"] == "/mnt/models"
    assert first["branch"] == "main"

    # Empty strings and None must NOT clobber existing non-empty fields
    write_breadcrumb(
        {
            "storage_path": "",
            "branch": "   ",
            "mode": None,
            "repo_url": "https://github.com/RaveAgainstTheMachine/splitch.git",
        }
    )
    second = read_breadcrumb()
    assert second["storage_path"] == "/mnt/models"
    assert second["branch"] == "main"
    assert second["mode"] == "managed"
    assert second["repo_url"] == "https://github.com/RaveAgainstTheMachine/splitch.git"


def test_parse_shim_app_dir_posix_and_windows(tmp_path: Path) -> None:
    app_posix = _make_fake_app(tmp_path / "posix_app")
    posix_shim = tmp_path / "splitch"
    posix_shim.write_text(
        f'#!/usr/bin/env sh\nexec "{app_posix}/.venv/bin/splitch" "$@"\n',
        encoding="utf-8",
    )
    assert _parse_shim_app_dir(posix_shim) == app_posix

    app_win = _make_fake_app(tmp_path / "win_app")
    win_shim = tmp_path / "splitch.cmd"
    win_shim.write_text(
        f'@echo off\r\n"{app_win}\\.venv\\Scripts\\python.exe" -m backend.cli %*\r\n',
        encoding="utf-8",
    )
    assert _parse_shim_app_dir(win_shim) == app_win

    # Missing pyproject.toml must return None
    broken_dir = tmp_path / "no_pyproject"
    broken_dir.mkdir()
    broken_shim = tmp_path / "splitch_broken"
    broken_shim.write_text(f'exec "{broken_dir}/.venv/bin/splitch" "$@"\n', encoding="utf-8")
    assert _parse_shim_app_dir(broken_shim) is None


def test_discover_install_full_6_step_chain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.delenv("SPLITCH_HOME", raising=False)
    monkeypatch.delenv("SPLITCH_DATA_ROOT", raising=False)

    data_root = tmp_path / "data_root"
    data_root.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()

    app_explicit = _make_fake_app(tmp_path / "1_explicit")
    app_env = _make_fake_app(tmp_path / "2_env")
    app_bc = _make_fake_app(tmp_path / "3_bc")
    app_legacy = _make_fake_app(tmp_path / "4_legacy")
    app_shim = _make_fake_app(tmp_path / "5_shim")
    app_svc = _make_fake_app(tmp_path / "6_svc")
    app_default = _make_fake_app(data_root / "app")

    # Populate all lower tiers first
    unit_dir = Path.home() / ".config" / "systemd" / "user"
    unit_dir.mkdir(parents=True, exist_ok=True)
    (unit_dir / "splitch-agent.service").write_text(
        f"[Service]\nWorkingDirectory={app_svc}\nExecStart={app_svc}/.venv/bin/splitch agent\n",
        encoding="utf-8",
    )

    shim_file = bin_dir / "splitch"
    shim_file.write_text(f'#!/usr/bin/env sh\nexec "{app_shim}/.venv/bin/splitch" "$@"\n', encoding="utf-8")
    shim_file.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

    (data_root / "install_meta.json").write_text(
        json.dumps({"install_dir": str(app_legacy), "mode": "managed", "branch": "main"}),
        encoding="utf-8",
    )
    write_breadcrumb({"data_root": str(data_root), "install_dir": str(app_bc), "mode": "managed"})
    monkeypatch.setenv("SPLITCH_HOME", str(app_env))

    # Step 1a: explicit_app_dir beats everything
    d1 = discover_install(explicit_app_dir=app_explicit, explicit_data_root=data_root)
    assert d1.source == "explicit"
    assert Path(d1.install_dir) == app_explicit

    # Step 1b: SPLITCH_HOME beats breadcrumb & below
    d2 = discover_install(explicit_data_root=data_root)
    assert d2.source == "env"
    assert Path(d2.install_dir) == app_env

    # Step 2: breadcrumb beats legacy & below
    monkeypatch.delenv("SPLITCH_HOME", raising=False)
    d3 = discover_install(explicit_data_root=data_root)
    assert d3.source == "breadcrumb"
    assert Path(d3.install_dir) == app_bc

    # Step 2b: SPLITCH_DATA_ROOT pointing elsewhere skips mismatched breadcrumb -> legacy in new root
    alt_root = tmp_path / "alt_root"
    alt_root.mkdir()
    app_alt = _make_fake_app(tmp_path / "alt_app")
    (alt_root / "install_meta.json").write_text(
        json.dumps({"install_dir": str(app_alt), "mode": "managed"}), encoding="utf-8"
    )
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(alt_root))
    d_alt = discover_install()
    assert d_alt.source == "legacy_meta"
    assert Path(d_alt.install_dir) == app_alt
    monkeypatch.delenv("SPLITCH_DATA_ROOT", raising=False)

    # Step 3: remove breadcrumb -> legacy install_meta.json + migrate_legacy=True
    breadcrumb_path().unlink()
    d4_no_mig = discover_install(explicit_data_root=data_root, migrate_legacy=False)
    assert d4_no_mig.source == "legacy_meta"
    assert Path(d4_no_mig.install_dir) == app_legacy
    assert not breadcrumb_path().exists()

    d4_mig = discover_install(explicit_data_root=data_root, migrate_legacy=True)
    assert d4_mig.source == "legacy_meta"
    assert breadcrumb_path().is_file()
    assert Path(read_breadcrumb()["install_dir"]) == app_legacy

    # Step 4: remove breadcrumb + legacy -> PATH shim
    breadcrumb_path().unlink()
    (data_root / "install_meta.json").unlink()
    d5 = discover_install(explicit_data_root=data_root)
    assert d5.source == "path_shim"
    assert Path(d5.install_dir) == app_shim

    # Step 5: remove PATH shim -> systemd unit WorkingDirectory
    shim_file.unlink()
    d6 = discover_install(explicit_data_root=data_root)
    assert d6.source == "service_unit"
    assert Path(d6.install_dir) == app_svc
    assert "splitch-agent.service" in d6.services

    # Step 6a: remove systemd unit -> <data_root>/app
    (unit_dir / "splitch-agent.service").unlink()
    d7 = discover_install(explicit_data_root=data_root)
    assert d7.source == "default"
    assert Path(d7.install_dir) == app_default

    # Step 6b: remove <data_root>/app/pyproject.toml -> repo source tree
    (app_default / "pyproject.toml").unlink()
    d8 = discover_install(explicit_data_root=data_root)
    assert d8.source == "source_tree"
    assert Path(d8.install_dir) == REPO_ROOT.resolve()


def test_discover_install_macos_launchagent_plist(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.delenv("SPLITCH_HOME", raising=False)
    monkeypatch.setattr(shutil, "which", lambda _name: None)

    data_root = tmp_path / "mac_data"
    data_root.mkdir()
    app_mac = _make_fake_app(tmp_path / "mac_app")
    la_dir = Path.home() / "Library" / "LaunchAgents"
    la_dir.mkdir(parents=True, exist_ok=True)
    plist_file = la_dir / "com.splitch.agent.plist"
    plist_file.write_bytes(plistlib.dumps({"Label": "com.splitch.agent", "WorkingDirectory": str(app_mac)}))

    d = discover_install(explicit_data_root=data_root)
    assert d.source == "service_unit"
    assert Path(d.install_dir) == app_mac
    assert "com.splitch.agent" in d.services


# ---------------------------------------------------------------------------
# 2. Frozen uv sync & benign drift recovery
# ---------------------------------------------------------------------------


def test_uv_sync_cmd_frozen_and_desktop_extra(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SPLITCH_NO_DESKTOP", raising=False)
    app = _make_fake_app(tmp_path / "app")

    # No uv.lock -> omits --frozen
    assert _uv_sync_cmd("/usr/bin/uv", app, {"desktop_extra": False}) == ["/usr/bin/uv", "sync"]

    # With uv.lock -> includes --frozen
    (app / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    assert _uv_sync_cmd("/usr/bin/uv", app, {"desktop_extra": False}) == [
        "/usr/bin/uv",
        "sync",
        "--frozen",
    ]
    assert _uv_sync_cmd("/usr/bin/uv", app, {"desktop_extra": True}) == [
        "/usr/bin/uv",
        "sync",
        "--frozen",
        "--extra",
        "desktop",
    ]
    assert _uv_sync_cmd("/usr/bin/uv", app, {"desktop_extra": False}, frozen=False) == [
        "/usr/bin/uv",
        "sync",
    ]


def test_only_benign_drift_and_check_update_managed(tmp_path: Path) -> None:
    bare, clone = _init_git_remote_and_clone(tmp_path)
    assert _only_benign_drift(clone, "git", []) is False

    # 1. Dirty uv.lock only -> benign
    (clone / "uv.lock").write_text("# drifted\n", encoding="utf-8")
    entries = _git(clone, "status", "--porcelain").stdout.splitlines()
    assert _only_benign_drift(clone, "git", entries) is True

    # 2. Managed mode ignores benign drift; source mode flags it dirty
    write_install_meta({"install_dir": str(clone), "mode": "managed", "branch": "main", "repo_url": str(bare)})
    st_managed = check_update(app_dir=clone, branch="main", fetch_remote=False)
    assert st_managed.dirty is False

    write_install_meta({"install_dir": str(clone), "mode": "source", "branch": "main", "repo_url": str(bare)})
    st_source = check_update(app_dir=clone, branch="main", fetch_remote=False)
    assert st_source.dirty is True

    # 3. Pure chmod filemode diff (0\t0\t) -> benign (POSIX only; chmod is a no-op on Windows)
    _git(clone, "checkout", "--", "uv.lock")
    if sys.platform != "win32":
        (clone / "install.sh").chmod(0o755)
        entries_mode = _git(clone, "status", "--porcelain").stdout.splitlines()
        assert entries_mode and _only_benign_drift(clone, "git", entries_mode) is True

        write_install_meta({"install_dir": str(clone), "mode": "managed", "branch": "main", "repo_url": str(bare)})
        assert check_update(app_dir=clone, branch="main", fetch_remote=False).dirty is False

    # 4. Real code/content edit -> NOT benign, check_update flags dirty=True
    (clone / "backend" / "version.py").write_text('__version__ = "0.71.99"\n', encoding="utf-8")
    entries_code = _git(clone, "status", "--porcelain").stdout.splitlines()
    assert _only_benign_drift(clone, "git", entries_code) is False
    assert check_update(app_dir=clone, branch="main", fetch_remote=False).dirty is True

    # 5. Untracked file -> NOT benign
    _git(clone, "checkout", "--", "install.sh", "backend/version.py")
    (clone / "untracked.tmp").write_text("junk\n", encoding="utf-8")
    entries_untracked = _git(clone, "status", "--porcelain").stdout.splitlines()
    assert _only_benign_drift(clone, "git", entries_untracked) is False
    assert check_update(app_dir=clone, branch="main", fetch_remote=False).dirty is True


def test_perform_update_restores_benign_uv_lock_drift_and_pulls(tmp_path: Path) -> None:
    bare, clone = _init_git_remote_and_clone(tmp_path)
    write_install_meta({"install_dir": str(clone), "mode": "managed", "branch": "main", "repo_url": str(bare)})

    # Advance remote with a new commit via a second clone
    pusher = tmp_path / "pusher"
    _git(tmp_path, "clone", "--branch", "main", str(bare), str(pusher))
    (pusher / "backend" / "version.py").write_text('__version__ = "0.71.2"\n', encoding="utf-8")
    _git(pusher, "add", "backend/version.py")
    _git(pusher, "commit", "-m", "feat: next commit")
    _git(pusher, "push", "origin", "main")

    # Dirty uv.lock in local managed clone
    (clone / "uv.lock").write_text("# local uv drift\n", encoding="utf-8")

    res = perform_update(
        app_dir=clone,
        branch="main",
        agent_only=True,
        restart_services=False,
        sync_deps=False,
    )
    assert res.ok is True, res.error
    assert res.updated is True
    assert res.commits_pulled == 1
    assert any("Restored benign managed drift" in s for s in res.steps)
    assert _git(clone, "status", "--porcelain").stdout.strip() == ""
    assert '0.71.2' in (clone / "backend" / "version.py").read_text(encoding="utf-8")


def test_installers_ascii_syntax_and_version_scripts_uv_lock_parity(tmp_path: Path) -> None:
    # 1. install.ps1 BOM-free pure ASCII & expected S1 constructs
    ps1_bytes = (REPO_ROOT / "install.ps1").read_bytes()
    assert not ps1_bytes.startswith(b"\xef\xbb\xbf")
    assert all(b < 0x80 for b in ps1_bytes), "install.ps1 must stay pure ASCII"
    ps1_txt = ps1_bytes.decode("ascii")
    assert '"--frozen"' in ps1_txt
    assert 'install.json' in ps1_txt
    assert '_restart_active_services' in ps1_txt

    # 2. install.sh POSIX syntax & expected S1 constructs
    sh_proc = subprocess.run(
        ["sh", "-n", str(REPO_ROOT / "install.sh")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert sh_proc.returncode == 0, sh_proc.stderr
    sh_txt = (REPO_ROOT / "install.sh").read_text(encoding="utf-8")
    assert "SPLITCH_BREADCRUMB=" in sh_txt
    assert "uv sync --frozen" in sh_txt
    assert "_restart_active_services" in sh_txt

    # 3. scripts/bump-version.sh updates uv.lock splitch package version,
    #    and scripts/preflight.sh detects uv.lock version drift.
    ws = tmp_path / "ws"
    (ws / "scripts").mkdir(parents=True)
    (ws / "backend").mkdir()
    (ws / "dashboard").mkdir()
    for rel in (
        "scripts/bump-version.sh",
        "scripts/preflight.sh",
        "backend/version.py",
        "pyproject.toml",
        "dashboard/package.json",
        "uv.lock",
        "AGENTS.md",
        "CHANGELOG.md",
        "README.md",
    ):
        src = REPO_ROOT / rel
        if src.is_file():
            shutil.copy2(src, ws / rel)
    (ws / "backend" / "__init__.py").write_text("", encoding="utf-8")
    _git(ws, "init", "-b", "main")
    _git(ws, "add", "-A")
    _git(ws, "commit", "-m", "seed")

    bump_proc = subprocess.run(
        ["sh", str(ws / "scripts" / "bump-version.sh"), "patch"],
        cwd=str(ws),
        capture_output=True,
        text=True,
        check=False,
    )
    assert bump_proc.returncode == 0, bump_proc.stderr
    ul_after = (ws / "uv.lock").read_text(encoding="utf-8")
    assert 'name = "splitch"\nversion = "' in ul_after
    # Verify version in uv.lock matches bumped backend/version.py
    ver_after = (ws / "backend" / "version.py").read_text(encoding="utf-8")
    assert any(
        line.startswith('__version__ = "') and line.split('"')[1] in ul_after
        for line in ver_after.splitlines()
    )

    # Introduce uv.lock drift and run step-1 parity check from scripts/preflight.sh
    (ws / "uv.lock").write_text(
        ul_after.replace('name = "splitch"\nversion = "', 'name = "splitch"\nversion = "0.0.1-drift" # '),
        encoding="utf-8",
    )
    # Extract and execute only the preflight 1/5 Python parity script inside ws
    pf_txt = (ws / "scripts" / "preflight.sh").read_text(encoding="utf-8")
    assert "uv.lock version drift" in pf_txt
    pf_env = os.environ.copy()
    pf_env["PYTHONUTF8"] = "1"
    pf_proc = subprocess.run(
        ["sh", str(ws / "scripts" / "preflight.sh"), "--quick"],
        cwd=str(ws),
        env=pf_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert pf_proc.returncode != 0
    assert "uv.lock version drift" in pf_proc.stderr


# ---------------------------------------------------------------------------
# 3. Modernized splitch doctor & safe auto-fix
# ---------------------------------------------------------------------------


def _setup_fake_systemctl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    fake_bin = tmp_path / "fake_bin"
    fake_bin.mkdir(parents=True, exist_ok=True)
    log_file = tmp_path / "systemctl.log"
    sc = fake_bin / "systemctl"
    sc.write_text(
        f'#!/usr/bin/env sh\necho "$*" >> "{log_file}"\nexit 0\n',
        encoding="utf-8",
    )
    sc.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}")
    return log_file


def test_check_engine_services_detects_kv_and_binary_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    _setup_fake_systemctl(tmp_path, monkeypatch)

    unit_dir = Path.home() / ".config" / "systemd" / "user"
    dropin_dir = unit_dir / "splitch-llama.service.d"
    dropin_dir.mkdir(parents=True, exist_ok=True)
    (unit_dir / "splitch-llama.service").write_text(
        "[Service]\nExecStart=/usr/bin/llama-server --port 8081\n",
        encoding="utf-8",
    )
    dropin = dropin_dir / "99-splitch-runtime.conf"

    # 1. Ephemeral /tmp --slot-save-path -> engine_config error
    ephemeral_dir = Path("/tmp") / f"splitch_s1_ephemeral_{os.getpid()}"
    dropin.write_text(
        f"[Service]\nExecStart=\nExecStart=/usr/bin/llama-server --slot-save-path {shlex.quote(ephemeral_dir.as_posix())}\n",
        encoding="utf-8",
    )
    chks = _check_engine_services()
    cfg_chk = next(c for c in chks if c.name == "engine_config")
    assert cfg_chk.status == "error"
    assert "ephemeral /tmp path" in cfg_chk.summary

    # 2. Missing (non-existent) persistent --slot-save-path -> engine_config error
    missing_dir = Path("/var/nonexistent_splitch_kv_s1_test")
    dropin.write_text(
        f"[Service]\nExecStart=\nExecStart=/usr/bin/llama-server --slot-save-path {shlex.quote(missing_dir.as_posix())}\n",
        encoding="utf-8",
    )
    chks2 = _check_engine_services()
    cfg_chk2 = next(c for c in chks2 if c.name == "engine_config")
    assert cfg_chk2.status == "error"
    assert "directory does not exist" in cfg_chk2.summary

    # 3. Valid persistent KV dir + managed engine_meta.json shim mismatch -> engine_binary_alignment warn
    valid_kv = REPO_ROOT / "backend"
    managed_shim = tmp_path / "managed_bin" / "llama-server"
    managed_shim.parent.mkdir(parents=True, exist_ok=True)
    managed_shim.write_text("#!/usr/bin/env sh\necho 'version: 999999 (managed)'\n", encoding="utf-8")
    managed_shim.chmod(0o755)
    default_data_root().mkdir(parents=True, exist_ok=True)
    (default_data_root() / "engine_meta.json").write_text(
        json.dumps({"engine": "llama.cpp", "shim_path": str(managed_shim), "tag": "b999999"}),
        encoding="utf-8",
    )
    dropin.write_text(
        f"[Service]\nExecStart=\nExecStart=/usr/local/bin/llama-server --slot-save-path {shlex.quote(str(valid_kv))}\n",
        encoding="utf-8",
    )
    chks3 = _check_engine_services()
    assert next(c for c in chks3 if c.name == "engine_config").status == "ok"
    align_chk = next(c for c in chks3 if c.name == "engine_binary_alignment")
    assert align_chk.status == "warn"
    assert str(managed_shim) in align_chk.summary

    # 4. Aligned shim -> no alignment warning
    dropin.write_text(
        f"[Service]\nExecStart=\nExecStart={shlex.quote(str(managed_shim))} --slot-save-path {shlex.quote(str(valid_kv))}\n",
        encoding="utf-8",
    )
    chks4 = _check_engine_services()
    assert not any(c.name == "engine_binary_alignment" for c in chks4)


def test_fix_doctor_issues_repairs_uv_lock_kv_cache_and_shim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    is_real_windows = sys.platform == "win32"
    monkeypatch.setattr(sys, "platform", "linux")
    sc_log = _setup_fake_systemctl(tmp_path, monkeypatch)
    bare, clone = _init_git_remote_and_clone(tmp_path)
    storage_dir = tmp_path / "models_storage"
    storage_dir.mkdir()
    monkeypatch.setenv("SPLITCH_STORAGE_PATH", str(storage_dir))

    write_install_meta(
        {
            "install_dir": str(clone),
            "mode": "managed",
            "branch": "main",
            "repo_url": str(bare),
            "storage_path": str(storage_dir),
        }
    )

    # Dirty uv.lock in managed checkout
    (clone / "uv.lock").write_text("# dirty uv.lock\n", encoding="utf-8")

    # Install dummy managed llama-server inside <data_root>/engines/llama.cpp so engine_binary is ok
    managed_dir = default_data_root() / "engines" / "llama.cpp"
    managed_dir.mkdir(parents=True, exist_ok=True)
    managed_bin = managed_dir / "llama-server"
    managed_bin.write_text("#!/usr/bin/env sh\necho 'version: 999999 (managed)'\n", encoding="utf-8")
    managed_bin.chmod(0o755)

    managed_shim = tmp_path / "shims" / "llama-server"
    managed_shim.parent.mkdir(parents=True, exist_ok=True)
    managed_shim.write_text(f'#!/usr/bin/env sh\nexec "{managed_bin}" "$@"\n', encoding="utf-8")
    managed_shim.chmod(0o755)

    (default_data_root() / "engine_meta.json").write_text(
        json.dumps(
            {
                "engine": "llama.cpp",
                "binary_path": str(managed_bin),
                "shim_path": str(managed_shim),
                "tag": "b999999",
            }
        ),
        encoding="utf-8",
    )

    # Broken service with /tmp --slot-save-path AND mismatched binary
    unit_dir = Path.home() / ".config" / "systemd" / "user"
    dropin_dir = unit_dir / "splitch-llama.service.d"
    dropin_dir.mkdir(parents=True, exist_ok=True)
    (unit_dir / "splitch-llama.service").write_text(
        "[Service]\nExecStart=/usr/bin/llama-server --port 8081\n",
        encoding="utf-8",
    )
    dropin = dropin_dir / "99-splitch-runtime.conf"
    dropin.write_text(
        "[Service]\nExecStart=\nExecStart=/usr/bin/llama-server --ctx-size 4096 --slot-save-path /tmp/bad_kv\n",
        encoding="utf-8",
    )

    actions = fix_doctor_issues(app_dir=clone)
    assert any("Restored benign managed checkout drift: uv.lock" in a for a in actions), actions
    assert any("Restored persistent --slot-save-path" in a for a in actions), actions

    # uv.lock restored cleanly
    assert _git(clone, "status", "--porcelain").stdout.strip() == ""

    # Drop-in updated with ExecStartPre=mkdir -p, persistent KV path, and aligned shim
    expected_kv = storage_dir / ".splitch_kv_cache"
    assert expected_kv.is_dir()
    dropin_txt = dropin.read_text(encoding="utf-8")
    assert "ExecStartPre=" in dropin_txt
    assert "mkdir -p" in dropin_txt
    assert str(expected_kv) in dropin_txt
    assert str(managed_shim) in dropin_txt
    assert "/tmp/bad_kv" not in dropin_txt

    # Systemctl was invoked on our fake shim (daemon-reload, reset-failed, restart)
    if not is_real_windows:
        sc_calls = sc_log.read_text(encoding="utf-8")
        assert "--user daemon-reload" in sc_calls
        assert "--user restart splitch-llama.service" in sc_calls


def test_cli_doctor_grouped_sections_footer_and_no_color_subprocess(tmp_path: Path) -> None:
    app = _make_fake_app(tmp_path / "cli_app")
    env = os.environ.copy()
    env["SPLITCH_HOME"] = str(app)
    env["NO_COLOR"] = "1"
    env["PYTHONPATH"] = str(REPO_ROOT)

    proc = subprocess.run(
        [sys.executable, "-m", "backend.cli", "doctor"],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=30.0,
        check=False,
    )
    out = proc.stdout
    assert "\x1b[" not in out, "Non-TTY / NO_COLOR=1 doctor output must not contain ANSI escapes"
    assert "Environment Doctor" in out
    for section in (
        "Runtime & Source",
        "Hardware & Engines",
        "Security & Connectivity",
    ):
        assert section in out, f"Missing doctor section: {section}"
    assert "passed" in out
    assert "warning" in out
    assert "error" in out

    # Also verify --json output is valid structured JSON
    proc_json = subprocess.run(
        [sys.executable, "-m", "backend.cli", "doctor", "--json"],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=30.0,
        check=False,
    )
    payload = json.loads(proc_json.stdout)
    assert payload["app_dir"] == str(app)
    assert isinstance(payload["checks"], list)
    assert any(c["name"] == "python" and c["status"] == "ok" for c in payload["checks"])


# ---------------------------------------------------------------------------
# 4. Test isolation & persistent KV dir guard
# ---------------------------------------------------------------------------


def test_conftest_isolates_user_env_vars() -> None:
    real_home = Path(os.path.expanduser("~"))
    # Path.home() is now isolated inside pytest temp dir
    for var in (
        "HOME",
        "USERPROFILE",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "APPDATA",
        "LOCALAPPDATA",
        "SPLITCH_DATA_ROOT",
    ):
        val = os.environ.get(var, "")
        assert val, f"{var} must be set by conftest"
        assert "splitch_test_home" in val, f"{var}={val} is not isolated in splitch_test_home"
    assert str(real_home) == os.environ["HOME"]
    assert "splitch_test_home" in str(breadcrumb_path())
    assert "splitch_test_home" in str(default_data_root())


def test_apply_engine_runtime_config_execstartpre_and_tmp_guard_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    unit_dir = Path.home() / ".config" / "systemd" / "user"
    unit_dir.mkdir(parents=True, exist_ok=True)
    (unit_dir / "splitch-llama.service").write_text(
        "[Service]\nExecStart=/usr/bin/llama-server --host 127.0.0.1 --port 8081\n",
        encoding="utf-8",
    )

    storage = tmp_path / "models"
    storage.mkdir()
    res = apply_engine_runtime_config(
        EngineRuntimeConfig(kv_paging_enabled=True, slot_save_path="", apply_restart=False),
        storage_path=str(storage),
    )
    expected_kv = storage / ".splitch_kv_cache"
    assert res.slot_save_path == str(expected_kv)
    assert expected_kv.is_dir()

    dropin = unit_dir / "splitch-llama.service.d" / "99-splitch-runtime.conf"
    dropin_txt = dropin.read_text(encoding="utf-8")
    quoted_kv = shlex.quote(str(expected_kv))
    assert "ExecStartPre=" in dropin_txt
    assert f"mkdir -p {quoted_kv}" in dropin_txt
    assert f"--slot-save-path {quoted_kv}" in dropin_txt
    # Assert quoted path check also succeeds for default_kv in subprocess below

    # Real subprocess with PYTEST_CURRENT_TEST unset: ephemeral /tmp path must be rejected (HTTP 400)
    env = os.environ.copy()
    env.pop("PYTEST_CURRENT_TEST", None)
    env["PYTHONPATH"] = str(REPO_ROOT)

    ephemeral_target = f"/tmp/splitch_ephemeral_guard_{os.getpid()}"
    default_kv = str(storage / ".splitch_kv_cache")

    probe_code = (
        "import sys\n"
        "from fastapi import HTTPException\n"
        "from backend.agent.engine_config_routes import apply_engine_runtime_config\n"
        "from backend.shared.models import EngineRuntimeConfig\n"
        "try:\n"
        f"    apply_engine_runtime_config(EngineRuntimeConfig(kv_paging_enabled=True, slot_save_path={ephemeral_target!r}, apply_restart=False), storage_path={str(storage)!r})\n"
        "    print('UNEXPECTED_ALLOW', file=sys.stderr)\n"
        "    sys.exit(2)\n"
        "except HTTPException as exc:\n"
        "    assert exc.status_code == 400, exc.status_code\n"
        "    assert 'ephemeral' in exc.detail.lower(), exc.detail\n"
        f"out = apply_engine_runtime_config(EngineRuntimeConfig(kv_paging_enabled=True, slot_save_path='', apply_restart=False), storage_path={str(storage)!r})\n"
        f"assert out.slot_save_path == {default_kv!r}\n"
        "print('GUARD_OK')\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe_code],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=15.0,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "GUARD_OK" in proc.stdout
    assert "ExecStartPre=" in dropin.read_text(encoding="utf-8")
    assert default_kv in dropin.read_text(encoding="utf-8")
