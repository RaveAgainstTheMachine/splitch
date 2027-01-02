"""Spec-first independent acceptance tests for UI Update Branch Switcher (`main` vs `dev`).

Covers:
1. Shared Pydantic schemas in `backend/shared/models/platform.py`
   (`UpdateBranch`, `RuntimeSettings`, `RuntimeSettingsPatch`,
   `AgentUpdateRequest`, `ClusterUpdateRequest`).
2. Git updater (`backend/shared/updater/git_ops.py`):
   - `check_update(app_dir=..., branch=..., fetch_remote=...)` across `main` and `dev`,
     including `dev` ahead of `main` checking `branch="main"` (`update_available=True`
     when `HEAD != remote_sha` even if `behind_count == 0` and `ahead_count > 0`).
   - `perform_update(app_dir=..., branch=..., restart_services=False, sync_deps=False)`
     switching `main` -> `dev`, `dev` -> `main` (ahead and diverged), dirty-tree guard,
     `install_meta.json["branch"]` update, and rollback SHA tracking.
3. Router Settings & Update API (`backend/router/settings_api.py`, `backend/router/app.py`):
   - `GET/PATCH /api/settings` with `update_branch`, persistence across reload,
     `install_meta.json["branch"]` sync, and HTTP 422 rejection of unsafe branch names.
   - `GET /api/system/update-status` with `branch` query param and HTTP 422 validation.
   - `POST /api/system/update-cluster` with `branch` body param, background task completion,
     and HTTP 422 validation.
4. Agent Update API (`backend/agent/main.py`):
   - `POST /system/update` with `AgentUpdateRequest(branch=...)` and HTTP 422 validation.

Zero internal mocks: uses real temporary bare git remotes, real working clones,
and real `TestClient` instances against `backend.router.app:app` and `backend.agent.main:app`.
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import get_args

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from backend.agent import main as agent_mod
from backend.router import app as router_app_mod
from backend.router.config import SplitchConfig
from backend.router.settings_api import apply_persisted_settings, build_settings_router
from backend.router.telemetry import ClusterState
from backend.shared.models import platform as platform_models
from backend.shared.models.platform import (
    AgentUpdateRequest,
    ClusterUpdateRequest,
    RuntimeSettings,
    RuntimeSettingsPatch,
)
from backend.shared.updater.env import read_install_meta, write_install_meta
from backend.shared.updater.git_ops import check_update, perform_update

INVALID_BRANCH_NAMES = [
    "evil;rm -rf",
    "--option",
    "-v",
    "../main",
    "origin/dev",
    "staging",
    "feature/branch",
    "main dev",
    "",
]


def _run_git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _isolate_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolate Splitch data root, data dir, and home/config dirs inside tmp_path."""
    data_root = tmp_path / "data"
    home_dir = tmp_path / "home"
    xdg_cfg = tmp_path / "xdg_config"
    data_root.mkdir(parents=True, exist_ok=True)
    home_dir.mkdir(parents=True, exist_ok=True)
    xdg_cfg.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(data_root))
    monkeypatch.setenv("SPLITCH_DATA_DIR", str(data_root))
    monkeypatch.setenv("HOME", str(home_dir))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_cfg))
    monkeypatch.delenv("SPLITCH_UPDATE_REMOTE", raising=False)
    monkeypatch.delenv("SPLITCH_REQUIRE_SIGNED_UPDATES", raising=False)
    return data_root


