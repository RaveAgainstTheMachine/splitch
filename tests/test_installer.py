"""Tests for Splitch installer scripts, environment doctor, and git self-updater."""

from __future__ import annotations

import json
import os
import subprocess
import tarfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.router.app import app as router_app
from backend.shared.engines import (
    get_engine_status,
    install_llama_from_archives,
    parse_llama_build_tag,
    select_llama_assets,
)
from backend.shared.updater import (
    DEFAULT_REPO_URL,
    check_update,
    perform_rollback,
    perform_update,
    run_doctor,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_doctor_and_system_api_endpoints() -> None:
    report = run_doctor(app_dir=REPO_ROOT)
    assert report.ok is True
    names = {c.name for c in report.checks}
    assert {
        "python",
        "uv",
        "dashboard_dist",
        "accelerator",
        "engine_binary",
        "data_dir",
        "security",
    }.issubset(names)

    tc = TestClient(router_app)
    r_doc = tc.get("/api/system/doctor")
    assert r_doc.status_code == 200
    assert r_doc.json()["version"] == report.version
    assert r_doc.headers.get("X-Content-Type-Options") == "nosniff"
    assert r_doc.headers.get("X-Frame-Options") == "DENY"

    r_auth = tc.get("/api/auth/status")
    assert r_auth.status_code == 200 and r_auth.json()["authenticated"] is True

    r_eng = tc.get("/api/system/engine?check_remote=false")
    assert r_eng.status_code == 200
    assert r_eng.json()["recommended_backend"] in {"cuda", "rocm", "vulkan", "metal", "cpu"}

    r_upd = tc.get("/api/system/update-status?fetch=false")
    assert r_upd.status_code == 200
    assert r_upd.json()["version"] == report.version


def test_engine_asset_selection_and_tag_parsing() -> None:
    assert parse_llama_build_tag("version: 1.0.0-dev (build 12359, commit b1b770d90d)") == "b12359"
    assert parse_llama_build_tag("version: 5432 (abc1234)") == "b5432"

    # Real ggml-org/llama.cpp asset naming catalog
    sample_assets = [
        {"name": n, "browser_download_url": f"https://example.invalid/{n}"}
        for n in [
            "cudart-llama-b12627-bin-ubuntu-cuda-12.8-x64.tar.gz",
            "cudart-llama-b12627-bin-ubuntu-cuda-13.5-x64.tar.gz",
            "cudart-llama-bin-win-cuda-12.4-x64.zip",
            "cudart-llama-bin-win-cuda-13.5-x64.zip",
            "llama-b12627-bin-macos-arm64.tar.gz",
            "llama-b12627-bin-macos-x64.tar.gz",
            "llama-b12627-bin-ubuntu-cuda-12.8-x64.tar.gz",
            "llama-b12627-bin-ubuntu-cuda-13.5-x64.tar.gz",
            "llama-b12627-bin-ubuntu-rocm-10.0-x64.tar.gz",
            "llama-b12627-bin-ubuntu-vulkan-x64.tar.gz",
            "llama-b12627-bin-ubuntu-x64.tar.gz",
            "llama-b12627-bin-win-cpu-x64.zip",
            "llama-b12627-bin-win-cuda-12.4-x64.zip",
            "llama-b12627-bin-win-cuda-13.5-x64.zip",
            "llama-b12627-bin-win-vulkan-x64.zip",
        ]
    ]

    m, rt = select_llama_assets(
        sample_assets, os_name="linux", arch="x86_64", backend="cuda", cuda_version="13.5"
    )
    assert m and m["name"] == "llama-b12627-bin-ubuntu-cuda-13.5-x64.tar.gz"
    assert rt and rt["name"] == "cudart-llama-b12627-bin-ubuntu-cuda-13.5-x64.tar.gz"

    # Older driver (CUDA 12.9) must pick cuda-12.8 instead of cuda-13.5
    m2, rt2 = select_llama_assets(
        sample_assets, os_name="linux", arch="x86_64", backend="cuda", cuda_version="12.9"
    )
    assert m2 and m2["name"] == "llama-b12627-bin-ubuntu-cuda-12.8-x64.tar.gz"
    assert rt2 and rt2["name"] == "cudart-llama-b12627-bin-ubuntu-cuda-12.8-x64.tar.gz"

    m_mac, rt_mac = select_llama_assets(
        sample_assets, os_name="Darwin", arch="arm64", backend="metal"
    )
    assert m_mac and m_mac["name"] == "llama-b12627-bin-macos-arm64.tar.gz" and rt_mac is None

    m_rocm, _ = select_llama_assets(sample_assets, os_name="linux", arch="x64", backend="rocm")
    assert m_rocm and "rocm" in m_rocm["name"]

    m_cpu, _ = select_llama_assets(sample_assets, os_name="linux", arch="x64", backend="cpu")
    assert m_cpu and m_cpu["name"] == "llama-b12627-bin-ubuntu-x64.tar.gz"

    m_win, rt_win = select_llama_assets(
        sample_assets, os_name="Windows", arch="AMD64", backend="cuda", cuda_version="12.6"
    )
    assert m_win and m_win["name"] == "llama-b12627-bin-win-cuda-12.4-x64.zip"
    assert rt_win and rt_win["name"] == "cudart-llama-bin-win-cuda-12.4-x64.zip"


def test_managed_llama_archive_install_shim_and_tarslip_guard(
    tmp_path: Path, monkeypatch
) -> None:
    data_root = tmp_path / "data_root"
    bin_dir = tmp_path / "bin"
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(data_root))

    # Build a realistic tarball containing nested bin/llama-server + cudart lib
    src = tmp_path / "pkg" / "build" / "bin"
    src.mkdir(parents=True)
    fake_bin = src / "llama-server"
    fake_bin.write_text("#!/usr/bin/env sh\necho 'version: 1.0.0-dev (build 12627, commit abc)'\n")
    fake_bin.chmod(0o755)
    main_tar = tmp_path / "llama-b12627-bin-ubuntu-cuda-13.5-x64.tar.gz"
    with tarfile.open(main_tar, "w:gz") as tf:
        tf.add(fake_bin, arcname="build/bin/llama-server")

    lib_src = tmp_path / "rt" / "libcudart.so.13"
    lib_src.parent.mkdir(parents=True)
    lib_src.write_bytes(b"ELF")
    rt_tar = tmp_path / "cudart-llama-b12627-bin-ubuntu-cuda-13.5-x64.tar.gz"
    with tarfile.open(rt_tar, "w:gz") as tf:
        tf.add(lib_src, arcname="libcudart.so.13")

    res = install_llama_from_archives(
        tag="b12627",
        main_archive=main_tar,
        cudart_archive=rt_tar,
        backend="cuda",
        bin_dir=bin_dir,
    )
    assert res.ok is True and res.action == "install" and res.current_tag == "b12627"
    assert (Path(res.binary_path).parent / "libcudart.so.13").exists()
    shim = Path(res.shim_path)
    assert shim.exists() and os.access(shim, os.X_OK)

    out = subprocess.run([str(shim), "--version"], capture_output=True, text=True, check=True)
    assert "build 12627" in out.stdout

    st = get_engine_status(check_remote=False)
    assert any(e.managed and e.build_tag == "b12627" for e in st.installed)

    # TarSlip traversal archive must be rejected cleanly without corrupting existing install
    evil_tar = tmp_path / "evil.tar.gz"
    evil_file = tmp_path / "pwn.txt"
    evil_file.write_text("bad")
    with tarfile.open(evil_tar, "w:gz") as tf:
        tf.add(evil_file, arcname="../../escape.txt")
    bad = install_llama_from_archives(tag="b99999", main_archive=evil_tar, bin_dir=bin_dir)
    assert bad.ok is False and "unsafe" in (bad.error or "").lower()
    assert Path(res.binary_path).exists()


