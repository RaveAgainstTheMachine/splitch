"""v0.63.0 independent verification tests for runtime manifest, tray restart stamps, and engine status."""

from __future__ import annotations

import os
import re
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from backend.desktop.tray import _check_tray_restart_needed
from backend.shared.engines import EngineStatus
from backend.shared.runtime_manifest import (
    NODE_RELEASES_URL,
    PINNED_NODE_SHA256,
    PINNED_NODE_VERSION,
    PINNED_UV_SHA256,
    PINNED_UV_VERSION,
    UV_RELEASES_URL,
    ComponentUpdateInfo,
    detect_managed_runtimes,
    is_semver_older,
)
from backend.shared.updater import _touch_tray_restart_stamp, check_update, perform_update

REPO_ROOT = Path(__file__).resolve().parents[1]


def _extract_sh_pinned_map(script_text: str, fn_name: str) -> dict[str, str]:
    block_m = re.search(
        rf"{re.escape(fn_name)}\(\)\s*\{{(.*?)^\}}",
        script_text,
        flags=re.DOTALL | re.MULTILINE,
    )
    assert block_m is not None, f"Could not find {fn_name}() in install.sh"
    entries = re.findall(
        r"([A-Za-z0-9._-]+)\)\s*echo\s+\"([0-9a-f]{64})\"\s*;;",
        block_m.group(1),
    )
    assert entries, f"No SHA-256 entries found in {fn_name}()"
    return dict(entries)


def _extract_ps1_pinned_map(script_text: str, var_name: str) -> dict[str, tuple[str, str]]:
    block_m = re.search(
        rf"\${re.escape(var_name)}\s*=\s*@\@?\{{(.*?)\}}",
        script_text,
        flags=re.DOTALL,
    )
    assert block_m is not None, f"Could not find ${var_name} in install.ps1"
    entries = re.findall(
        r'"([^":]+):([^"]+)"\s*=\s*"([0-9a-f]{64})"',
        block_m.group(1),
    )
    assert entries, f"No SHA-256 entries found in ${var_name}"
    return {filename: (ver, digest) for ver, filename, digest in entries}


def test_runtime_manifest_sha256_parity_with_installers() -> None:
    install_sh = (REPO_ROOT / "install.sh").read_text(encoding="utf-8")
    install_ps1 = (REPO_ROOT / "install.ps1").read_text(encoding="utf-8")

    # Version parity across manifest, install.sh, and install.ps1
    sh_uv_ver = re.search(r'SPLITCH_UV_VERSION="\$\{SPLITCH_UV_VERSION:-([^}]+)\}"', install_sh)
    sh_node_ver = re.search(r'SPLITCH_NODE_VERSION="\$\{SPLITCH_NODE_VERSION:-([^}]+)\}"', install_sh)
    ps_uv_ver = re.search(r'\$UvVersion\s*=\s*if\s*\([^)]+\)\s*\{[^}]+\}\s*else\s*\{\s*"([^"]+)"', install_ps1)
    ps_node_ver = re.search(r'\$NodeVersion\s*=\s*if\s*\([^)]+\)\s*\{[^}]+\}\s*else\s*\{\s*"([^"]+)"', install_ps1)

    assert sh_uv_ver and sh_uv_ver.group(1) == PINNED_UV_VERSION
    assert ps_uv_ver and ps_uv_ver.group(1) == PINNED_UV_VERSION
    assert sh_node_ver and sh_node_ver.group(1) == PINNED_NODE_VERSION
    assert ps_node_ver and ps_node_ver.group(1) == PINNED_NODE_VERSION

    # Parse every pinned uv digest from install.sh and install.ps1
    sh_uv = _extract_sh_pinned_map(install_sh, "pinned_uv_sha256")
    ps_uv_raw = _extract_ps1_pinned_map(install_ps1, "PinnedUvSha256")
    for fname, (ver, _) in ps_uv_raw.items():
        assert ver == PINNED_UV_VERSION, f"install.ps1 uv version mismatch for {fname}: {ver}"
    ps_uv = {fname: digest for fname, (_, digest) in ps_uv_raw.items()}

    assert not (set(sh_uv) & set(ps_uv)), "Unexpected overlapping uv archive keys between sh and ps1"
    combined_uv = {**sh_uv, **ps_uv}
    assert set(combined_uv) == set(PINNED_UV_SHA256)
    for key, digest in combined_uv.items():
        assert re.fullmatch(r"[0-9a-f]{64}", digest), f"Invalid sha256 for {key}: {digest}"
        assert PINNED_UV_SHA256[key] == digest, f"Digest mismatch for {key}"

    # Parse every pinned Node.js digest from install.sh and install.ps1
    sh_node = _extract_sh_pinned_map(install_sh, "pinned_node_sha256")
    ps_node_raw = _extract_ps1_pinned_map(install_ps1, "PinnedNodeSha256")
    for fname, (ver, _) in ps_node_raw.items():
        assert ver == PINNED_NODE_VERSION, f"install.ps1 node version mismatch for {fname}: {ver}"
    ps_node = {fname: digest for fname, (_, digest) in ps_node_raw.items()}

    assert not (set(sh_node) & set(ps_node)), "Unexpected overlapping node keys between sh and ps1"
    combined_node = {**sh_node, **ps_node}
    assert set(combined_node) == set(PINNED_NODE_SHA256)
    for key, digest in combined_node.items():
        assert re.fullmatch(r"[0-9a-f]{64}", digest), f"Invalid sha256 for {key}: {digest}"
        assert PINNED_NODE_SHA256[key] == digest, f"Digest mismatch for {key}"