def _setup_main_and_dev_repos(
    tmp_path: Path,
    *,
    diverge_main: bool = False,
) -> dict[str, Path | str]:
    """Create a real bare origin with `main` and `dev` (dev ahead of main) plus a clone on `main`."""
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    clone = tmp_path / "clone"

    origin.mkdir(parents=True, exist_ok=True)
    _run_git(origin, "init", "--bare")

    seed.mkdir(parents=True, exist_ok=True)
    _run_git(seed, "init", "-b", "main")
    _run_git(seed, "config", "user.email", "test@splitch.local")
    _run_git(seed, "config", "user.name", "Splitch Test")

    (seed / "pyproject.toml").write_text('[project]\nname = "splitch"\nversion = "0.91.0"\n', encoding="utf-8")
    (seed / "backend").mkdir(parents=True, exist_ok=True)
    (seed / "backend" / "version.py").write_text('__version__ = "0.91.0"\n', encoding="utf-8")
    (seed / "dashboard" / "dist").mkdir(parents=True, exist_ok=True)
    (seed / "dashboard" / "dist" / "index.html").write_text("<html>ok</html>\n", encoding="utf-8")
    (seed / "README.md").write_text("main commit 1\n", encoding="utf-8")

    _run_git(seed, "add", ".")
    _run_git(seed, "commit", "-m", "main: initial commit")
    _run_git(seed, "remote", "add", "origin", str(origin))
    _run_git(seed, "push", "-u", "origin", "main")
    main_full = _run_git(seed, "rev-parse", "main")
    main_short = _run_git(seed, "rev-parse", "--short", "main")

    # Branch `dev` from `main` with 2 commits ahead
    _run_git(seed, "checkout", "-b", "dev")
    (seed / "DEV_FEATURE.md").write_text("dev feature 1\n", encoding="utf-8")
    (seed / "backend" / "version.py").write_text('__version__ = "0.92.0"\n', encoding="utf-8")
    _run_git(seed, "add", ".")
    _run_git(seed, "commit", "-m", "dev: add feature 1")

    (seed / "DEV_FEATURE_2.md").write_text("dev feature 2\n", encoding="utf-8")
    _run_git(seed, "add", ".")
    _run_git(seed, "commit", "-m", "dev: add feature 2")
    _run_git(seed, "push", "-u", "origin", "dev")
    dev_full = _run_git(seed, "rev-parse", "dev")
    dev_short = _run_git(seed, "rev-parse", "--short", "dev")

    if diverge_main:
        _run_git(seed, "checkout", "main")
        (seed / "MAIN_HOTFIX.md").write_text("hotfix on main\n", encoding="utf-8")
        (seed / "backend" / "version.py").write_text('__version__ = "0.91.1"\n', encoding="utf-8")
        _run_git(seed, "add", ".")
        _run_git(seed, "commit", "-m", "main: hotfix commit")
        _run_git(seed, "push", "origin", "main")
        main_full = _run_git(seed, "rev-parse", "main")
        main_short = _run_git(seed, "rev-parse", "--short", "main")

    subprocess.run(
        ["git", "clone", "--branch", "main", str(origin), str(clone)],
        capture_output=True,
        text=True,
        check=True,
    )
    _run_git(clone, "config", "user.email", "test@splitch.local")
    _run_git(clone, "config", "user.name", "Splitch Test")

    return {
        "origin": origin,
        "seed": seed,
        "clone": clone,
        "main_full": main_full,
        "main_short": main_short,
        "dev_full": dev_full,
        "dev_short": dev_short,
    }


# ── 1. Shared Schemas (`backend/shared/models/platform.py`) ──────────────────


def test_platform_schemas_update_branch_contract() -> None:
    """UpdateBranch literal and branch fields on RuntimeSettings/Update requests satisfy spec."""
    assert hasattr(platform_models, "UpdateBranch"), "UpdateBranch type alias must be exported"
    assert get_args(platform_models.UpdateBranch) == ("main", "dev")

    # RuntimeSettings default & valid values
    rt_default = RuntimeSettings()
    assert rt_default.update_branch == "main"
    assert RuntimeSettings(update_branch="dev").update_branch == "dev"
    assert RuntimeSettings(update_branch="main").update_branch == "main"

    # RuntimeSettingsPatch default & valid values
    patch_default = RuntimeSettingsPatch()
    assert patch_default.update_branch is None
    assert RuntimeSettingsPatch(update_branch="dev").update_branch == "dev"
    assert RuntimeSettingsPatch(update_branch="main").update_branch == "main"

    # AgentUpdateRequest default & valid values
    agent_req = AgentUpdateRequest()
    assert agent_req.branch is None
    assert AgentUpdateRequest(branch="dev").branch == "dev"
    assert AgentUpdateRequest(branch="main").branch == "main"

    # ClusterUpdateRequest default & valid values
    cluster_req = ClusterUpdateRequest()
    assert cluster_req.branch is None
    assert ClusterUpdateRequest(branch="dev").branch == "dev"
    assert ClusterUpdateRequest(branch="main").branch == "main"

    # Invalid branch names rejected across all four models
    for bad in INVALID_BRANCH_NAMES:
        with pytest.raises(ValidationError):
            RuntimeSettings(update_branch=bad)  # type: ignore[arg-type]
        with pytest.raises(ValidationError):
            RuntimeSettingsPatch(update_branch=bad)  # type: ignore[arg-type]
        with pytest.raises(ValidationError):
            AgentUpdateRequest(branch=bad)  # type: ignore[arg-type]
        with pytest.raises(ValidationError):
            ClusterUpdateRequest(branch=bad)  # type: ignore[arg-type]


