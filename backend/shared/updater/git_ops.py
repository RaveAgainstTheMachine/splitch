"""Git-backed update checks, fast-forward upgrades, benign drift handling, and rollbacks."""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from backend.shared.engines import (
    EngineBackend,
    EngineTarget,
    get_engine_status,
    install_or_update_engine,
    read_engine_meta,
    read_mlx_engine_meta,
    read_sd_engine_meta,
)
from backend.shared.progress import TerminalProgress, null_step
from backend.shared.runtime_manifest import (
    EngineChannel,
    detect_managed_runtimes,
    resolve_engine_channel,
    update_managed_runtimes,
)
from backend.shared.subproc import popen_hidden, run_hidden
from backend.shared.updater.bundle import (
    _has_other_venv_python_procs,
    _is_benign_uv_lock_error,
    _perform_bundle_update,
    write_windows_update_helper,
)
from backend.shared.updater.env import (
    _find_git_bin,
    _rebuild_dashboard_bundle,
    _run,
    _uv_sync_cmd,
    read_install_meta,
    resolve_app_dir,
    write_install_meta,
)
from backend.shared.updater.models import (
    DEFAULT_REPO_URL,
    LEGACY_PLACEHOLDER_REPO_URLS,
    UpdateResult,
    UpdateStatus,
)
from backend.shared.updater.rollback import _rollback_git
from backend.shared.updater.services import _restart_active_services, reconcile_os_services
from backend.version import __version__ as VERSION


def _resolve_update_remote(resolved: Path, git_bin: str, meta: dict) -> tuple[str | None, str | None]:
    """Return (remote_name, error) wired to the GitHub repository (or configured upstream)."""
    override = os.getenv("SPLITCH_UPDATE_REMOTE", "").strip()
    if override:
        rc, _, _ = _run([git_bin, "remote", "get-url", override], cwd=resolved)
        if rc == 0:
            return override, None
        return None, f"Configured SPLITCH_UPDATE_REMOTE='{override}' does not exist"

    # If a dedicated 'github' remote exists (e.g., dual-remote dev workspace), prefer it
    rc_gh, gh_url, _ = _run([git_bin, "remote", "get-url", "github"], cwd=resolved)
    if rc_gh == 0 and gh_url:
        return "github", None

    rc_rem, origin_url, _ = _run([git_bin, "remote", "get-url", "origin"], cwd=resolved)
    if rc_rem != 0:
        target_url = str(meta.get("repo_url") or "").strip()
        if not target_url or target_url in LEGACY_PLACEHOLDER_REPO_URLS:
            target_url = DEFAULT_REPO_URL
        if not target_url.startswith("https://") or any(c.isspace() for c in target_url):
            return None, f"Refusing unsafe update repo_url '{target_url}' (must be https://)"
        rc_add, _, err_add = _run(
            [git_bin, "remote", "add", "--", "origin", target_url], cwd=resolved
        )
        if rc_add != 0:
            return None, f"No 'origin' git remote configured ({err_add})"
        return "origin", None

    if origin_url in LEGACY_PLACEHOLDER_REPO_URLS:
        _run([git_bin, "remote", "set-url", "origin", DEFAULT_REPO_URL], cwd=resolved)
        if meta and meta.get("repo_url") in LEGACY_PLACEHOLDER_REPO_URLS:
            meta["repo_url"] = DEFAULT_REPO_URL
            write_install_meta(meta)

    return "origin", None


def _dirty_entries(resolved: Path, git_bin: str) -> list[str]:
    """Return `git status --porcelain` lines without stripping leading status-column spaces.

    Fails closed by returning a sentinel entry when `git status` fails or times out.
    """
    try:
        proc = run_hidden(
            [git_bin, "status", "--porcelain"],
            cwd=str(resolved),
            capture_output=True,
            text=True,
            timeout=20.0,
            check=False,
        )
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired) as exc:
        return [f"?? <git-status-failed: {exc}>"]
    if proc.returncode != 0:
        err_msg = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()[:120]
        return [f"?? <git-status-failed: {err_msg}>"]
    return [line for line in proc.stdout.splitlines() if line.strip()]