def test_is_semver_older_edge_cases() -> None:
    assert is_semver_older("0.13.4", "0.13.5") is True
    assert is_semver_older("v0.13.4", "v0.13.5") is True
    assert is_semver_older("uv 0.13.4 (abc1234 2026-01-01)", "0.13.5") is True
    assert is_semver_older("0.9.0", "0.10.0") is True
    assert is_semver_older("1.9.9", "2.0.0") is True
    assert is_semver_older("v22.13.9+meta", "22.14.0") is True

    assert is_semver_older("0.13.5", "0.13.5") is False
    assert is_semver_older("v22.14.0+build.42", "22.14.0") is False
    assert is_semver_older("0.13.6", "0.13.5") is False
    assert is_semver_older("2.0.0", "1.9.9") is False

    # Invalid / unparseable inputs must safely return False
    assert is_semver_older("", "0.13.5") is False
    assert is_semver_older("0.13.4", "") is False
    assert is_semver_older("unknown", "0.13.5") is False
    assert is_semver_older("0.13.4", "latest") is False
    assert is_semver_older("1.2", "1.3.0") is False
    assert is_semver_older("1.2.0", "1.3") is False


def _write_fake_cli(path: Path, stdout_text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        path.write_text(f"@echo off\r\necho {stdout_text}\r\n", encoding="utf-8")
    else:
        path.write_text(f"#!/usr/bin/env sh\nprintf '%s\\n' '{stdout_text}'\n", encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def test_detect_managed_runtimes_real_temp_binaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform == "win32":
        pytest.skip("Fake text scripts cannot execute as .exe PE binaries on Windows")
    data_root = tmp_path / "data_root"
    home_dir = tmp_path / "home"
    home_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(data_root))
    monkeypatch.setenv("HOME", str(home_dir))

    # Empty data root -> no managed runtimes detected
    assert detect_managed_runtimes() == []

    uv_bin = data_root / "bin" / ("uv.exe" if sys.platform == "win32" else "uv")
    node_bin = (
        data_root / "node" / "node.exe"
        if sys.platform == "win32"
        else data_root / "node" / "bin" / "node"
    )

    # Older managed versions -> update_available=True
    _write_fake_cli(uv_bin, "uv 0.13.4 (test)")
    _write_fake_cli(node_bin, "v22.13.0")

    older = detect_managed_runtimes()
    assert len(older) == 2
    by_id = {c.id: c for c in older}

    assert by_id["uv"] == ComponentUpdateInfo(
        id="uv",
        name="uv",
        kind="runtime",
        current_version="0.13.4",
        latest_version=PINNED_UV_VERSION,
        update_available=True,
        managed=True,
        release_url=UV_RELEASES_URL,
    )
    assert by_id["node"] == ComponentUpdateInfo(
        id="node",
        name="Node.js",
        kind="runtime",
        current_version="22.13.0",
        latest_version=PINNED_NODE_VERSION,
        update_available=True,
        managed=True,
        release_url=NODE_RELEASES_URL,
    )

    # EngineStatus accepts ComponentUpdateInfo list and runtime_update_available flag
    eng = EngineStatus(
        platform="Linux",
        arch="x86_64",
        recommended_backend="cpu",
        runtime_update_available=any(c.update_available for c in older),
        components=older,
    )
    assert eng.runtime_update_available is True
    assert len(eng.components) == 2

    # Current pinned versions -> update_available=False
    _write_fake_cli(uv_bin, f"uv {PINNED_UV_VERSION} (test)")
    _write_fake_cli(node_bin, f"v{PINNED_NODE_VERSION}")

    current = detect_managed_runtimes()
    assert len(current) == 2
    assert all(c.kind == "runtime" and c.managed is True and c.update_available is False for c in current)
    cur_by_id = {c.id: c for c in current}
    assert cur_by_id["uv"].current_version == PINNED_UV_VERSION
    assert cur_by_id["node"].current_version == PINNED_NODE_VERSION


def test_tray_restart_stamp_roundtrip_and_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_root = tmp_path / "tray_data"
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(data_root))

    # Missing stamp file -> False
    assert _check_tray_restart_needed(1000.0, data_root) is False

    # Invalid content -> False
    data_root.mkdir(parents=True, exist_ok=True)
    stamp_file = data_root / "tray_restart.ts"
    stamp_file.write_text("not-a-timestamp\n", encoding="utf-8")
    assert _check_tray_restart_needed(1000.0, data_root) is False

    # Older or equal timestamp -> False (strictly greater required)
    stamp_file.write_text("999.999999\n", encoding="utf-8")
    assert _check_tray_restart_needed(1000.0, data_root) is False
    stamp_file.write_text("1000.0\n", encoding="utf-8")
    assert _check_tray_restart_needed(1000.0, data_root) is False

    # Strictly newer timestamp -> True
    stamp_file.write_text("1000.000001\n", encoding="utf-8")
    assert _check_tray_restart_needed(1000.0, data_root) is True

    # _touch_tray_restart_stamp writes a valid float timestamp under SPLITCH_DATA_ROOT
    stamp_file.unlink()
    before = time.time() - 1.0
    _touch_tray_restart_stamp()
    assert stamp_file.is_file()
    written = float(stamp_file.read_text(encoding="utf-8").strip())
    assert written >= before
    assert _check_tray_restart_needed(before, data_root) is True
    assert _check_tray_restart_needed(written, data_root) is False
    assert _check_tray_restart_needed(written + 10.0, data_root) is False


