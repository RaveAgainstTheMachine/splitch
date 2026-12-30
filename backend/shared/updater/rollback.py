"""Git rollback helpers and top-level `perform_rollback()` workflow."""

from __future__ import annotations

import os
import shutil
import time
from pathlib import Path

from backend.shared.progress import TerminalProgress, null_step
from backend.shared.updater.bundle import _HEX_SHA_RE
from backend.shared.updater.env import (
    _find_git_bin,
    _rebuild_dashboard_bundle,
    _run,
    _uv_sync_cmd,
    read_install_meta,
    resolve_app_dir,
    write_install_meta,
)
from backend.shared.updater.models import UpdateResult
from backend.shared.updater.services import _restart_active_services


def _rollback_git(
    resolved: Path,
    git_bin: str,
    target_sha: str,
    *,
    sync_deps: bool = True,
    meta: dict | None = None,
) -> tuple[bool, list[str], str | None]:
    steps: list[str] = []
    rc_rst, _, err_rst = _run([git_bin, "reset", "--hard", target_sha], cwd=resolved, timeout=30.0)
    if rc_rst != 0:
        return False, steps, f"git reset --hard {target_sha} failed: {err_rst}"
    steps.append(f"Rolled back git checkout to {target_sha[:8]}")
    if sync_deps:
        uv_bin = shutil.which("uv")
        if uv_bin:
            rc_uv, _, _ = _run(
                _uv_sync_cmd(uv_bin, resolved, meta or read_install_meta()),
                cwd=resolved,
                timeout=180.0,
            )
            if rc_uv == 0:
                steps.append("Restored Python environment via uv sync")
    return True, steps, None


def perform_rollback(
    *,
    app_dir: Path | None = None,
    to_sha: str | None = None,
    agent_only: bool = False,
    rebuild_ui: bool = False,
    restart_services: bool = True,
    sync_deps: bool = True,
    force: bool = False,
    progress: TerminalProgress | None = None,
) -> UpdateResult:
    """Roll back Splitch to the previously recorded working git SHA (or an explicit `--to <sha>`)."""
    step_ctx = progress.step if progress is not None else null_step
    resolved = resolve_app_dir(app_dir)
    meta = read_install_meta()
    effective_agent_only = agent_only or bool(meta.get("agent_only", False))
    git_bin = _find_git_bin()
    if not git_bin or not (resolved / ".git").exists():
        return UpdateResult(
            ok=False,
            error="Not a git checkout; manual rollback requires a git installation.",
        )

    _, cur_short, _ = _run([git_bin, "rev-parse", "--short", "HEAD"], cwd=resolved)
    _, cur_full, _ = _run([git_bin, "rev-parse", "HEAD"], cwd=resolved)
    if not force:
        rc_st, porcelain, err_st = _run([git_bin, "status", "--porcelain"], cwd=resolved)
        if rc_st != 0 or bool(porcelain.strip()):
            return UpdateResult(
                ok=False,
                previous_sha=cur_short,
                current_sha=cur_short,
                error=(
                    f"git status check failed ({err_st}); pass --force to roll back anyway."
                    if rc_st != 0
                    else "Working tree has uncommitted changes. Commit/stash them first or re-run rollback with --force."
                ),
            )
    target = (
        (to_sha or "").strip()
        or str(meta.get("previous_full_sha") or "").strip()
        or str(meta.get("previous_sha") or "").strip()
    )
    if not target:
        return UpdateResult(
            ok=False,
            previous_sha=cur_short,
            current_sha=cur_short,
            error="No previous SHA recorded in install_meta.json; pass --to <commit-sha> explicitly.",
        )

    if not _HEX_SHA_RE.fullmatch(target):
        return UpdateResult(
            ok=False,
            previous_sha=cur_short,
            current_sha=cur_short,
            error=f"Invalid rollback SHA '{target}': expected 7-40 hex characters.",
        )

    rc_ver, target_full, err_ver = _run(
        [git_bin, "rev-parse", "--verify", "--end-of-options", f"{target}^{{commit}}"],
        cwd=resolved,
    )
    if rc_ver != 0 or not target_full:
        return UpdateResult(
            ok=False,
            previous_sha=cur_short,
            current_sha=cur_short,
            error=f"Invalid rollback target '{target}': {err_ver or 'commit not found'}",
        )

    if os.getenv("SPLITCH_REQUIRE_SIGNED_UPDATES", "").strip().lower() in ("1", "true", "yes"):
        with step_ctx(f"Verifying commit signature on {target_full[:12]}"):
            rc_sig, _, err_sig = _run(
                [git_bin, "verify-commit", target_full],
                cwd=resolved,
                timeout=10.0,
            )
        if rc_sig != 0:
            return UpdateResult(
                ok=False,
                previous_sha=cur_short,
                current_sha=cur_short,
                error=(
                    f"Signed rollback verification failed (SPLITCH_REQUIRE_SIGNED_UPDATES=1) "
                    f"for {target_full[:12]}: {err_sig or 'missing or untrusted signature'}"
                ),
            )

    dashboard_changed = False
    rc_diff, diff_out, _ = _run(
        [git_bin, "diff", "--name-only", f"HEAD..{target_full}"],
        cwd=resolved,
    )
    if rc_diff == 0 and any(line.startswith("dashboard/") for line in diff_out.splitlines()):
        dashboard_changed = True

    with step_ctx(f"Rolling back git checkout to {target_full[:8]}"):
        rb_ok, rb_steps, rb_err = _rollback_git(
            resolved, git_bin, target_full, sync_deps=sync_deps
        )
    if not rb_ok:
        return UpdateResult(
            ok=False,
            previous_sha=cur_short,
            current_sha=cur_short,
            steps=rb_steps,
            error=rb_err,
        )

    _, new_short, _ = _run([git_bin, "rev-parse", "--short", "HEAD"], cwd=resolved)
    result = UpdateResult(
        ok=True,
        updated=True,
        rolled_back=True,
        previous_sha=cur_short,
        current_sha=new_short,
        steps=rb_steps,
    )

    should_build_ui = (
        not effective_agent_only
        and (resolved / "dashboard" / "package.json").exists()
        and (rebuild_ui or dashboard_changed)
    )
    if should_build_ui:
        ok_ui, err_ui = _rebuild_dashboard_bundle(
            resolved,
            step_ctx=step_ctx,
            install_label="Installing dashboard dependencies for rolled-back revision",
            build_label="Rebuilding dashboard bundle for rolled-back revision",
        )
        if ok_ui:
            result.ui_rebuilt = True
            result.steps.append("Rebuilt dashboard bundle (tsc -b && vite build)")
        elif err_ui is not None:
            result.ok = False
            result.error = f"Rollback succeeded in git, but dashboard rebuild failed: {err_ui}"
            return result

    if restart_services:
        with step_ctx("Restarting active services"):
            restarted = _restart_active_services()
        result.restarted_services = restarted
        if restarted:
            result.steps.append(f"Restarted active services: {', '.join(restarted)}")

    meta["previous_sha"] = cur_short
    meta["previous_full_sha"] = cur_full
    meta["current_full_sha"] = target_full
    meta["updated_at"] = time.time()
    write_install_meta(meta)
    return result