def test_git_check_and_perform_update_end_to_end(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path / "data_root"))
    origin = tmp_path / "origin.git"
    work = tmp_path / "work"
    clone = tmp_path / "clone"

    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Splitch Test",
        "GIT_AUTHOR_EMAIL": "test@splitch.local",
        "GIT_COMMITTER_NAME": "Splitch Test",
        "GIT_COMMITTER_EMAIL": "test@splitch.local",
    }

    def git(*args: str, cwd: Path) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            env=git_env,
            check=True,
            capture_output=True,
            text=True,
        )
        return proc.stdout.strip()

    origin.mkdir()
    git("init", "--bare", "--initial-branch=main", cwd=origin)
    work.mkdir()
    git("init", "--initial-branch=main", cwd=work)
    git("remote", "add", "origin", str(origin), cwd=work)
    (work / "pyproject.toml").write_text('[project]\nname = "splitch"\n', encoding="utf-8")
    git("add", "pyproject.toml", cwd=work)
    git("commit", "-m", "chore: initial commit", cwd=work)
    git("push", "-u", "origin", "main", cwd=work)

    git("clone", "--branch", "main", str(origin), str(clone), cwd=tmp_path)

    # Already up to date initially
    st0 = check_update(app_dir=clone, branch="main", fetch_remote=True)
    assert st0.is_git_repo is True
    assert st0.update_available is False
    assert st0.behind_count == 0

    # Push a new commit to origin
    (work / "CHANGELOG.md").write_text("# v0.3.1\n- Added updater\n", encoding="utf-8")
    git("add", "CHANGELOG.md", cwd=work)
    git("commit", "-m", "feat: add changelog", cwd=work)
    git("push", "origin", "main", cwd=work)

    # Dirty working tree blocks update without force
    (clone / "local_untracked.txt").write_text("dirty", encoding="utf-8")
    blocked = perform_update(
        app_dir=clone,
        branch="main",
        agent_only=True,
        restart_services=False,
        sync_deps=False,
    )
    assert blocked.ok is False
    assert "uncommitted" in (blocked.error or "").lower()
    (clone / "local_untracked.txt").unlink()

    # Check-only dry run reports 1 commit behind without mutating files
    dry = perform_update(
        app_dir=clone,
        branch="main",
        agent_only=True,
        restart_services=False,
        sync_deps=False,
        check_only=True,
    )
    assert dry.ok is True and dry.updated is False and dry.commits_pulled == 1
    assert not (clone / "CHANGELOG.md").exists()

    # Real fast-forward update pulls the commit cleanly
    res = perform_update(
        app_dir=clone,
        branch="main",
        agent_only=True,
        restart_services=False,
        sync_deps=False,
    )
    assert res.ok is True
    assert res.updated is True
    assert res.commits_pulled == 1
    assert res.previous_sha != res.current_sha
    assert (clone / "CHANGELOG.md").exists()


def test_updater_auto_rollback_on_sync_failure_and_manual_rollback(
    tmp_path: Path, monkeypatch
) -> None:

    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path / "data_root"))
    origin = tmp_path / "origin.git"
    work = tmp_path / "work"
    clone = tmp_path / "clone"

    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Splitch Test",
        "GIT_AUTHOR_EMAIL": "test@splitch.local",
        "GIT_COMMITTER_NAME": "Splitch Test",
        "GIT_COMMITTER_EMAIL": "test@splitch.local",
    }

    def git(*args: str, cwd: Path) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            env=git_env,
            check=True,
            capture_output=True,
            text=True,
        )
        return proc.stdout.strip()

    origin.mkdir()
    git("init", "--bare", "--initial-branch=main", cwd=origin)
    work.mkdir()
    git("init", "--initial-branch=main", cwd=work)
    git("remote", "add", "origin", str(origin), cwd=work)
    (work / "pyproject.toml").write_text('[project]\nname = "splitch"\n', encoding="utf-8")
    git("add", "pyproject.toml", cwd=work)
    git("commit", "-m", "chore: initial v1", cwd=work)
    sha1_full = git("rev-parse", "HEAD", cwd=work)
    sha1_short = git("rev-parse", "--short", "HEAD", cwd=work)
    git("push", "-u", "origin", "main", cwd=work)

    git("clone", "--branch", "main", str(origin), str(clone), cwd=tmp_path)

    # Push broken v2 commit
    (work / "BROKEN.txt").write_text("bad release\n", encoding="utf-8")
    git("add", "BROKEN.txt", cwd=work)
    git("commit", "-m", "feat: broken v2", cwd=work)
    sha2_full = git("rev-parse", "HEAD", cwd=work)
    git("push", "origin", "main", cwd=work)

    # Simulate uv sync failing after git pull -> must auto-rollback to sha1
    fake_bin = tmp_path / "fake_uv_bin"
    fake_bin.mkdir(parents=True, exist_ok=True)
    uv_count_file = tmp_path / "uv_calls.txt"
    uv_shim = fake_bin / "uv"
    uv_shim.write_text(
        "#!/usr/bin/env sh\n"
        f'if [ "$1" = "sync" ]; then\n'
        f'  c=0; [ -f "{uv_count_file}" ] && c=$(cat "{uv_count_file}")\n'
        f'  c=$((c + 1)); echo "$c" > "{uv_count_file}"\n'
        '  if [ "$c" -eq 1 ]; then echo "simulated dependency resolution failure" >&2; exit 1; fi\n'
        "  exit 0\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    uv_shim.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}")

    failed = perform_update(
        app_dir=clone,
        branch="main",
        agent_only=True,
        restart_services=False,
        sync_deps=True,
    )
    assert failed.ok is False
    assert failed.rolled_back is True
    assert failed.updated is False
    assert failed.current_sha == sha1_short
    assert git("rev-parse", "HEAD", cwd=clone) == sha1_full
    assert not (clone / "BROKEN.txt").exists()

    # Subsequent update succeeds cleanly with real uv shim (call 2 exits 0)
    ok_res = perform_update(
        app_dir=clone,
        branch="main",
        agent_only=True,
        restart_services=False,
        sync_deps=False,
    )
    assert ok_res.ok is True and ok_res.updated is True
    assert git("rev-parse", "HEAD", cwd=clone) == sha2_full
    assert (clone / "BROKEN.txt").exists()

    rb = perform_rollback(
        app_dir=clone,
        agent_only=True,
        restart_services=False,
        sync_deps=False,
    )
    assert rb.ok is True
    assert rb.rolled_back is True
    assert rb.current_sha == sha1_short
    assert git("rev-parse", "HEAD", cwd=clone) == sha1_full
    assert not (clone / "BROKEN.txt").exists()