def test_macos_launchctl_service_labels_present_in_updater() -> None:
    import inspect

    from backend.shared.updater import _restart_active_services

    updater_src = inspect.getsource(_restart_active_services)
    for label in (
        "com.splitch.agent",
        "ai.splitch.agent",
        "com.splitch.router",
        "ai.splitch.router",
    ):
        assert label in updater_src
    assert os.environ.get("PYTEST_CURRENT_TEST")


def _run_git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _create_single_branch_shallow_clone(tmp_path: Path) -> tuple[Path, Path, str, str]:
    """Create a bare origin with main + dev (1 commit ahead) and a shallow single-branch main clone."""
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    clone = tmp_path / "app"

    subprocess.run(["git", "init", "--bare", str(origin)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(origin), "symbolic-ref", "HEAD", "refs/heads/main"], check=True, capture_output=True)

    subprocess.run(["git", "init", "-b", "main", str(seed)], check=True, capture_output=True)
    _run_git(seed, "config", "user.email", "verifier@example.com")
    _run_git(seed, "config", "user.name", "Verifier")
    (seed / "README.md").write_text("main commit\n", encoding="utf-8")
    _run_git(seed, "add", "README.md")
    _run_git(seed, "commit", "-m", "initial main commit")
    _run_git(seed, "remote", "add", "origin", origin.as_uri())
    _run_git(seed, "push", "-u", "origin", "main")

    _run_git(seed, "checkout", "-b", "dev")
    (seed / "DEV.md").write_text("dev commit\n", encoding="utf-8")
    _run_git(seed, "add", "DEV.md")
    _run_git(seed, "commit", "-m", "dev ahead commit")
    _run_git(seed, "push", "-u", "origin", "dev")

    dev_full_sha = _run_git(seed, "rev-parse", "dev")
    dev_short_sha = _run_git(seed, "rev-parse", "--short", "dev")

    subprocess.run(
        ["git", "clone", "--depth", "1", "--branch", "main", origin.as_uri(), str(clone)],
        check=True,
        capture_output=True,
    )
    _run_git(clone, "config", "user.email", "verifier@example.com")
    _run_git(clone, "config", "user.name", "Verifier")

    return clone, origin, dev_full_sha, dev_short_sha


