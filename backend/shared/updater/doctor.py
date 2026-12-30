"""Environment diagnostics (`run_doctor`) and safe automated remediation (`fix_doctor_issues`)."""

from __future__ import annotations

import contextlib
import os
import platform
import shutil
import sqlite3
import sys
from pathlib import Path

from backend.router.config import default_data_root
from backend.shared.engines import (
    EngineBackend,
    EngineTarget,
    get_engine_status,
    install_or_update_engine,
)
from backend.shared.progress import TerminalProgress, null_step
from backend.shared.updater.env import (
    _find_git_bin,
    _find_node_bin,
    _parse_major,
    _rebuild_dashboard_bundle,
    _run,
    read_install_meta,
    resolve_app_dir,
)
from backend.shared.updater.models import CheckStatus, DoctorCheck, DoctorReport
from backend.shared.updater.probes import (
    _check_engine_services,
    _detect_accelerator,
    _probe_local_engines,
    _probe_local_media_engines,
    _read_active_llama_exec_args,
)
from backend.version import __version__ as VERSION


def run_doctor(
    app_dir: Path | None = None,
    *,
    check_engine_updates: bool = False,
) -> DoctorReport:
    resolved_app = resolve_app_dir(app_dir)
    meta = read_install_meta()
    data_root = default_data_root()
    checks: list[DoctorCheck] = []

    # 1. Python
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    py_ok = sys.version_info >= (3, 11)
    checks.append(
        DoctorCheck(
            name="python",
            status="ok" if py_ok else "error",
            summary=f"Python {py_ver}",
            detail=sys.executable,
            fix=None if py_ok else "Install Python 3.11+ or run install.sh to bootstrap via uv",
        )
    )

    # 2. uv
    uv_bin = shutil.which("uv")
    if uv_bin:
        _, uv_ver, _ = _run([uv_bin, "--version"], timeout=4.0)
        checks.append(DoctorCheck(name="uv", status="ok", summary=uv_ver or "uv installed", detail=uv_bin))
    else:
        checks.append(
            DoctorCheck(
                name="uv",
                status="warn",
                summary="uv not found on PATH",
                fix="Install uv: curl -LsSf https://astral.sh/uv/install.sh | sh",
            )
        )

    # 3. Git / Update capability
    git_bin = _find_git_bin()
    if git_bin and (resolved_app / ".git").exists():
        _, branch, _ = _run([git_bin, "rev-parse", "--abbrev-ref", "HEAD"], cwd=resolved_app)
        _, sha, _ = _run([git_bin, "rev-parse", "--short", "HEAD"], cwd=resolved_app)
        _, dirty_out, _ = _run([git_bin, "status", "--porcelain"], cwd=resolved_app)
        state = "dirty" if dirty_out else "clean"
        checks.append(
            DoctorCheck(
                name="git",
                status="ok" if not dirty_out else "info",
                summary=f"{branch}@{sha} ({state})",
                detail=str(resolved_app),
            )
        )
    else:
        checks.append(
            DoctorCheck(
                name="git",
                status="info",
                summary="Non-git source installation" if git_bin else "git not installed",
                detail=str(resolved_app),
                fix="Re-run install.sh to update non-git installations",
            )
        )

    # 4. Node.js & Dashboard bundle
    agent_only = bool(meta.get("agent_only", False))
    node_bin, npm_bin, node_ver = _find_node_bin()
    if agent_only:
        checks.append(
            DoctorCheck(
                name="nodejs",
                status="info",
                summary="Skipped (installed in agent-only mode)",
            )
        )
    elif node_bin and _parse_major(node_ver) >= 20 and npm_bin:
        checks.append(
            DoctorCheck(name="nodejs", status="ok", summary=f"Node.js v{node_ver}", detail=node_bin)
        )
    else:
        checks.append(
            DoctorCheck(
                name="nodejs",
                status="warn",
                summary=f"Node.js v{node_ver} (< 20)" if node_ver else "Node.js 20+ not found",
                fix="Run install.sh to bootstrap a standalone Node.js LTS runtime for dashboard builds",
            )
        )

    dist_index = resolved_app / "dashboard" / "dist" / "index.html"
    if dist_index.exists():
        checks.append(
            DoctorCheck(
                name="dashboard_dist",
                status="ok",
                summary="Built dashboard bundle present",
                detail=str(dist_index),
            )
        )
    elif agent_only:
        checks.append(
            DoctorCheck(
                name="dashboard_dist",
                status="info",
                summary="Not built (agent-only node)",
            )
        )
    else:
        checks.append(
            DoctorCheck(
                name="dashboard_dist",
                status="warn",
                summary="dashboard/dist/index.html missing",
                fix=f"Build UI: (cd {resolved_app / 'dashboard'} && npm install && npm run build)",
            )
        )

    # 5. Accelerator, Installed Engine Binary & Reachable Local Engine
    eng_status = get_engine_status(check_remote=check_engine_updates)
    checks.append(_detect_accelerator(eng_status.installed))
    checks.extend(_check_engine_services())
    if eng_status.installed:
        primary = eng_status.installed[0]
        parts = [f"{e.engine} ({e.build_tag or e.version or 'installed'})" for e in eng_status.installed]
        if eng_status.update_available and eng_status.latest_llama_tag:
            checks.append(
                DoctorCheck(
                    name="engine_binary",
                    status="warn",
                    summary=f"{', '.join(parts)} — update available ({eng_status.latest_llama_tag})",
                    detail=primary.path,
                    fix="Run: splitch engine update",
                )
            )
        else:
            tag_note = (
                f" • latest: {eng_status.latest_llama_tag}"
                if eng_status.latest_llama_tag
                else ""
            )
            checks.append(
                DoctorCheck(
                    name="engine_binary",
                    status="ok",
                    summary=f"{', '.join(parts)}{tag_note}",
                    detail=primary.path,
                )
            )
    else:
        checks.append(
            DoctorCheck(
                name="engine_binary",
                status="warn",
                summary=(
                    f"No local inference engine binary found (recommended backend: "
                    f"{eng_status.recommended_backend})"
                ),
                fix="Run: splitch engine install llama.cpp  (or `splitch doctor --fix`)",
            )
        )
    checks.append(_probe_local_engines(eng_status.installed))
    if eng_status.installed_backend:
        if eng_status.backend_mismatch:
            checks.append(
                DoctorCheck(
                    name="engine_backend",
                    status="warn",
                    summary=(
                        f"llama.cpp installed with '{eng_status.installed_backend}' backend, "
                        f"but host recommends '{eng_status.recommended_backend}'"
                    ),
                    fix=(
                        f"Run: splitch doctor --fix  or  splitch engine install llama.cpp "
                        f"--backend {eng_status.recommended_backend} --force"
                    ),
                )
            )
        else:
            checks.append(
                DoctorCheck(
                    name="engine_backend",
                    status="ok",
                    summary=f"llama.cpp using recommended '{eng_status.installed_backend}' backend",
                )
            )
    sd_inst = next((e for e in eng_status.installed if e.engine == "sd.cpp"), None)
    checks.append(_probe_local_media_engines(sd_inst.path if sd_inst else None))

    # 6. Data dir & SQLite WAL
    data_dir = Path(os.getenv("SPLITCH_DATA_DIR", str(data_root / "data")))
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        db_path = data_dir / "chats.db"
        if db_path.exists():
            with sqlite3.connect(db_path, timeout=2.0) as conn:
                conv_cnt = conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0]
            checks.append(
                DoctorCheck(
                    name="data_dir",
                    status="ok",
                    summary=f"Writable ({conv_cnt} conversations in SQLite)",
                    detail=str(data_dir),
                )
            )
        else:
            checks.append(
                DoctorCheck(
                    name="data_dir",
                    status="ok",
                    summary="Writable (fresh data directory)",
                    detail=str(data_dir),
                )
            )
    except (OSError, sqlite3.Error) as exc:
        checks.append(
            DoctorCheck(
                name="data_dir",
                status="error",
                summary=f"Data directory error: {exc}",
                detail=str(data_dir),
            )
        )

    # 7. Security & TLS posture summary
    api_key_set = bool(
        os.getenv("SPLITCH_API_KEY", "").strip() or os.getenv("SPLITCH_API_KEY_HASH", "").strip()
    )
    agent_tok_set = bool(
        os.getenv("SPLITCH_AGENT_TOKEN", "").strip()
        or os.getenv("SPLITCH_ROUTER_PUBLIC_KEY", "").strip()
        or os.getenv("SPLITCH_ROUTER_PRIVATE_KEY", "").strip()
        or (data_dir / "router_ed25519.pem").is_file()
    )
    tools_on = os.getenv("SPLITCH_ENABLE_TOOLS", "0").strip().lower() in ("1", "true", "yes")
    tls_configured = bool(
        os.getenv("SPLITCH_TLS_CERT", "").strip()
        or os.getenv("SPLITCH_LETSENCRYPT_DOMAIN", "").strip()
        or os.getenv("SPLITCH_TLS_SELF_SIGNED", "").strip().lower() in ("1", "true", "yes")
    )
    tls_label = "ON" if tls_configured else "off (HTTP / external proxy)"
    sec_status: CheckStatus = "warn" if (tools_on and not (api_key_set or agent_tok_set)) else "ok"
    checks.append(
        DoctorCheck(
            name="security",
            status=sec_status,
            summary=(
                f"API Key: {'ON' if api_key_set else 'off'} • "
                f"Agent Token: {'ON' if agent_tok_set else 'off'} • "
                f"TLS: {tls_label} • "
                f"Workspace Tools: {'ON' if tools_on else 'off'}"
            ),
            fix=(
                "Set SPLITCH_API_KEY & SPLITCH_AGENT_TOKEN before exposing a tools-enabled node beyond localhost"
                if sec_status == "warn"
                else None
            ),
        )
    )

    # 8. Desktop / Tray router TLS & reachability (if desktop.json exists)
    if (data_root / "desktop.json").is_file():
        with contextlib.suppress(ImportError, OSError, ValueError):
            import ssl

            import httpx

            from backend.desktop.shortcuts import (
                _check_router_healthy,
                _resolve_ca_bundle,
                load_desktop_config,
            )

            dcfg = load_desktop_config()
            rurl = dcfg.router_url.rstrip("/")
            if _check_router_healthy(rurl, timeout=1.5):
                checks.append(
                    DoctorCheck(
                        name="desktop_router",
                        status="ok",
                        summary=f"Desktop router reachable ({rurl})",
                    )
                )
            elif rurl.startswith("http://") and _check_router_healthy(
                "https://" + rurl.removeprefix("http://"), timeout=1.5
            ):
                https_url = "https://" + rurl.removeprefix("http://")
                checks.append(
                    DoctorCheck(
                        name="desktop_router",
                        status="warn",
                        summary=f"desktop.json uses http:// while router serves {https_url}",
                        fix="Run: splitch doctor --fix (auto-upgrades desktop.json to https://)",
                    )
                )
            else:
                tls_untrusted = False
                if rurl.startswith("https://"):
                    try:
                        ca_path = _resolve_ca_bundle()
                        verify_ctx: bool | ssl.SSLContext = True
                        if isinstance(ca_path, str) and ca_path:
                            with contextlib.suppress(OSError, ssl.SSLError):
                                verify_ctx = ssl.create_default_context(cafile=ca_path)
                        httpx.get(f"{rurl}/health", timeout=1.5, verify=verify_ctx)
                    except httpx.HTTPError as exc:
                        if "CERTIFICATE_VERIFY_FAILED" in str(exc) or isinstance(
                            getattr(exc, "__cause__", None), ssl.SSLCertVerificationError
                        ):
                            tls_untrusted = True
                checks.append(
                    DoctorCheck(
                        name="desktop_router",
                        status="warn",
                        summary=(
                            f"Desktop router TLS cert untrusted ({rurl})"
                            if tls_untrusted
                            else f"Desktop router unreachable ({rurl})"
                        ),
                        fix=(
                            f"Copy cluster-ca.pem to {data_root / 'certs' / 'cluster-ca.pem'} or set SPLITCH_CA_BUNDLE"
                            if tls_untrusted
                            else "Ensure the target router is running or update router_url via `splitch desktop install --url ...`"
                        ),
                    )
                )

    # 9. Version-synced declarative doctor repair registry checks
    from backend.shared.doctor_registry import DoctorContext, run_registry_checks

    reg_ctx = DoctorContext(
        app_dir=resolved_app,
        data_root=data_root,
        data_dir=data_dir,
        meta=dict(meta),
        install_mode=str(meta.get("mode") or "source"),
    )
    existing_by_name = {c.name: c for c in checks}
    for rchk in run_registry_checks(reg_ctx):
        prev = existing_by_name.get(rchk.name)
        if prev is not None and prev.status in ("warn", "error"):
            continue
        if prev is not None and rchk.status == "ok":
            continue
        checks.append(rchk)
        existing_by_name[rchk.name] = rchk

    overall_ok = all(c.status != "error" for c in checks)
    return DoctorReport(
        version=VERSION,
        platform=platform.system(),
        arch=platform.machine(),
        app_dir=str(resolved_app),
        data_root=str(data_root),
        install_mode=str(meta.get("mode") or "source"),
        ok=overall_ok,
        checks=checks,
    )