def test_perform_update_requires_signed_commit_when_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path / "data_root"))
    monkeypatch.setenv("SPLITCH_REQUIRE_SIGNED_UPDATES", "1")

    origin = tmp_path / "origin.git"
    work = tmp_path / "work"
    clone = tmp_path / "clone"

    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Splitch Test",
        "GIT_AUTHOR_EMAIL": "test@splitch.local",
        "GIT_COMMITTER_NAME": "Splitch Test",
        "GIT_COMMITTER_EMAIL": "test@splitch.local",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
    }

    def git(*args: str, cwd: Path) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            env=git_env,
            check=True,
            capture_output=True,
            text=True,
        )
        return proc.stdout.strip()

    origin.mkdir()
    git("init", "--bare", "--initial-branch=main", cwd=origin)
    work.mkdir()
    git("init", "--initial-branch=main", cwd=work)
    git("remote", "add", "origin", str(origin), cwd=work)
    (work / "pyproject.toml").write_text('[project]\nname = "splitch"\n', encoding="utf-8")
    git("add", "pyproject.toml", cwd=work)
    git("-c", "commit.gpgsign=false", "commit", "-m", "chore: initial commit", cwd=work)
    git("push", "-u", "origin", "main", cwd=work)

    git("clone", "--branch", "main", str(origin), str(clone), cwd=tmp_path)
    old_full_sha = git("rev-parse", "HEAD", cwd=clone)
    old_short_sha = git("rev-parse", "--short", "HEAD", cwd=clone)

    # Push an unsigned update commit to the bare remote
    (work / "UNSIGNED.txt").write_text("unsigned update\n", encoding="utf-8")
    git("add", "UNSIGNED.txt", cwd=work)
    git("-c", "commit.gpgsign=false", "commit", "-m", "feat: unsigned update", cwd=work)
    git("push", "origin", "main", cwd=work)

    res = perform_update(
        app_dir=clone,
        branch="main",
        agent_only=True,
        restart_services=False,
        sync_deps=False,
    )
    assert res.ok is False
    assert "Signed update verification failed" in (res.error or "")
    assert res.updated is False
    assert res.previous_sha == old_short_sha
    assert res.current_sha == old_short_sha
    assert git("rev-parse", "HEAD", cwd=clone) == old_full_sha
    assert not (clone / "UNSIGNED.txt").exists()