def test_single_branch_shallow_clone_check_and_perform_update_to_dev(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_root = tmp_path / "data_root"
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(data_root))

    clone, _origin, dev_full_sha, dev_short_sha = _create_single_branch_shallow_clone(tmp_path)

    # Confirm the clone starts as a single-branch clone tracking only main
    fetch_spec = _run_git(clone, "config", "--get", "remote.origin.fetch")
    assert "refs/heads/main" in fetch_spec
    assert "refs/heads/*" not in fetch_spec
    dev_ref_before = subprocess.run(
        ["git", "show-ref", "--verify", "refs/remotes/origin/dev"],
        cwd=clone,
        capture_output=True,
        text=True,
        check=False,
    )
    assert dev_ref_before.returncode != 0

    status = check_update(app_dir=clone, branch="dev", fetch_remote=True)
    assert status.error is None
    assert status.branch == "dev"
    assert status.update_available is True
    assert status.behind_count == 1
    assert status.remote_sha == dev_short_sha

    # Explicit refspec fetch must have materialized refs/remotes/origin/dev
    dev_ref_after = _run_git(clone, "rev-parse", "refs/remotes/origin/dev")
    assert dev_ref_after == dev_full_sha

    res = perform_update(
        app_dir=clone,
        branch="dev",
        restart_services=False,
        sync_deps=False,
    )
    assert res.ok is True
    assert res.updated is True
    assert res.error is None
    assert _run_git(clone, "rev-parse", "HEAD") == dev_full_sha


@pytest.mark.parametrize(
    "bad_branch",
    [
        "--upload-pack=sh",
        "-b",
        " -b",
        "   ",
        "main..dev",
        "dev branch",
        "dev\tbranch",
        "dev\nbranch",
    ],
)
def test_check_update_rejects_invalid_branch_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_branch: str
) -> None:
    data_root = tmp_path / "data_root"
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(data_root))

    clone, _origin, _dev_full_sha, _dev_short_sha = _create_single_branch_shallow_clone(tmp_path)

    status = check_update(app_dir=clone, branch=bad_branch, fetch_remote=True)
    assert status.error is not None and status.error.strip() != ""
    assert status.update_available is False