def _only_benign_drift(resolved: Path, git_bin: str, entries: list[str]) -> bool:
    """Return True if all dirty files are uv.lock or pure filemode (chmod) diffs."""
    if not entries:
        return False
    for line in entries:
        path = line[3:].strip().strip('"')
        if path == "uv.lock":
            continue
        if line[:2].strip() != "M":
            return False
        rc, diff_out, _ = _run([git_bin, "diff", "--summary", "--", path], cwd=resolved)
        if rc != 0 or not diff_out:
            return False
        rc_num, num_out, _ = _run([git_bin, "diff", "--numstat", "--", path], cwd=resolved)
        if rc_num != 0 or any(not part.startswith("0\t0\t") for part in num_out.splitlines() if part.strip()):
            return False
    return True


def _restore_benign_drift(resolved: Path, git_bin: str, entries: list[str]) -> list[str]:
    """Restore uv.lock / filemode-only drift inside managed checkouts."""
    restored: list[str] = []
    for line in entries:
        path = line[3:].strip().strip('"')
        rc, _, _ = _run([git_bin, "checkout", "--", path], cwd=resolved, timeout=10.0)
        if rc == 0:
            restored.append(path)
    return restored


def check_update(
    app_dir: Path | None = None,
    branch: str | None = None,
    fetch_remote: bool = True,
) -> UpdateStatus:
    resolved = resolve_app_dir(app_dir)
    meta = read_install_meta()
    git_bin = _find_git_bin()
    is_git = bool(git_bin and (resolved / ".git").exists())

    is_bundle = bool(getattr(sys, "frozen", False)) or str(meta.get("mode") or "") == "bundle"
    status = UpdateStatus(
        version=VERSION,
        app_dir=str(resolved),
        install_mode="bundle" if is_bundle else str(meta.get("mode") or "source"),
        is_git_repo=is_git,
    )
    if not is_git or not git_bin:
        if is_bundle:
            if fetch_remote:
                import httpx

                with contextlib.suppress(httpx.HTTPError, ValueError, OSError):
                    r = httpx.get(
                        "https://api.github.com/repos/RaveAgainstTheMachine/splitch/releases/latest",
                        headers={"Accept": "application/vnd.github+json", "User-Agent": "splitch-updater"},
                        timeout=6.0,
                    )
                    if r.status_code == 200:
                        tag = str(r.json().get("tag_name") or "").strip().lstrip("v")
                        if tag:
                            status.remote_version = tag
                            cur_t = tuple(int(p) for p in VERSION.split("-", 1)[0].split(".") if p.isdigit())
                            rem_t = tuple(int(p) for p in tag.split("-", 1)[0].split(".") if p.isdigit())
                            if rem_t > cur_t:
                                status.update_available = True
                                status.behind_count = 1
            return status
        status.error = "Not a git checkout; update by re-running install.sh or install.ps1"
        return status

    _, cur_branch, _ = _run([git_bin, "rev-parse", "--abbrev-ref", "HEAD"], cwd=resolved)
    cur_branch = (cur_branch or "").strip()
    target_branch = (branch or str(meta.get("branch") or "") or cur_branch or "main").strip()
    if target_branch == "HEAD":
        target_branch = "main"
    switching_branch = bool(cur_branch and cur_branch != "HEAD" and target_branch != cur_branch)
    _, local_sha, _ = _run([git_bin, "rev-parse", "--short", "HEAD"], cwd=resolved)
    dirty_lines = _dirty_entries(resolved, git_bin)
    is_managed = str(meta.get("mode") or "") == "managed"
    if is_managed and dirty_lines and _only_benign_drift(resolved, git_bin, dirty_lines):
        # Ignore benign uv.lock / filemode-only drift when checking managed installs
        dirty_lines = []

    status.branch = target_branch
    status.local_sha = local_sha
    status.dirty = bool(dirty_lines)

    if (
        not target_branch
        or target_branch.startswith("-")
        or ".." in target_branch
        or any(c.isspace() for c in target_branch)
    ):
        status.error = f"Invalid git branch name: {target_branch!r}"
        return status

    remote_name, rem_err = _resolve_update_remote(resolved, git_bin, meta)
    if not remote_name:
        status.error = rem_err or "No 'origin' git remote configured"
        return status

    if fetch_remote:
        refspec = f"+refs/heads/{target_branch}:refs/remotes/{remote_name}/{target_branch}"
        rc_fetch, _, err_fetch = _run(
            [git_bin, "fetch", "--quiet", "--", remote_name, refspec],
            cwd=resolved,
            timeout=15.0,
        )
        if rc_fetch != 0:
            status.error = f"git fetch failed: {err_fetch}"
            return status

    ref = f"{remote_name}/{target_branch}"
    rc_rev, remote_sha, _ = _run([git_bin, "rev-parse", "--short", ref], cwd=resolved)
    if rc_rev != 0:
        status.error = f"Remote ref '{ref}' not found (run with fetch enabled)"
        return status

    status.remote_sha = remote_sha
    rc_cnt, cnt_out, _ = _run(
        [git_bin, "rev-list", "--left-right", "--count", f"HEAD...{ref}"],
        cwd=resolved,
    )
    if rc_cnt == 0 and cnt_out:
        parts = cnt_out.split()
        if len(parts) == 2:
            status.ahead_count = int(parts[0])
            status.behind_count = int(parts[1])
            status.update_available = status.behind_count > 0 or (
                switching_branch and status.ahead_count > 0
            )

    if status.update_available:
        rc_rv, rv_out, _ = _run([git_bin, "show", f"{ref}:backend/version.py"], cwd=resolved)
        if rc_rv == 0 and rv_out:
            m_rv = re.search(r'__version__\s*=\s*"([^"]+)"', rv_out)
            if m_rv:
                status.remote_version = m_rv.group(1).strip()
        if status.behind_count > 0:
            _, log_out, _ = _run(
                [git_bin, "log", "--oneline", "-n", "10", f"HEAD..{ref}"],
                cwd=resolved,
            )
            if log_out:
                status.recent_remote_commits = log_out.splitlines()

    return status