# ── 2. Updater (`backend/shared/updater/git_ops.py`) ─────────────────────────


def test_check_update_targets_explicit_branch_and_detects_dev_to_main_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """check_update reports update_available=True when switching dev (ahead) -> main."""
    _isolate_env(tmp_path, monkeypatch)
    repo = _setup_main_and_dev_repos(tmp_path)
    clone = Path(repo["clone"])
    main_short = str(repo["main_short"])
    dev_short = str(repo["dev_short"])

    # Starting on `main`: checking `branch="main"` is up to date
    st_main = check_update(app_dir=clone, branch="main", fetch_remote=True)
    assert st_main.error is None
    assert st_main.branch == "main"
    assert st_main.local_sha == main_short
    assert st_main.remote_sha == main_short
    assert st_main.update_available is False

    # Starting on `main`: checking `branch="dev"` sees 2 commits available
    st_to_dev = check_update(app_dir=clone, branch="dev", fetch_remote=True)
    assert st_to_dev.error is None
    assert st_to_dev.branch == "dev"
    assert st_to_dev.local_sha == main_short
    assert st_to_dev.remote_sha == dev_short
    assert st_to_dev.behind_count == 2
    assert st_to_dev.update_available is True

    # Move clone onto `dev` (ahead of `main` by 2 commits, behind by 0)
    _run_git(clone, "checkout", "-B", "dev", "origin/dev")
    assert _run_git(clone, "rev-parse", "--abbrev-ref", "HEAD") == "dev"

    # Checking `branch="dev"` while at `origin/dev`: up to date
    st_on_dev = check_update(app_dir=clone, branch="dev", fetch_remote=True)
    assert st_on_dev.error is None
    assert st_on_dev.branch == "dev"
    assert st_on_dev.local_sha == dev_short
    assert st_on_dev.remote_sha == dev_short
    assert st_on_dev.update_available is False

    # Checking `branch="main"` while on `dev` ahead of `main`:
    # behind_count == 0 and ahead_count == 2, yet HEAD != remote_sha -> update_available MUST be True
    st_back_to_main = check_update(app_dir=clone, branch="main", fetch_remote=True)
    assert st_back_to_main.error is None
    assert st_back_to_main.branch == "main"
    assert st_back_to_main.local_sha == dev_short
    assert st_back_to_main.remote_sha == main_short
    assert st_back_to_main.behind_count == 0
    assert st_back_to_main.ahead_count == 2
    assert st_back_to_main.update_available is True