def test_install_sh_syntax_and_local_install_uninstall(tmp_path: Path) -> None:
    install_sh = REPO_ROOT / "install.sh"
    assert install_sh.exists()

    # Verify strict POSIX sh syntax
    chk = subprocess.run(["sh", "-n", str(install_sh)], capture_output=True, text=True, check=False)
    assert chk.returncode == 0, chk.stderr

    # Run real --local install into isolated temp home, data & bin dirs (zero impact on real $HOME or systemd)
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    bin_dir = tmp_path / "bin"
    data_root = tmp_path / "data_root"
    env = {
        **os.environ,
        "HOME": str(fake_home),
        "XDG_CONFIG_HOME": str(fake_home / ".config"),
        "XDG_DATA_HOME": str(fake_home / ".local" / "share"),
        "XDG_RUNTIME_DIR": str(tmp_path / "runtime"),
        "DBUS_SESSION_BUS_ADDRESS": "",
        "SPLITCH_DATA_ROOT": str(data_root),
        "SPLITCH_YES": "1",
    }

    inst = subprocess.run(
        [
            "sh",
            str(install_sh),
            "--local",
            "--no-ui-build",
            "--no-desktop",
            "--engine",
            "none",
            "--bin-dir",
            str(bin_dir),
        ],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert inst.returncode == 0, inst.stdout + "\n" + inst.stderr

    shim = bin_dir / "splitch"
    assert shim.exists() and os.access(shim, os.X_OK)
    meta_path = data_root / "install_meta.json"
    assert meta_path.exists()
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta["mode"] == "local"
    assert meta["repo_url"] == DEFAULT_REPO_URL
    assert DEFAULT_REPO_URL == "https://github.com/RaveAgainstTheMachine/splitch.git"
    ps1_text = (REPO_ROOT / "install.ps1").read_text(encoding="utf-8")
    sh_text = install_sh.read_text(encoding="utf-8")
    assert DEFAULT_REPO_URL in ps1_text
    assert "verify_sha256" in sh_text and "pinned_uv_sha256" in sh_text and "pinned_node_sha256" in sh_text
    assert "f68d291c75783122dad58ab77def0e13f3233f358731db5d6d7e8715603b928f" in sh_text
    assert "d97f6cf3dcda8aac8401ffc168b0e6b6debb387a10816752e40e4bc88de33fa2" in sh_text
    assert "astral.sh/uv/install.sh | sh" not in sh_text
    assert "Assert-Sha256Match" in ps1_text and "$PinnedUvSha256" in ps1_text and "$PinnedNodeSha256" in ps1_text
    assert "a38b8d1902b7cfbc76b423ba1bb456f623f42064cdc72628b6075b89afd1019a" in ps1_text
    assert "4263b6f719b291ceec663d4416100e745429f3981e76eb97d362409e635e3366" in ps1_text
    assert "astral.sh/uv/install.ps1 | iex" not in ps1_text
    assert Path(meta["install_dir"]).resolve() == REPO_ROOT.resolve()

    # Verify installed global shim actually executes `splitch version`
    ver = subprocess.run([str(shim), "version"], capture_output=True, text=True, timeout=15, check=False)
    assert ver.returncode == 0 and "splitch " in ver.stdout

    # Verify --uninstall cleans up shim & metadata cleanly
    uninst = subprocess.run(
        ["sh", str(install_sh), "--uninstall", "--bin-dir", str(bin_dir)],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert uninst.returncode == 0, uninst.stderr
    assert not shim.exists()
    assert not meta_path.exists()
    assert "[1/7]" in inst.stdout and "[7/7]" in inst.stdout


def test_terminal_progress_bar_spinner_and_osc_sequences() -> None:
    import io

    from backend.shared.progress import TerminalProgress

    # TTY mode: emits Unicode bar, OSC 9;4 progress, and clears OSC on exit
    buf = io.StringIO()
    prog = TerminalProgress(stream=buf, force_tty=True, enable_osc=True)
    with prog.download("llama.tar.gz", 1024 * 1024) as bar:
        bar.advance(512 * 1024)
        bar.advance(512 * 1024)
    out = buf.getvalue()
    assert "━" in out
    assert "100%" in out
    assert "\x1b]9;4;1;" in out
    assert "\x1b]9;4;0;0\x1b\\" in out

    # StepSpinner TTY mode: emits indeterminate OSC 9;4;3 and clears on completion
    sbuf = io.StringIO()
    sprog = TerminalProgress(stream=sbuf, force_tty=True, enable_osc=True)
    with sprog.step("Extracting archive", done_label="Extracted archive"):
        pass
    sout = sbuf.getvalue()
    assert "Extracted archive" in sout
    assert "\x1b]9;4;3;0\x1b\\" in sout
    assert "\x1b]9;4;0;0\x1b\\" in sout

    # Non-TTY / CI mode: clean single-line output with zero OSC or CR escape noise
    nbuf = io.StringIO()
    nprog = TerminalProgress(stream=nbuf, force_tty=False, enable_osc=True)
    with nprog.download("sd.zip", 2048) as bar:
        bar.advance(2048)
    with nprog.step("Syncing"):
        pass
    nout = nbuf.getvalue()
    assert "\x1b]" not in nout
    assert "\r" not in nout
    assert "✓ sd.zip" in nout
    assert "✓ Syncing" in nout


def test_tray_action_check_updates_and_snapshot_indicator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    import subprocess
    import sys
    import time

    import httpx

    from backend.desktop import tray as tray_mod

    def _git(*args: str, cwd: Path | None = None) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout.strip()

    # Real notify-send shim on PATH + real git remote/clone (zero internal mocks)
    monkeypatch.setattr(sys, "platform", "linux")
    fake_bin = tmp_path / "tray_bin"
    fake_bin.mkdir(parents=True, exist_ok=True)
    notify_log = tmp_path / "notify.log"
    ns = fake_bin / "notify-send"
    ns.write_text(
        f'#!/usr/bin/env sh\nprintf "%s\\n" "$*" >> "{notify_log}"\nexit 0\n',
        encoding="utf-8",
    )
    ns.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}")

    bare = tmp_path / "tray_remote.git"
    seed = tmp_path / "tray_seed"
    clone = tmp_path / "tray_clone"
    _git("init", "--bare", str(bare))
    seed.mkdir()
    _git("init", "-b", "main", cwd=seed)
    _git("config", "user.email", "t@example.com", cwd=seed)
    _git("config", "user.name", "Test", cwd=seed)
    (seed / "README.md").write_text("base\n", encoding="utf-8")
    (seed / "pyproject.toml").write_text('[project]\nname = "splitch"\nversion = "0.72.3"\n', encoding="utf-8")
    _git("add", "-A", cwd=seed)
    _git("commit", "-m", "base", cwd=seed)
    _git("remote", "add", "origin", str(bare), cwd=seed)
    _git("push", "-u", "origin", "main", cwd=seed)
    _git("clone", "--branch", "main", str(bare), str(clone))
    monkeypatch.setenv("SPLITCH_HOME", str(clone))
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path / "tray_data"))
    monkeypatch.setenv("SPLITCH_UPDATE_REMOTE", "origin")
    (tmp_path / "tray_data").mkdir(parents=True, exist_ok=True)
    (tmp_path / "tray_data" / "install_meta.json").write_text(
        json.dumps(
            {
                "install_dir": str(clone),
                "mode": "source",
                "branch": "main",
                "repo_url": str(bare),
            }
        ),
        encoding="utf-8",
    )

    # External HTTP boundary for engine update check
    monkeypatch.setattr(
        httpx,
        "get",
        lambda *_a, **_kw: httpx.Response(200, json={"tag_name": "b9000", "assets": []}),
    )

    ctrl = tray_mod.TrayController("http://127.0.0.1:8080")

    # 1) Push 4 commits upstream -> check_update reports behind_count == 4
    for i in range(4):
        (seed / f"c{i}.txt").write_text(f"commit {i}\n", encoding="utf-8")
        _git("add", "-A", cwd=seed)
        _git("commit", "-m", f"commit {i}", cwd=seed)
    _git("push", "origin", "main", cwd=seed)

    ctrl.action_check_updates()
    for _ in range(150):
        if (
            "4 behind" in ctrl.update_note
            and notify_log.is_file()
            and "4 behind" in notify_log.read_text(encoding="utf-8")
        ):
            break
        time.sleep(0.05)
    assert "4 behind" in ctrl.update_note
    assert notify_log.is_file() and "4 behind" in notify_log.read_text(encoding="utf-8")

    # 2) Fast-forward local clone to tip -> up-to-date path reports local_sha
    _git("pull", "--ff-only", "origin", "main", cwd=clone)
    tip_short = _git("rev-parse", "--short", "HEAD", cwd=clone)
    ctrl.action_check_updates()
    for _ in range(150):
        if tip_short in ctrl.update_note:
            break
        time.sleep(0.05)
    assert tip_short in ctrl.update_note

    # 3) Live /ws/status snapshot update_summary indicator
    ctrl.apply_snapshot(
        {
            "version": "0.10.3",
            "nodes": [],
            "control": {"gaming_mode": False, "force_node": "auto"},
            "update_summary": {
                "update_available": True,
                "behind_count": 2,
                "local_sha": "1111111",
                "remote_sha": "3333333",
                "checked_at": time.time(),
            },
        },
        sync_desktop=False,
    )
    assert ctrl.update_note == "Update available (2 commits)"
    _, body = ctrl.tooltip_summary()
    assert "Update available (2 commits)" in body

    ctrl.apply_snapshot(
        {
            "version": "0.10.3",
            "nodes": [],
            "control": {"gaming_mode": False, "force_node": "auto"},
            "update_summary": {
                "update_available": False,
                "behind_count": 0,
                "local_sha": "3333333",
                "remote_sha": "3333333",
                "checked_at": time.time(),
            },
        },
        sync_desktop=False,
    )
    assert ctrl.update_note == ""