def perform_update(
    *,
    app_dir: Path | None = None,
    branch: str | None = None,
    agent_only: bool = False,
    rebuild_ui: bool = False,
    restart_services: bool = True,
    force: bool = False,
    check_only: bool = False,
    sync_deps: bool = True,
    with_engine: bool = False,
    engine_backend: EngineBackend = "auto",
    engine_channel: EngineChannel | None = None,
    progress: TerminalProgress | None = None,
) -> UpdateResult:
    step_ctx = progress.step if progress is not None else null_step
    resolved = resolve_app_dir(app_dir)
    meta = read_install_meta()
    effective_agent_only = agent_only or bool(meta.get("agent_only", False))

    with step_ctx("Checking upstream git status"):
        status = check_update(app_dir=resolved, branch=branch, fetch_remote=True)
    result = UpdateResult(
        ok=True,
        previous_sha=status.local_sha,
        current_sha=status.local_sha,
    )
    if status.error:
        result.ok = False
        result.error = status.error
        return result

    if check_only:
        result.commits_pulled = status.behind_count
        result.steps.append(
            f"Up to date at {status.branch}@{status.local_sha}"
            if not status.update_available
            else f"{status.behind_count} update commit(s) available: {status.local_sha} -> {status.remote_sha}"
        )
        if with_engine or read_engine_meta():
            eff_ch = resolve_engine_channel(engine_channel)
            with step_ctx(f"Checking upstream engine releases ({eff_ch} channel)"):
                eng = get_engine_status(
                    check_remote=True, backend_override=engine_backend, channel=eff_ch
                )
            if eng.latest_llama_tag:
                if eng.update_available:
                    result.steps.append(
                        f"Engine update available: llama.cpp -> {eng.latest_llama_tag} "
                        f"({eng.matched_asset or eng.recommended_backend})"
                    )
                else:
                    result.steps.append(f"Engine up to date (llama.cpp {eng.latest_llama_tag})")
            for rt in detect_managed_runtimes():
                if rt.update_available:
                    result.steps.append(
                        f"Managed runtime update available: {rt.name} "
                        f"{rt.current_version or 'unknown'} -> {rt.latest_version}"
                    )
        return result

    if status.dirty and not force:
        result.ok = False
        result.error = (
            "Working tree has uncommitted changes. Commit/stash them first or re-run with --force."
        )
        return result

    if str(meta.get("mode") or "") == "bundle" and status.update_available:
        return _perform_bundle_update(resolved, status, result)

    git_bin = _find_git_bin() or "git"
    remote_name, _ = _resolve_update_remote(resolved, git_bin, meta)
    remote_name = remote_name or "origin"
    old_sha = status.local_sha
    _, cur_branch_now, _ = _run([git_bin, "rev-parse", "--abbrev-ref", "HEAD"], cwd=resolved)
    cur_branch_now = (cur_branch_now or "").strip()
    branch_switched = bool(
        cur_branch_now and cur_branch_now != "HEAD" and status.branch != cur_branch_now
    )
    _, prev_full_sha, _ = _run([git_bin, "rev-parse", "HEAD"], cwd=resolved)
    new_full_sha = prev_full_sha
    dashboard_changed = False
    pulled_new_commit = False

    def _fail_with_rollback(err_msg: str) -> UpdateResult:
        result.ok = False
        result.error = err_msg
        if (pulled_new_commit or branch_switched) and prev_full_sha:
            with step_ctx(f"Rolling back failed update to {old_sha}"):
                if branch_switched and cur_branch_now and cur_branch_now != "HEAD":
                    _run([git_bin, "checkout", "-B", cur_branch_now, prev_full_sha], cwd=resolved)
                rb_ok, rb_steps, rb_err = _rollback_git(
                    resolved, git_bin, prev_full_sha, sync_deps=sync_deps
                )
            result.steps.extend(rb_steps)
            if rb_ok:
                result.rolled_back = True
                result.updated = False
                result.current_sha = old_sha
            elif rb_err:
                result.error = f"{err_msg} (rollback failed: {rb_err})"
        return result

    if status.update_available or branch_switched:
        if str(meta.get("mode") or "") == "managed":
            dirty_now = _dirty_entries(resolved, git_bin)
            if dirty_now and _only_benign_drift(resolved, git_bin, dirty_now):
                restored = _restore_benign_drift(resolved, git_bin, dirty_now)
                if restored:
                    result.steps.append(f"Restored benign managed drift: {', '.join(restored)}")
        target_ref = f"{remote_name}/{status.branch}"
        rc_rev, target_sha, err_rev = _run(
            [git_bin, "rev-parse", "--verify", f"{target_ref}^{{commit}}"],
            cwd=resolved,
        )
        if rc_rev != 0 or not target_sha:
            result.ok = False
            result.error = f"Could not resolve {target_ref}: {err_rev or 'commit not found'}"
            return result

        if os.getenv("SPLITCH_REQUIRE_SIGNED_UPDATES", "").strip().lower() in ("1", "true", "yes"):
            with step_ctx(f"Verifying commit signature on {target_sha[:12]}"):
                rc_sig, _, err_sig = _run(
                    [git_bin, "verify-commit", target_sha],
                    cwd=resolved,
                    timeout=10.0,
                )
            if rc_sig != 0:
                result.ok = False
                result.error = (
                    f"Signed update verification failed (SPLITCH_REQUIRE_SIGNED_UPDATES=1) "
                    f"for {target_ref} ({target_sha[:12]}): {err_sig or 'missing or untrusted signature'}"
                )
                return result

        rc_diff, diff_out, _ = _run(
            [git_bin, "diff", "--name-only", f"HEAD..{target_sha}"],
            cwd=resolved,
        )
        if rc_diff == 0 and any(line.startswith("dashboard/") for line in diff_out.splitlines()):
            dashboard_changed = True

        if branch_switched:
            with step_ctx(f"Switching branch {cur_branch_now} -> {status.branch} ({target_sha[:12]})"):
                rc_pull, _, err_pull = _run(
                    [git_bin, "checkout", "-B", status.branch, target_sha],
                    cwd=resolved,
                    timeout=30.0,
                )
            if rc_pull != 0:
                result.ok = False
                result.error = f"Branch switch failed: {err_pull}"
                return result
        else:
            with step_ctx(f"Fast-forwarding {status.behind_count} commit(s) to {target_sha[:12]}"):
                rc_pull, _, err_pull = _run(
                    [git_bin, "merge", "--ff-only", target_sha],
                    cwd=resolved,
                    timeout=30.0,
                )
            if rc_pull != 0:
                result.ok = False
                result.error = f"Fast-forward merge failed: {err_pull}"
                return result

        _, new_sha, _ = _run([git_bin, "rev-parse", "--short", "HEAD"], cwd=resolved)
        _, new_full_sha, _ = _run([git_bin, "rev-parse", "HEAD"], cwd=resolved)
        pulled_new_commit = bool(new_full_sha and new_full_sha != prev_full_sha)
        result.updated = pulled_new_commit or branch_switched
        result.current_sha = new_sha
        result.commits_pulled = status.behind_count
        if branch_switched:
            result.steps.append(
                f"Switched branch {cur_branch_now} -> {status.branch}: {old_sha} -> {new_sha}"
            )
        else:
            result.steps.append(
                f"Pulled {status.behind_count} commit(s) on {status.branch}: {old_sha} -> {new_sha}"
            )
    else:
        result.steps.append(f"Git already up to date at {status.branch}@{old_sha}")

    if with_engine:
        with step_ctx("Checking managed runtimes (uv, Node.js)"):
            rt_results = update_managed_runtimes(force=force)
        for rt_res in rt_results:
            if rt_res.install_path or not rt_res.ok:
                result.steps.extend(rt_res.steps)
            if not rt_res.ok:
                result.ok = False
                result.error = f"Managed runtime update failed ({rt_res.name}): {rt_res.error}"
                return result
            if rt_res.updated:
                result.updated = True

    if sync_deps and (result.updated or force):
        uv_bin = shutil.which("uv")
        if uv_bin:
            is_managed = str(meta.get("mode") or "") == "managed"
            uv_cmd = _uv_sync_cmd(uv_bin, resolved, meta, frozen=True)
            if "--extra" in uv_cmd:
                meta["desktop_extra"] = True
            with step_ctx(f"Syncing Python environment ({' '.join(uv_cmd[1:])})"):
                rc_uv, _, err_uv = _run(uv_cmd, cwd=resolved, timeout=180.0)
            if rc_uv != 0 and "--frozen" in uv_cmd:
                fb_cmd = _uv_sync_cmd(uv_bin, resolved, meta, frozen=False)
                with step_ctx(f"Retrying Python sync ({' '.join(fb_cmd[1:])})"):
                    rc_uv, _, err_uv = _run(fb_cmd, cwd=resolved, timeout=180.0)
                if rc_uv == 0 and is_managed:
                    _run([git_bin, "checkout", "--", "uv.lock"], cwd=resolved, timeout=10.0)
                uv_cmd = fb_cmd
            if rc_uv != 0:
                if (
                    sys.platform == "win32"
                    and _is_benign_uv_lock_error(err_uv)
                    and _has_other_venv_python_procs(resolved)
                ):
                    helper = write_windows_update_helper(resolved, os.getpid(), uv_cmd)
                    result.steps.append(
                        f"Staged detached Windows uv sync helper (files locked by live process): {helper}"
                    )
                    ps_bin = shutil.which("powershell") or shutil.which("pwsh")
                    if ps_bin:
                        with contextlib.suppress(OSError):
                            popen_hidden(
                                [ps_bin, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(helper)],
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                stdin=subprocess.DEVNULL,
                            )
                else:
                    return _fail_with_rollback(f"uv sync failed: {err_uv}")
            else:
                result.steps.append(f"Synchronized Python environment via uv {' '.join(uv_cmd[1:])}")
        else:
            result.steps.append("Skipped uv sync (uv not found on PATH)")

    dist_missing = not (resolved / "dashboard" / "dist" / "index.html").exists()
    should_build_ui = (
        not effective_agent_only
        and (resolved / "dashboard" / "package.json").exists()
        and (rebuild_ui or dashboard_changed or dist_missing)
    )
    if should_build_ui:
        ok_ui, err_ui = _rebuild_dashboard_bundle(
            resolved,
            step_ctx=step_ctx,
            require_node_error="Node.js 20+ required to rebuild dashboard (or pass --agent-only)",
        )
        if not ok_ui:
            return _fail_with_rollback(err_ui or "Dashboard build failed")
        result.ui_rebuilt = True
        result.steps.append("Rebuilt dashboard bundle (tsc -b && vite build)")

    if with_engine:
        eff_ch = resolve_engine_channel(engine_channel)
        eng_meta = read_engine_meta()
        prev_eng_backend = str(eng_meta.get("backend") or "").strip().lower()
        eng_target: EngineTarget = (
            "ollama" if str(eng_meta.get("engine") or "") == "ollama" else "llama.cpp"
        )
        eng_res = install_or_update_engine(
            eng_target,
            backend=engine_backend,
            channel=eff_ch,
            force=force,
            progress=progress,
        )
        result.steps.extend(eng_res.steps)
        if not eng_res.ok:
            result.ok = False
            result.error = f"Engine update failed: {eng_res.error}"
            return result
        if eng_res.action in ("install", "update"):
            result.updated = True
            if (
                prev_eng_backend
                and eng_res.backend
                and prev_eng_backend != eng_res.backend.lower()
            ):
                result.steps.append(
                    f"Upgraded {eng_target} backend: {prev_eng_backend} -> {eng_res.backend} ({eng_res.current_tag})"
                )
        if read_sd_engine_meta():
            sd_res = install_or_update_engine(
                "sd.cpp", backend=engine_backend, channel=eff_ch, force=force, progress=progress
            )
            result.steps.extend(sd_res.steps)
            if not sd_res.ok and sd_res.error:
                result.steps.append(f"sd.cpp update warning: {sd_res.error}")
            elif sd_res.ok and sd_res.action in ("install", "update"):
                result.updated = True
        if read_mlx_engine_meta():
            mlx_res = install_or_update_engine(
                "mlx-lm", backend=engine_backend, channel=eff_ch, force=force, progress=progress
            )
            result.steps.extend(mlx_res.steps)
            if not mlx_res.ok and mlx_res.error:
                result.steps.append(f"mlx-lm update warning: {mlx_res.error}")
            elif mlx_res.ok and mlx_res.action in ("install", "update"):
                result.updated = True
        from backend.shared.strata_manager import read_strata_engine_meta

        if read_strata_engine_meta():
            st_res = install_or_update_engine(
                "strata", backend=engine_backend, channel=eff_ch, force=force, progress=progress
            )
            result.steps.extend(st_res.steps)
            if not st_res.ok and st_res.error:
                result.steps.append(f"strata update warning: {st_res.error}")
            elif st_res.ok and st_res.action in ("install", "update"):
                result.updated = True

    if restart_services and (result.updated or result.ui_rebuilt):
        with step_ctx("Reconciling & restarting active services"):
            reconciled = reconcile_os_services()
            if reconciled:
                result.steps.extend(reconciled)
            restarted = _restart_active_services()
        result.restarted_services = restarted
        if restarted:
            result.steps.append(f"Restarted active services: {', '.join(restarted)}")

    if meta or pulled_new_commit or branch_switched:
        if pulled_new_commit and prev_full_sha:
            meta["previous_sha"] = old_sha
            meta["previous_full_sha"] = prev_full_sha
            meta["current_full_sha"] = new_full_sha
        if status.branch:
            meta["branch"] = status.branch
        meta["updated_at"] = time.time()
        write_install_meta(meta)

    return result