def test_perform_update_switches_main_to_dev_and_dev_back_to_main(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """perform_update switches main->dev and dev->main cleanly, updating install_meta & SHAs."""
    _isolate_env(tmp_path, monkeypatch)
    repo = _setup_main_and_dev_repos(tmp_path)
    clone = Path(repo["clone"])
    main_full = str(repo["main_full"])
    main_short = str(repo["main_short"])
    dev_full = str(repo["dev_full"])
    dev_short = str(repo["dev_short"])

    write_install_meta(
        {
            "install_dir": str(clone),
            "mode": "source",
            "branch": "main",
        }
    )

    # 1) Switch main -> dev
    res_to_dev = perform_update(
        app_dir=clone,
        branch="dev",
        restart_services=False,
        sync_deps=False,
    )
    assert res_to_dev.ok is True, f"main->dev failed: {res_to_dev.error}"
    assert res_to_dev.updated is True
    assert res_to_dev.previous_sha == main_short
    assert res_to_dev.current_sha == dev_short
    assert _run_git(clone, "rev-parse", "--abbrev-ref", "HEAD") == "dev"
    assert _run_git(clone, "rev-parse", "HEAD") == dev_full
    assert (clone / "DEV_FEATURE.md").exists()
    assert (clone / "DEV_FEATURE_2.md").exists()

    meta_after_dev = read_install_meta()
    assert meta_after_dev.get("branch") == "dev"
    assert meta_after_dev.get("previous_sha") == main_short
    assert meta_after_dev.get("previous_full_sha") == main_full
    assert meta_after_dev.get("current_full_sha") == dev_full

    # 2) Switch dev -> main (dev is 2 commits ahead of main, requires branch switch checkout -B)
    res_to_main = perform_update(
        app_dir=clone,
        branch="main",
        restart_services=False,
        sync_deps=False,
    )
    assert res_to_main.ok is True, f"dev->main failed: {res_to_main.error}"
    assert res_to_main.updated is True
    assert res_to_main.previous_sha == dev_short
    assert res_to_main.current_sha == main_short
    assert _run_git(clone, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert _run_git(clone, "rev-parse", "HEAD") == main_full
    assert not (clone / "DEV_FEATURE.md").exists()
    assert not (clone / "DEV_FEATURE_2.md").exists()
    assert _run_git(clone, "status", "--porcelain") == ""

    meta_after_main = read_install_meta()
    assert meta_after_main.get("branch") == "main"
    assert meta_after_main.get("previous_sha") == dev_short
    assert meta_after_main.get("previous_full_sha") == dev_full
    assert meta_after_main.get("current_full_sha") == main_full


def test_perform_update_switches_diverged_dev_to_main(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """perform_update handles diverged dev -> main cleanly via git checkout -B."""
    _isolate_env(tmp_path, monkeypatch)
    repo = _setup_main_and_dev_repos(tmp_path, diverge_main=True)
    clone = Path(repo["clone"])
    main_full = str(repo["main_full"])
    main_short = str(repo["main_short"])
    dev_full = str(repo["dev_full"])
    dev_short = str(repo["dev_short"])

    # Put clone on `dev`
    _run_git(clone, "fetch", "origin", "dev")
    _run_git(clone, "checkout", "-B", "dev", "origin/dev")
    write_install_meta({"install_dir": str(clone), "mode": "source", "branch": "dev"})

    res = perform_update(
        app_dir=clone,
        branch="main",
        restart_services=False,
        sync_deps=False,
    )
    assert res.ok is True, f"diverged dev->main failed: {res.error}"
    assert res.updated is True
    assert res.previous_sha == dev_short
    assert res.current_sha == main_short
    assert _run_git(clone, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert _run_git(clone, "rev-parse", "HEAD") == main_full
    assert (clone / "MAIN_HOTFIX.md").exists()
    assert not (clone / "DEV_FEATURE.md").exists()
    assert read_install_meta().get("branch") == "main"
    assert read_install_meta().get("previous_full_sha") == dev_full


def test_perform_update_dirty_tree_guard_blocks_branch_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dirty working tree without force=True refuses switching branches."""
    _isolate_env(tmp_path, monkeypatch)
    repo = _setup_main_and_dev_repos(tmp_path)
    clone = Path(repo["clone"])
    main_full = str(repo["main_full"])

    write_install_meta({"install_dir": str(clone), "mode": "source", "branch": "main"})
    (clone / "README.md").write_text("uncommitted local edit\n", encoding="utf-8")

    res = perform_update(
        app_dir=clone,
        branch="dev",
        restart_services=False,
        sync_deps=False,
        force=False,
    )
    assert res.ok is False
    assert res.updated is False
    assert res.error and "uncommitted" in res.error.lower()
    assert _run_git(clone, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert _run_git(clone, "rev-parse", "HEAD") == main_full
    assert read_install_meta().get("branch") == "main"


def test_perform_update_signed_updates_guard_enforced_on_branch_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SPLITCH_REQUIRE_SIGNED_UPDATES=1 blocks unsigned commits during main->dev branch switch."""
    _isolate_env(tmp_path, monkeypatch)
    repo = _setup_main_and_dev_repos(tmp_path)
    clone = Path(repo["clone"])
    main_full = str(repo["main_full"])

    write_install_meta({"install_dir": str(clone), "mode": "source", "branch": "main"})
    monkeypatch.setenv("SPLITCH_REQUIRE_SIGNED_UPDATES", "1")

    res = perform_update(
        app_dir=clone,
        branch="dev",
        restart_services=False,
        sync_deps=False,
    )
    assert res.ok is False
    assert res.updated is False
    assert res.error and "signed update verification failed" in res.error.lower()
    assert _run_git(clone, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert _run_git(clone, "rev-parse", "HEAD") == main_full
    assert read_install_meta().get("branch") == "main"


# ── 3. Router Settings & Update API ──────────────────────────────────────────


def test_settings_api_update_branch_persistence_and_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PATCH /api/settings persists update_branch, updates install_meta.json, rejects unsafe names."""
    data_root = _isolate_env(tmp_path, monkeypatch)
    write_install_meta({"mode": "source", "branch": "main"})

    cfg = SplitchConfig()
    cluster = ClusterState(cfg, data_dir=data_root)
    app = FastAPI()
    app.include_router(build_settings_router(cluster, data_root, api_key_getter=lambda: ""))
    client = TestClient(app)

    # Initial GET returns default "main"
    r_init = client.get("/api/settings")
    assert r_init.status_code == 200
    assert RuntimeSettings.model_validate(r_init.json()).update_branch == "main"

    # Reject unsafe/invalid branch names with HTTP 422
    for bad in INVALID_BRANCH_NAMES:
        r_bad = client.patch("/api/settings", json={"update_branch": bad})
        assert r_bad.status_code == 422, f"Expected 422 for update_branch={bad!r}, got {r_bad.status_code}"

    # Switch to "dev"
    r_dev = client.patch("/api/settings", json={"update_branch": "dev"})
    assert r_dev.status_code == 200
    assert RuntimeSettings.model_validate(r_dev.json()).update_branch == "dev"

    persisted = json.loads((data_root / "settings.json").read_text(encoding="utf-8"))
    assert persisted.get("update_branch") == "dev"
    assert read_install_meta().get("branch") == "dev"

    # Survives router reload (new ClusterState + build_settings_router)
    fresh_cluster = ClusterState(SplitchConfig(), data_dir=data_root)
    apply_persisted_settings(fresh_cluster, data_root)
    reloaded_app = FastAPI()
    reloaded_app.include_router(
        build_settings_router(fresh_cluster, data_root, api_key_getter=lambda: "")
    )
    reloaded_client = TestClient(reloaded_app)
    r_reloaded = reloaded_client.get("/api/settings")
    assert r_reloaded.status_code == 200
    assert RuntimeSettings.model_validate(r_reloaded.json()).update_branch == "dev"

    # Switch back to "main"
    r_main = reloaded_client.patch("/api/settings", json={"update_branch": "main"})
    assert r_main.status_code == 200
    assert RuntimeSettings.model_validate(r_main.json()).update_branch == "main"
    assert json.loads((data_root / "settings.json").read_text(encoding="utf-8")).get("update_branch") == "main"
    assert read_install_meta().get("branch") == "main"


def test_router_update_status_endpoint_branch_param_and_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GET /api/system/update-status accepts branch=main|dev and rejects invalid values with 422."""
    _isolate_env(tmp_path, monkeypatch)
    repo = _setup_main_and_dev_repos(tmp_path)
    clone = Path(repo["clone"])
    dev_short = str(repo["dev_short"])
    main_short = str(repo["main_short"])

    # Pre-fetch origin/dev so fetch=false can inspect it cleanly
    _run_git(clone, "fetch", "origin", "+refs/heads/dev:refs/remotes/origin/dev")
    write_install_meta({"install_dir": str(clone), "mode": "source", "branch": "main"})

    monkeypatch.setattr(router_app_mod, "API_KEY", "")
    monkeypatch.setattr(router_app_mod, "API_KEY_HASH", "")
    client = TestClient(router_app_mod.app)

    r_dev = client.get("/api/system/update-status", params={"fetch": "false", "branch": "dev"})
    assert r_dev.status_code == 200
    body_dev = r_dev.json()
    assert body_dev["error"] is None
    assert body_dev["branch"] == "dev"
    assert body_dev["local_sha"] == main_short
    assert body_dev["remote_sha"] == dev_short
    assert body_dev["update_available"] is True

    r_main = client.get("/api/system/update-status", params={"fetch": "false", "branch": "main"})
    assert r_main.status_code == 200
    body_main = r_main.json()
    assert body_main["error"] is None
    assert body_main["branch"] == "main"
    assert body_main["update_available"] is False

    for bad in ("evil;rm -rf", "--option", "staging", "../dev"):
        r_bad = client.get("/api/system/update-status", params={"fetch": "false", "branch": bad})
        assert r_bad.status_code == 422, f"Expected 422 for branch={bad!r}, got {r_bad.status_code}"


def test_router_update_cluster_endpoint_branch_param_and_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """POST /api/system/update-cluster accepts branch=dev|main and rejects invalid names with 422."""
    _isolate_env(tmp_path, monkeypatch)
    repo = _setup_main_and_dev_repos(tmp_path)
    clone = Path(repo["clone"])

    # Put clone already at origin/dev so router update completes with updated=False (no self-restart)
    _run_git(clone, "fetch", "origin", "+refs/heads/dev:refs/remotes/origin/dev")
    _run_git(clone, "checkout", "-B", "dev", "origin/dev")
    write_install_meta({"install_dir": str(clone), "mode": "source", "branch": "dev"})

    monkeypatch.setattr(router_app_mod, "API_KEY", "")
    monkeypatch.setattr(router_app_mod, "API_KEY_HASH", "")
    monkeypatch.setenv("SPLITCH_ALLOW_UI_UPDATE", "1")

    # Save & temporarily clear remote nodes so background task only updates the local temp clone
    orig_nodes = dict(router_app_mod.cluster.nodes)
    router_app_mod.cluster.nodes.clear()
    try:
        with TestClient(router_app_mod.app) as client:
            # Invalid branches rejected with 422 before spawning any job
            for bad in ("evil;rm -rf", "--option", "staging"):
                r_bad = client.post("/api/system/update-cluster", json={"branch": bad})
                assert r_bad.status_code == 422, (
                    f"Expected 422 for branch={bad!r}, got {r_bad.status_code}"
                )

            # Valid branch="dev" accepted and background task reaches terminal state cleanly
            r_ok = client.post("/api/system/update-cluster", json={"branch": "dev"})
            assert r_ok.status_code == 200
            job_id = r_ok.json()["id"]
            assert job_id

            deadline = time.monotonic() + 10.0
            final_job: dict = {}
            while time.monotonic() < deadline:
                r_st = client.get("/api/system/update-cluster/status")
                assert r_st.status_code == 200
                final_job = r_st.json()
                if final_job.get("status") in ("done", "failed", "aborted", "restarting"):
                    break
                time.sleep(0.05)

            assert final_job.get("status") == "done", f"Unexpected cluster job state: {final_job}"
            router_nodes = [n for n in final_job.get("nodes", []) if n.get("node_id") == "router"]
            assert router_nodes and router_nodes[0]["ok"] is True
            assert any("dev@" in step for step in router_nodes[0].get("steps", []))

            # Ensure background task finished with zero unhandled exceptions
            task = router_app_mod._cluster_update_task
            if task is not None and task.done():
                assert task.exception() is None
    finally:
        router_app_mod.cluster.nodes.clear()
        router_app_mod.cluster.nodes.update(orig_nodes)


# ── 4. Agent Route (`backend/agent/main.py`) ─────────────────────────────────


def test_agent_system_update_endpoint_branch_param_and_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """POST /system/update accepts branch=main|dev and rejects invalid branch names with 422."""
    _isolate_env(tmp_path, monkeypatch)
    repo = _setup_main_and_dev_repos(tmp_path)
    clone = Path(repo["clone"])

    # Put clone already at origin/dev so perform_update completes with updated=False (no restart)
    _run_git(clone, "fetch", "origin", "+refs/heads/dev:refs/remotes/origin/dev")
    _run_git(clone, "checkout", "-B", "dev", "origin/dev")
    write_install_meta({"install_dir": str(clone), "mode": "source", "branch": "dev"})

    token = "branch-switch-agent-token-12345"
    monkeypatch.setattr(agent_mod, "AGENT_TOKEN", token)
    monkeypatch.setattr(agent_mod, "ROUTER_PUBLIC_KEY", None)
    headers = {"Authorization": f"Bearer {token}"}
    client = TestClient(agent_mod.app)

    # Invalid branch names rejected with 422
    for bad in ("evil;rm -rf", "--option", "staging", "../main"):
        r_bad = client.post("/system/update", json={"branch": bad}, headers=headers)
        assert r_bad.status_code == 422, f"Expected 422 for branch={bad!r}, got {r_bad.status_code}"

    # Valid branch="dev" succeeds and targets dev
    r_dev = client.post("/system/update", json={"branch": "dev"}, headers=headers)
    assert r_dev.status_code == 200
    body = r_dev.json()
    assert body["ok"] is True
    assert any("dev@" in step for step in body.get("steps", []))

    # Dirty tree on clone + branch="main" proves branch="main" is forwarded to perform_update
    (clone / "README.md").write_text("dirty edit blocking switch\n", encoding="utf-8")
    r_main_dirty = client.post("/system/update", json={"branch": "main"}, headers=headers)
    assert r_main_dirty.status_code == 200
    body_dirty = r_main_dirty.json()
    assert body_dirty["ok"] is False
    assert body_dirty["error"] and "uncommitted" in body_dirty["error"].lower()