def test_coordinated_cluster_update_success_and_partial_failure_rollback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import subprocess
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    import httpx

    from backend.router import app as router_mod
    from backend.shared.models import (
        ClusterUpdateJob,
        ClusterUpdateRequest,
        NodeStatus,
    )

    def _git(*args: str, cwd: Path | None = None) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout.strip()

    # Real local git repo for router perform_update() (no internal mocks)
    bare = tmp_path / "router_remote.git"
    seed = tmp_path / "router_seed"
    clone = tmp_path / "router_clone"
    _git("init", "--bare", str(bare))
    seed.mkdir()
    _git("init", "-b", "main", cwd=seed)
    _git("config", "user.email", "t@example.com", cwd=seed)
    _git("config", "user.name", "Test", cwd=seed)
    (seed / "pyproject.toml").write_text('[project]\nname = "splitch"\nversion = "0.72.0"\n', encoding="utf-8")
    (seed / "dashboard" / "dist").mkdir(parents=True)
    (seed / "dashboard" / "dist" / "index.html").write_text("<html></html>\n", encoding="utf-8")
    _git("add", "-A", cwd=seed)
    _git("commit", "-m", "v1", cwd=seed)
    _git("remote", "add", "origin", str(bare), cwd=seed)
    _git("push", "-u", "origin", "main", cwd=seed)
    _git("clone", "--branch", "main", str(bare), str(clone))
    (seed / "UPDATED.txt").write_text("v2\n", encoding="utf-8")
    _git("add", "-A", cwd=seed)
    _git("commit", "-m", "v2", cwd=seed)
    _git("push", "origin", "main", cwd=seed)
    monkeypatch.setenv("SPLITCH_HOME", str(clone))
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path / "router_data"))
    monkeypatch.setenv("SPLITCH_UPDATE_REMOTE", "origin")
    (tmp_path / "router_data").mkdir(parents=True, exist_ok=True)
    (tmp_path / "router_data" / "install_meta.json").write_text(
        json.dumps(
            {
                "install_dir": str(clone),
                "mode": "source",
                "branch": "main",
                "repo_url": str(bare),
            }
        ),
        encoding="utf-8",
    )

    calls: list[tuple[str, str, dict]] = []
    mode = {"fail_b": False}

    def _start_worker(node_id: str) -> tuple[ThreadingHTTPServer, str]:
        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args) -> None:
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
                calls.append((node_id, self.path, body))
                if self.path == "/system/rollback":
                    resp = {
                        "ok": True,
                        "updated": True,
                        "rolled_back": True,
                        "previous_sha": "bbb2222",
                        "current_sha": "aaa1111",
                        "steps": ["Rolled back to aaa1111"],
                        "error": None,
                    }
                elif mode["fail_b"] and node_id == "worker-b":
                    resp = {
                        "ok": False,
                        "updated": False,
                        "rolled_back": True,
                        "previous_sha": "aaa1111",
                        "current_sha": "aaa1111",
                        "steps": ["uv sync failed"],
                        "error": "uv sync failed",
                    }
                else:
                    resp = {
                        "ok": True,
                        "updated": True,
                        "rolled_back": False,
                        "previous_sha": "aaa1111",
                        "current_sha": "bbb2222",
                        "steps": ["Pulled 1 commit"],
                        "error": None,
                    }
                raw = json.dumps(resp).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return srv, f"http://127.0.0.1:{srv.server_address[1]}"

    srv_a, _url_a = _start_worker("worker-a")
    srv_b, _url_b = _start_worker("worker-b")
    port_a = srv_a.server_address[1]
    port_b = srv_b.server_address[1]

    # Route non-loopback hostnames to real loopback ThreadingHTTPServer ports so
    # `_is_colocated_agent()` treats them as remote workers without internal mocks.
    orig_async_post = httpx.AsyncClient.post

    async def _rewritten_post(self, url, *a, **kw):
        s_url = str(url).replace(f"worker-a.test:{port_a}", f"127.0.0.1:{port_a}").replace(
            f"worker-b.test:{port_b}", f"127.0.0.1:{port_b}"
        )
        return await orig_async_post(self, s_url, *a, **kw)

    monkeypatch.setattr(httpx.AsyncClient, "post", _rewritten_post)
    monkeypatch.setenv("SPLITCH_UPDATE_REMOTE", "origin")

    old_nodes = dict(router_mod.cluster.nodes)
    try:
        router_mod.cluster.nodes.clear()
        router_mod.cluster.nodes["worker-a"] = NodeStatus(
            node_id="worker-a",
            display_name="Worker A",
            role="gpu",
            agent_url=f"http://worker-a.test:{port_a}",
            engine_url="http://worker-a.test:18081",
            online=True,
        )
        router_mod.cluster.nodes["worker-b"] = NodeStatus(
            node_id="worker-b",
            display_name="Worker B",
            role="gpu",
            agent_url=f"http://worker-b.test:{port_b}",
            engine_url="http://worker-b.test:18082",
            online=True,
        )

        # Case A: Both workers succeed -> real router perform_update() pulls commit and marks restarting
        job_ok = ClusterUpdateJob(id="job-ok", action="update", status="running")
        asyncio.run(
            router_mod._run_cluster_update_job(
                job_ok, ClusterUpdateRequest(with_engine=False, rollback_on_failure=True)
            )
        )
        assert job_ok.status == "restarting"
        assert job_ok.router_restarting is True
        assert (clone / "UPDATED.txt").is_file()
        assert {c[0] for c in calls} == {"worker-a", "worker-b"}

        # Case B: worker-a succeeds, worker-b fails -> router aborted, worker-a rolled back
        calls.clear()
        mode["fail_b"] = True
        job_fail = ClusterUpdateJob(id="job-fail", action="update", status="running")
        asyncio.run(
            router_mod._run_cluster_update_job(
                job_fail, ClusterUpdateRequest(with_engine=False, rollback_on_failure=True)
            )
        )
        assert job_fail.status == "aborted"
        assert job_fail.router_restarting is False
        assert job_fail.rolled_back is True
        rb_calls = [c for c in calls if c[1] == "/system/rollback"]
        assert len(rb_calls) == 1
        assert rb_calls[0][0] == "worker-a"
        assert rb_calls[0][2]["to_sha"] == "aaa1111"
    finally:
        srv_a.shutdown()
        srv_a.server_close()
        srv_b.shutdown()
        srv_b.server_close()
        router_mod.cluster.nodes.clear()
        router_mod.cluster.nodes.update(old_nodes)


def test_mlx_engine_install_platform_gate_and_dry_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from backend.shared import engines as eng_mod

    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))

    import platform

    import httpx

    # Non-macOS host is cleanly rejected
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    res_linux = eng_mod.install_or_update_engine("mlx-lm", dry_run=True)
    assert res_linux.ok is False
    assert "Apple Silicon" in (res_linux.error or "")

    # macOS arm64 dry-run resolves tested ceiling by default, and PyPI version on latest channel
    monkeypatch.setattr(platform, "system", lambda: "Darwin")
    monkeypatch.setattr(platform, "machine", lambda: "arm64")
    orig_client_get = httpx.Client.get
    monkeypatch.setattr(
        httpx.Client,
        "get",
        lambda self, url, *a, **kw: httpx.Response(
            200, json={"info": {"version": "0.24.1"}}, request=httpx.Request("GET", str(url))
        )
        if "pypi.org" in str(url)
        else orig_client_get(self, url, *a, **kw),
    )
    res_tested = eng_mod.install_or_update_engine("mlx-lm", dry_run=True, bin_dir=tmp_path / "bin")
    assert res_tested.ok is True
    assert res_tested.action == "dry-run"
    assert res_tested.backend == "metal"
    assert res_tested.current_tag == eng_mod.TESTED_ENGINE_VERSIONS["mlx-lm"]

    res_mac = eng_mod.install_or_update_engine(
        "mlx-lm", channel="latest", dry_run=True, bin_dir=tmp_path / "bin"
    )
    assert res_mac.ok is True
    assert res_mac.action == "dry-run"
    assert res_mac.backend == "metal"
    assert res_mac.current_tag == "0.24.1"
    assert any("splitch-mlx-server" in s for s in res_mac.steps)