def test_check_update_detached_head_falls_back_to_main(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_root = tmp_path / "data_root"
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(data_root))

    clone, _origin, _dev_full_sha, _dev_short_sha = _create_single_branch_shallow_clone(tmp_path)
    seed = tmp_path / "seed"

    # Advance origin/main by 1 commit
    _run_git(seed, "checkout", "main")
    (seed / "MAIN2.md").write_text("main commit 2\n", encoding="utf-8")
    _run_git(seed, "add", "MAIN2.md")
    _run_git(seed, "commit", "-m", "second main commit")
    _run_git(seed, "push", "origin", "main")
    main2_short = _run_git(seed, "rev-parse", "--short", "main")

    # Put clone into detached HEAD (rev-parse --abbrev-ref HEAD == "HEAD")
    _run_git(clone, "checkout", "--detach", "HEAD")
    assert _run_git(clone, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"

    status = check_update(app_dir=clone, branch=None, fetch_remote=True)
    assert status.error is None
    assert status.branch == "main"
    assert status.update_available is True
    assert status.behind_count == 1
    assert status.remote_sha == main2_short


def test_single_branch_shallow_clone_existing_ref_advances(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_root = tmp_path / "data_root"
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(data_root))

    clone, _origin, _dev_full_sha, _dev_short_sha = _create_single_branch_shallow_clone(tmp_path)
    seed = tmp_path / "seed"

    # First check materializes refs/remotes/origin/dev
    first = check_update(app_dir=clone, branch="dev", fetch_remote=True)
    assert first.error is None
    assert first.behind_count == 1

    # Advance origin/dev again while refs/remotes/origin/dev already exists in shallow clone
    _run_git(seed, "checkout", "dev")
    (seed / "DEV2.md").write_text("dev commit 2\n", encoding="utf-8")
    _run_git(seed, "add", "DEV2.md")
    _run_git(seed, "commit", "-m", "second dev commit")
    _run_git(seed, "push", "origin", "dev")
    dev2_full = _run_git(seed, "rev-parse", "dev")
    dev2_short = _run_git(seed, "rev-parse", "--short", "dev")

    second = check_update(app_dir=clone, branch="dev", fetch_remote=True)
    assert second.error is None
    assert second.update_available is True
    assert second.behind_count == 2
    assert second.remote_sha == dev2_short

    res = perform_update(
        app_dir=clone,
        branch="dev",
        restart_services=False,
        sync_deps=False,
    )
    assert res.ok is True
    assert res.updated is True
    assert _run_git(clone, "rev-parse", "HEAD") == dev2_full


def test_build_win_task_restart_script_valid_tasks() -> None:
    from backend.shared.updater import _build_win_task_restart_script

    script = _build_win_task_restart_script(["SplitchAgent", "SplitchRouter"])
    assert "Start-Sleep -Milliseconds 600" in script

    sleep_pos = script.index("Start-Sleep -Milliseconds 600")
    stop_agent_pos = script.index("Stop-ScheduledTask -TaskName 'SplitchAgent'")
    stop_router_pos = script.index("Stop-ScheduledTask -TaskName 'SplitchRouter'")
    assert sleep_pos < stop_agent_pos
    assert sleep_pos < stop_router_pos

    assert "backend.cli agent" in script
    assert "backend.cli router" in script
    assert "ProcessId -ne $PID" in script

    for task in ("SplitchAgent", "SplitchRouter"):
        start_match = re.search(
            rf"(?:schtasks\s+/Run\s+/TN\s+'{task}'|Start-ScheduledTask\b[^\n]*{task})",
            script,
            flags=re.IGNORECASE,
        )
        assert start_match is not None, f"Missing start command for {task}"
        stop_pos = script.index(f"Stop-ScheduledTask -TaskName '{task}'")
        assert stop_pos < start_match.start(), f"{task} started before being stopped"

    llama_script = _build_win_task_restart_script(["SplitchLlama"], delay_ms=1500)
    assert "Start-Sleep -Milliseconds 1500" in llama_script
    assert "Stop-ScheduledTask -TaskName 'SplitchLlama'" in llama_script
    assert re.search(
        r"(?:schtasks\s+/Run\s+/TN\s+'SplitchLlama'|Start-ScheduledTask\b[^\n]*SplitchLlama)",
        llama_script,
        flags=re.IGNORECASE,
    )


def test_build_win_task_restart_script_rejects_unknown_and_injection() -> None:
    from backend.shared.updater import _build_win_task_restart_script

    assert _build_win_task_restart_script([]) == ""
    assert (
        _build_win_task_restart_script(
            [
                "EvilTask",
                "SplitchAgent; calc.exe",
                "SplitchRouter' & whoami",
                "../SplitchAgent",
            ]
        )
        == ""
    )

    mixed = _build_win_task_restart_script(
        ["BadTask; Remove-Item C:\\", "SplitchAgent", "NotATask"]
    )
    assert mixed != ""
    assert "Stop-ScheduledTask -TaskName 'SplitchAgent'" in mixed
    assert "BadTask" not in mixed
    assert "Remove-Item" not in mixed
    assert "NotATask" not in mixed


def test_utf8_bom_install_meta_immunity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from backend.shared.cluster_join import resolve_router_public_key
    from backend.shared.updater import read_install_meta

    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))
    monkeypatch.delenv("SPLITCH_ROUTER_PUBLIC_KEY", raising=False)

    payload = json.dumps(
        {
            "branch": "dev",
            "router_public_key": "ed25519_test_key_bom_12345",
        }
    ).encode("utf-8")
    (tmp_path / "install_meta.json").write_bytes(b"\xef\xbb\xbf" + payload)

    meta = read_install_meta()
    assert meta.get("branch") == "dev"
    assert meta.get("router_public_key") == "ed25519_test_key_bom_12345"

    assert resolve_router_public_key(data_root=tmp_path) == "ed25519_test_key_bom_12345"
    assert resolve_router_public_key() == "ed25519_test_key_bom_12345"


def test_install_ps1_splitch_agent_task_persistence_settings() -> None:
    install_ps1 = (REPO_ROOT / "install.ps1").read_text(encoding="utf-8")
    normalized = re.sub(r"`\r?\n\s*", " ", install_ps1)

    assert "SplitchAgent" in normalized
    assert "New-ScheduledTaskSettingsSet" in normalized
    assert "Register-ScheduledTask" in normalized
    assert re.search(r"New-ScheduledTaskSettingsSet\b[^\n]*-Hidden\b", normalized)
    assert re.search(
        r"New-ScheduledTaskSettingsSet\b[^\n]*-DontStopIfGoingOnBatteries\b",
        normalized,
    )
    assert re.search(
        r"New-ScheduledTaskSettingsSet\b[^\n]*-RestartCount\s+3\b",
        normalized,
    )
    assert re.search(
        r"New-ScheduledTaskSettingsSet\b[^\n]*-ExecutionTimeLimit\s+\(New-TimeSpan\s+-Seconds\s+0\)",
        normalized,
    )