def fix_doctor_issues(
    *,
    app_dir: Path | None = None,
    engine: EngineTarget = "llama.cpp",
    backend: EngineBackend = "auto",
    with_media: bool = False,
    progress: TerminalProgress | None = None,
) -> list[str]:
    """Attempt safe local remediation for missing engine binary or unbuilt dashboard."""
    step_ctx = progress.step if progress is not None else null_step
    resolved = resolve_app_dir(app_dir)
    with step_ctx("Inspecting environment"):
        report = run_doctor(app_dir=resolved, check_engine_updates=True)
    actions: list[str] = []

    by_name = {c.name: c for c in report.checks}

    dist_chk = by_name.get("dashboard_dist")
    if dist_chk and dist_chk.status == "warn" and (resolved / "dashboard" / "package.json").exists():
        ok_ui, err_ui = _rebuild_dashboard_bundle(
            resolved,
            step_ctx=step_ctx,
            require_node_error="Cannot rebuild dashboard: Node.js 20+ not found (re-run install.sh)",
        )
        if ok_ui:
            actions.append("Rebuilt missing dashboard bundle (dashboard/dist)")
        elif err_ui:
            actions.append(err_ui)

    eng_chk = by_name.get("engine_binary")
    if eng_chk and eng_chk.status == "warn":
        res = install_or_update_engine(engine, backend=backend, progress=progress)
        if res.ok:
            actions.extend(res.steps)
        else:
            actions.append(f"Engine install/update failed: {res.error}")

    if with_media or engine == "sd.cpp":
        sd_res = install_or_update_engine("sd.cpp", backend=backend, progress=progress)
        if sd_res.ok:
            actions.extend(sd_res.steps)
        else:
            actions.append(f"Media engine (sd.cpp) install failed: {sd_res.error}")

    # Run all declarative version-synced repair rules idempotently
    from backend.shared.doctor_registry import DoctorContext, run_registry_repairs

    data_root = default_data_root()
    data_dir = Path(os.getenv("SPLITCH_DATA_DIR", str(data_root / "data")))
    meta = read_install_meta()
    reg_ctx = DoctorContext(
        app_dir=resolved,
        data_root=data_root,
        data_dir=data_dir,
        meta=dict(meta),
        install_mode=str(meta.get("mode") or "source"),
        auto_apply_service_install=True,
    )
    reg_actions = run_registry_repairs(reg_ctx)
    actions.extend(reg_actions)

    # Restart failing engine service if not already restarted by a registry rule
    svc_chk = by_name.get("engine_service")
    already_restarted = any(
        a.startswith(("Restarted ", "Installed persistent llama-server")) for a in reg_actions
    )
    if svc_chk and svc_chk.status in ("error", "warn") and not already_restarted:
        kind, llama_unit, _cfg_path, _exec_args = _read_active_llama_exec_args()
        if kind == "systemd" and shutil.which("systemctl"):
            _run(["systemctl", "--user", "daemon-reload"], timeout=8.0)
            _run(["systemctl", "--user", "reset-failed", llama_unit], timeout=5.0)
            rc_r, _, _ = _run(["systemctl", "--user", "restart", llama_unit], timeout=12.0)
            if rc_r == 0:
                actions.append(f"Restarted {llama_unit}")
        elif kind == "launchd" and shutil.which("launchctl"):
            uid = os.getuid()
            rc_k, _, _ = _run(
                ["launchctl", "kickstart", "-k", f"gui/{uid}/{llama_unit}"],
                timeout=10.0,
            )
            if rc_k == 0:
                actions.append(f"Restarted LaunchAgent {llama_unit}")

    if not actions:
        actions.append("Nothing to fix — all auto-remediable checks are already healthy")
    return actions