def test_mlx_agent_discovery_local_scan_and_router_search(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import asyncio

    import httpx

    from backend.agent import main as agent_mod
    from backend.shared.mlx_server import discover_mlx_models

    # 1) Local MLX model directory scan & discovery
    mlx_dir = tmp_path / "mlx" / "mlx-community--Qwen3-4B-4bit"
    mlx_dir.mkdir(parents=True)
    (mlx_dir / "config.json").write_text('{"model_type":"qwen3"}', encoding="utf-8")
    (mlx_dir / "model.safetensors").write_bytes(b"\x00" * 1024)

    monkeypatch.setattr(agent_mod, "STORAGE_PATH", str(tmp_path))
    scanned = agent_mod._scan_local_mlx_models()
    assert len(scanned) == 1
    assert scanned[0].filename == "mlx-community--Qwen3-4B-4bit"
    assert scanned[0].format == "mlx"

    discovered = discover_mlx_models(tmp_path / "mlx")
    assert "mlx-community/Qwen3-4B-4bit" in discovered

    # 2) Agent _collect_engine_models detects mlx-lm via /health + /v1/models
    def _mock_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok", "engine": "mlx-lm"})
        if request.url.path == "/v1/models":
            return httpx.Response(
                200,
                json={
                    "object": "list",
                    "data": [
                        {
                            "id": "mlx-community/Qwen3-4B-4bit",
                            "owned_by": "mlx-lm",
                            "status": {"value": "loaded"},
                        }
                    ],
                },
            )
        return httpx.Response(404)

    async def _probe():
        transport = httpx.MockTransport(_mock_handler)
        async with httpx.AsyncClient(transport=transport) as client:
            return await agent_mod._collect_engine_models(client)

    monkeypatch.setattr(agent_mod, "ENGINE_URL", "http://mlx.mock:8081")
    healthy, kind, models, _ = asyncio.run(_probe())
    assert healthy is True
    assert kind == "mlx-lm"
    assert len(models) == 1
    assert models[0].id == "mlx-community/Qwen3-4B-4bit"
    assert models[0].status == "loaded"

    # 3) Router GET /api/models/search?format=mlx forwards filter=mlx to HF
    seen_params: list[str] = []

    class _FakeResp:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> list:
            return []

    class _FakeAsyncClient:
        def __init__(self, **_kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a) -> None:
            return None

        async def get(self, _url: str, params=None):
            seen_params.extend([f"{k}={v}" for k, v in (params or [])])
            return _FakeResp()

    from backend.router import models_api as models_api_mod

    monkeypatch.setattr(models_api_mod.httpx, "AsyncClient", _FakeAsyncClient)
    tc = TestClient(router_app)
    r = tc.get("/api/models/search?q=qwen&format=mlx")
    assert r.status_code == 200
    assert "filter=mlx" in seen_params


def test_strata_process_allowlist_and_engine_detection(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    import httpx

    from backend.agent import main as agent_mod
    from backend.shared.gpu_probe import parse_nvidia_pmon

    # 1) strata-server VRAM is classified as LLM (is_llm == True)
    procs = parse_nvidia_pmon(
        "# gpu pid type fb mem enc dec jpg ofa command\n"
        "0 4242 C 14336 - 0 0 0 0 strata-server\n"
    )
    assert len(procs) == 1
    assert procs[0].is_llm is True

    # 2) Agent _collect_engine_models detects engine=="strata" via /health and /v1/models
    def _mock_health_strata(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok", "engine": "strata"})
        if request.url.path == "/v1/models":
            return httpx.Response(
                200,
                json={"object": "list", "data": [{"id": "Qwen3.8-Flash-Next"}]},
            )
        return httpx.Response(404)

    def _mock_models_strata(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return httpx.Response(
                200,
                json={
                    "object": "list",
                    "data": [{"id": "strata", "owned_by": "strata"}],
                },
            )
        return httpx.Response(404)

    async def _probe(handler) -> tuple:
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            return await agent_mod._collect_engine_models(client)

    monkeypatch.setattr(agent_mod, "ENGINE_URL", "http://strata.mock:8081")
    h1, k1, m1, _ = asyncio.run(_probe(_mock_health_strata))
    assert h1 is True and k1 == "strata" and m1[0].id == "Qwen3.8-Flash-Next"
    assert m1[0].status == "loaded"

    h2, k2, m2, _ = asyncio.run(_probe(_mock_models_strata))
    assert h2 is True and k2 == "strata" and m2[0].id == "strata"


def test_install_ps1_avoids_unsigned_venv_trampoline_and_handles_sac() -> None:
    ps1_text = (REPO_ROOT / "install.ps1").read_text(encoding="utf-8")

    assert ".venv\\Scripts\\splitch.exe" not in ps1_text
    assert ".venv\\Scripts\\python.exe" in ps1_text
    assert "-m backend.cli" in ps1_text
    assert "Test-SmartAppControlEnabled" in ps1_text
    assert "VerifiedAndReputablePolicyState" in ps1_text


def test_windows_release_workflow_valid() -> None:
    wf_path = REPO_ROOT / ".github" / "workflows" / "release-windows.yml"
    assert wf_path.exists()
    wf_text = wf_path.read_text(encoding="utf-8")

    try:
        import yaml  # type: ignore[import-untyped]
    except ImportError:
        yaml = None

    if yaml is not None:
        data = yaml.safe_load(wf_text)
        assert isinstance(data, dict)
        triggers = data.get("on") if "on" in data else data.get(True)
        assert isinstance(triggers, dict)
        assert "v*" in (triggers.get("push", {}).get("tags") or [])
        jobs = data.get("jobs") or {}
        job = jobs.get("build-windows-bundle") or next(iter(jobs.values()))
        assert job["runs-on"] == "windows-latest"
        steps = job.get("steps") or []
        runs = "\n".join(str(s.get("run", "")) for s in steps)
        assert "pyinstaller" in runs
        assert "splitch.exe" in runs and "version" in runs
        assert not any("secrets." in str(s.get("if", "")) for s in steps)
        assert "gh release upload" in runs
    else:
        assert "runs-on: windows-latest" in wf_text
        assert "pyinstaller" in wf_text
        assert "splitch.exe" in wf_text and "version" in wf_text
        assert "gh release upload" in wf_text


def test_install_sh_models_dir_and_ps1_storage_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_sh = REPO_ROOT / "install.sh"
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    bin_dir = tmp_path / "bin"
    data_root = tmp_path / "data_root"
    models_dir = tmp_path / "custom-models"
    env = {
        **os.environ,
        "HOME": str(fake_home),
        "XDG_CONFIG_HOME": str(fake_home / ".config"),
        "XDG_DATA_HOME": str(fake_home / ".local" / "share"),
        "XDG_RUNTIME_DIR": str(tmp_path / "runtime"),
        "DBUS_SESSION_BUS_ADDRESS": "",
        "SPLITCH_DATA_ROOT": str(data_root),
        "SPLITCH_YES": "1",
    }

    inst = subprocess.run(
        [
            "sh",
            str(install_sh),
            "--local",
            "--no-ui-build",
            "--no-desktop",
            "--engine",
            "none",
            "--bin-dir",
            str(bin_dir),
            "--models-dir",
            str(models_dir),
        ],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert inst.returncode == 0, inst.stdout + "\n" + inst.stderr
    assert models_dir.is_dir()

    meta_path = data_root / "install_meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta["storage_path"] == str(models_dir)

    shim_text = (bin_dir / "splitch").read_text(encoding="utf-8")
    assert "SPLITCH_STORAGE_PATH" in shim_text
    assert str(models_dir) in shim_text

    # Agent _default_storage_path() resolves storage_path from install_meta.json when env var unset
    from backend.agent import main as agent_mod

    monkeypatch.delenv("SPLITCH_STORAGE_PATH", raising=False)
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(data_root))
    assert agent_mod._default_storage_path() == str(models_dir)

    uninst = subprocess.run(
        ["sh", str(install_sh), "--uninstall", "--bin-dir", str(bin_dir)],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert uninst.returncode == 0, uninst.stderr

    ps1_text = (REPO_ROOT / "install.ps1").read_text(encoding="utf-8")
    assert "[string]$ModelsDir" in ps1_text
    assert "SPLITCH_STORAGE_PATH" in ps1_text
    assert '$Meta["storage_path"]' in ps1_text


def test_install_ps1_is_bom_free_pure_ascii() -> None:
    """Windows PowerShell 5.1 fails to parse UTF-8 BOM / non-ASCII over irm | iex."""
    raw = (REPO_ROOT / "install.ps1").read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), "install.ps1 must not have a UTF-8 BOM"
    non_ascii = sorted({c for c in raw.decode("utf-8", "replace") if ord(c) > 0x7F})
    assert not non_ascii, f"install.ps1 must be pure ASCII, found: {non_ascii}"


def test_install_ps1_zero_prereq_and_three_tier_uninstaller() -> None:
    """Verify install.ps1 handles fresh Windows prerequisites and 3-tier uninstall."""
    ps1 = (REPO_ROOT / "install.ps1").read_text(encoding="utf-8")
    # Fresh Windows 11 prerequisites
    assert "Microsoft.VCRedist.2015+" in ps1
    assert "Git.Git" in ps1
    assert "archive/refs/" in ps1  # zero-git GitHub archive fallback
    assert "installed_components" in ps1
    # 3-tier uninstaller & Windows Installed Apps registration
    for flag in ("[switch]$KeepAll", "[switch]$KeepModels", "[switch]$Purge", "[switch]$UninstallPrereqs"):
        assert flag in ps1
    assert "Remove-UserPathEntry" in ps1
    assert "Stop-SplitchProcesses" in ps1
    assert r"HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\Splitch" in ps1
    assert "uninstall.ps1" in ps1


def test_windows_inno_setup_script_and_release_workflow() -> None:
    """Verify Inno Setup installer script is pure ASCII and wired into release-windows.yml."""
    iss_path = REPO_ROOT / "infra" / "windows" / "splitch.iss"
    raw = iss_path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    assert all(b < 128 for b in raw), "splitch.iss must be pure ASCII"
    iss = raw.decode("ascii")
    for section in ("[Setup]", "[Tasks]", "[Files]", "[Icons]", "[Run]", "[Code]"):
        assert section in iss
    for mode_arg in ("/KEEPALL", "/KEEPMODELS", "/PURGE"):
        assert mode_arg in iss
    assert "Splitch-Setup-v{#MyAppVersion}-win-x64" in iss
    assert "RemoveDirFromUserPath" in iss
    assert "Microsoft.VCRedist.2015+.x64" in iss

    wf = (REPO_ROOT / ".github" / "workflows" / "release-windows.yml").read_text(encoding="utf-8")
    assert "infra\\windows\\splitch.iss" in wf
    assert "Splitch-Setup-v$verNoV-win-x64.exe" in wf
    assert '"release-out\\$exeName"' in wf


def test_install_ps1_execution_policy_mitigation_and_npm_cmd_resolution() -> None:
    """Verify install.ps1 mitigates restricted ExecutionPolicy and avoids bare npm (.ps1)."""
    import re

    raw = (REPO_ROOT / "install.ps1").read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    assert all(b < 128 for b in raw), "install.ps1 must remain pure ASCII"
    ps1 = raw.decode("ascii")

    # ExecutionPolicy detection and process-scoped mitigation with GPO/system-lock fallback
    assert "function Test-AndMitigateExecutionPolicy" in ps1
    for policy in ('"Restricted"', '"AllSigned"', '"Undefined"'):
        assert policy in ps1
    assert "Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass -Force -ErrorAction Stop" in ps1
    assert "Test-AndMitigateExecutionPolicy | Out-Null" in ps1

    # Explicit npm.cmd resolver avoiding .ps1 shims under restricted policies
    assert "function Resolve-NpmCommand" in ps1
    assert 'Get-Command npm.cmd -ErrorAction SilentlyContinue' in ps1
    assert '.EndsWith(".ps1")' in ps1
    assert '$NpmCmd = Resolve-NpmCommand' in ps1

    # Never invoke bare `& npm` (which resolves to npm.ps1 before npm.cmd in PowerShell)
    bare_npm_calls = re.findall(r"&\s+npm(?:\s|$)", ps1)
    assert not bare_npm_calls, f"Found bare '& npm' invocation(s): {bare_npm_calls}"

    # Step 5 must check $LASTEXITCODE -ne 0 after both npm ci/install and npm run build
    step5_match = re.search(
        r"# Step 5:.*?# Step 6:", ps1, flags=re.DOTALL
    )
    assert step5_match is not None, "Step 5 block not found in install.ps1"
    step5 = step5_match.group(0)
    assert "& $NpmCmd ci --no-audit --no-fund" in step5
    assert "& $NpmCmd install --no-audit --no-fund" in step5
    assert "& $NpmCmd run build" in step5
    assert step5.count("$LASTEXITCODE -ne 0") >= 2
    assert step5.index("& $NpmCmd run build") > step5.index("$LASTEXITCODE -ne 0")
    assert step5.rindex("$LASTEXITCODE -ne 0") > step5.index("& $NpmCmd run build")

    # Uninstaller hint must bypass ExecutionPolicy
    assert 'powershell -ExecutionPolicy Bypass -File `"$UninstWrapper`"' in ps1


def test_find_node_bin_windows_npm_cmd_and_managed_node(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify _find_node_bin prefers npm.cmd and discovers managed Windows node.exe."""
    from backend.shared import updater as upd_mod

    def _make_fake_node(path: Path, output: str = "v22.14.0", exit_code: int = 0) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f"#!/bin/sh\necho '{output}'\nexit {exit_code}\n",
            encoding="utf-8",
        )
        path.chmod(0o755)
        fake_nodes[str(path)] = (output, exit_code)
        return path

    fake_nodes: dict[str, tuple[str, int]] = {}
    if os.name == "nt":
        real_subproc_run = subprocess.run

        def _win_fake_run(cmd, *args, **kwargs):
            if isinstance(cmd, list) and cmd and str(cmd[0]) in fake_nodes:
                out, rc = fake_nodes[str(cmd[0])]
                return subprocess.CompletedProcess(cmd, rc, stdout=f"{out}\n" if out else "", stderr="")
            return real_subproc_run(cmd, *args, **kwargs)

        monkeypatch.setattr(subprocess, "run", _win_fake_run)

    data_root = tmp_path / "data_root"
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(data_root))

    # 1) On win32, PATH npm.cmd must win over PATH npm (e.g., npm.ps1 shim)
    path_bin = tmp_path / "path_bin"
    node_exe = _make_fake_node(path_bin / "node.exe", "v22.14.0")
    npm_ps1 = path_bin / "npm.ps1"
    npm_ps1.write_text("# ps1 shim", encoding="utf-8")
    npm_cmd = path_bin / "npm.cmd"
    npm_cmd.write_text("@echo off\r\n", encoding="utf-8")

    monkeypatch.setattr(upd_mod.sys, "platform", "win32")
    monkeypatch.setattr(
        upd_mod.shutil,
        "which",
        lambda name: {
            "node": str(node_exe),
            "npm.cmd": str(npm_cmd),
            "npm": str(npm_ps1),
        }.get(name),
    )
    node_p, npm_p, ver = upd_mod._find_node_bin()
    assert node_p == str(node_exe)
    assert npm_p == str(npm_cmd)
    assert ver == "22.14.0"

    # 2) On win32, when npm.cmd is absent from PATH, fallback to shutil.which("npm")
    monkeypatch.setattr(
        upd_mod.shutil,
        "which",
        lambda name: {
            "node": str(node_exe),
            "npm": str(npm_ps1),
        }.get(name),
    )
    node_p, npm_p, ver = upd_mod._find_node_bin()
    assert node_p == str(node_exe)
    assert npm_p == str(npm_ps1)
    assert ver == "22.14.0"

    # 3) On win32, when PATH has no node, discover managed <SPLITCH_DATA_ROOT>/node/node.exe + npm.cmd
    managed_root = data_root / "node"
    managed_node = _make_fake_node(managed_root / "node.exe", "v22.14.0")
    managed_npm_cmd = managed_root / "npm.cmd"
    managed_npm_cmd.write_text("@echo off\r\n", encoding="utf-8")

    monkeypatch.setattr(upd_mod.shutil, "which", lambda _name: None)
    node_p, npm_p, ver = upd_mod._find_node_bin()
    assert node_p == str(managed_node)
    assert npm_p == str(managed_npm_cmd)
    assert ver == "22.14.0"

    # 4) Managed node.exe without npm.cmd returns npm_path=None rather than crashing
    managed_npm_cmd.unlink()
    node_p, npm_p, ver = upd_mod._find_node_bin()
    assert node_p == str(managed_node)
    assert npm_p is None
    assert ver == "22.14.0"

    # 5) Non-zero node.exe exit is ignored cleanly
    _make_fake_node(managed_root / "node.exe", "", exit_code=1)
    assert upd_mod._find_node_bin() == (None, None, "")

    # 6) On Linux, Windows-only managed node/node.exe is not selected and npm.cmd is not preferred
    _make_fake_node(managed_root / "node.exe", "v22.14.0", exit_code=0)
    monkeypatch.setattr(upd_mod.sys, "platform", "linux")
    assert upd_mod._find_node_bin() == (None, None, "")

    monkeypatch.setattr(
        upd_mod.shutil,
        "which",
        lambda name: {
            "node": str(node_exe),
            "npm.cmd": str(npm_cmd),
            "npm": str(path_bin / "npm"),
        }.get(name),
    )
    node_p, npm_p, ver = upd_mod._find_node_bin()
    assert node_p == str(node_exe)
    assert npm_p == str(path_bin / "npm")
    assert ver == "22.14.0"


def test_install_ps1_partial_install_recovery_and_git_health() -> None:
    """Verify install.ps1 handles partial-install recovery, PATH refresh, and corrupted .git repos."""
    import re

    raw = (REPO_ROOT / "install.ps1").read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), "install.ps1 must not have a UTF-8 BOM"
    assert all(b < 128 for b in raw), "install.ps1 must remain pure ASCII"
    ps1 = raw.decode("ascii")

    # 1. Incremental component tracking (Save-PartialInstallMeta & Record-Component)
    assert '$MetaPath = Join-Path $DataRoot "install_meta.json"' in ps1
    partial_fn_match = re.search(
        r"function Save-PartialInstallMeta\s*\{(.*?)\r?\n\}",
        ps1,
        flags=re.DOTALL,
    )
    assert partial_fn_match is not None, "Save-PartialInstallMeta function missing"
    partial_fn = partial_fn_match.group(1)
    assert '"in_progress"' in partial_fn
    assert '$Partial["installed_components"] = @($InstalledComponents)' in partial_fn
    assert "WriteAllText($MetaPath" in partial_fn

    record_fn_match = re.search(
        r"function Record-Component\(\[string\]\$Name\)\s*\{(.*?)\r?\n\}",
        ps1,
        flags=re.DOTALL,
    )
    assert record_fn_match is not None, "Record-Component function missing"
    record_fn = record_fn_match.group(1)
    assert "$InstalledComponents.Add($Name)" in record_fn
    assert "Save-PartialInstallMeta" in record_fn

    for prereq in ("vcredist_winget", "git_winget", "uv_managed", "node_managed"):
        assert f'Record-Component "{prereq}"' in ps1

    step8_match = re.search(
        r"Show-StepBar 8 \$TotalSteps.*?\[System\.IO\.File\]::WriteAllText\(\$MetaPath",
        ps1,
        flags=re.DOTALL,
    )
    assert step8_match is not None, "Step 8 final metadata write block missing"
    step8 = step8_match.group(0)
    assert re.search(r'status\s*=\s*"installed"', step8) is not None
    assert re.search(r"installed_components\s*=\s*@\s*\(\$InstalledComponents\)", step8) is not None

    # 2. Session PATH refresh before Step 2 (uv)
    refresh_fn_match = re.search(
        r"function Refresh-SessionPath\s*\{(.*?)\r?\n\}",
        ps1,
        flags=re.DOTALL,
    )
    assert refresh_fn_match is not None, "Refresh-SessionPath function missing"
    assert "$BinDir" in refresh_fn_match.group(1)

    step2_match = re.search(r"# Step 2:.*?# Step 3:", ps1, flags=re.DOTALL)
    assert step2_match is not None, "Step 2 block missing"
    step2 = step2_match.group(0)
    assert "Refresh-SessionPath" in step2, "Step 2 must call Refresh-SessionPath"
    assert "Get-Command uv" in step2
    assert step2.index("Refresh-SessionPath") < step2.index("Get-Command uv")

    # 3. Corrupted .git health check & auto-reclone (Test-GitRepoHealthy)
    git_health_match = re.search(
        r"function Test-GitRepoHealthy\(\[string\]\$RepoPath\)\s*\{(.*?)\r?\n\}",
        ps1,
        flags=re.DOTALL,
    )
    assert git_health_match is not None, "Test-GitRepoHealthy function missing"
    git_health_fn = git_health_match.group(1)
    for token in (
        '".git"',
        '"pyproject.toml"',
        "rev-parse --is-inside-work-tree",
        "rev-parse --verify HEAD",
        "$LASTEXITCODE -ne 0",
    ):
        assert token in git_health_fn, f"Test-GitRepoHealthy missing check: {token}"

    step3_match = re.search(r"# Step 3:.*?# Step 4:", ps1, flags=re.DOTALL)
    assert step3_match is not None, "Step 3 block missing"
    step3 = step3_match.group(0)
    assert "$RepoHealthy = Test-GitRepoHealthy $AppDir" in step3
    assert re.search(
        r'if\s*\(\(Test-Path \(Join-Path \$AppDir "\.git"\)\)\s*-and\s*\(-not \$RepoHealthy\)\).*?Write-Warn.*?Remove-Item -Recurse -Force \$AppDir',
        step3,
        flags=re.DOTALL,
    ) is not None, "Step 3 must warn and remove $AppDir when .git exists but repo is unhealthy"
    assert "if ($RepoHealthy)" in step3

    fetch_pos = step3.index("& git -C $AppDir fetch")
    pull_pos = step3.index("& git -C $AppDir pull --ff-only")
    clone_pos = step3.index("& git clone")
    assert step3.index("if ($LASTEXITCODE -ne 0) { throw", fetch_pos) < pull_pos
    assert step3.index("if ($LASTEXITCODE -ne 0) { throw", pull_pos) < clone_pos
    assert "if ($LASTEXITCODE -ne 0) { throw" in step3[clone_pos:]





