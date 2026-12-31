"""Shared, secret-redacted system log, OS service, and sandbox posture helpers.

Reused identically by both `splitch-router` (`backend/router/system_ops_api.py`) and
`splitch-agent` (`backend/agent/system_ops_routes.py`).
"""

from __future__ import annotations

import os
import platform
import re
import shutil
import sys
from typing import Literal

import psutil

from backend.router.config import default_data_root
from backend.router.memory_store import redact_secrets
from backend.shared.models.platform import (
    SandboxPosture,
    ServiceItemStatus,
    ServiceRestartResponse,
    SystemLogResponse,
    SystemServicesResponse,
)
from backend.shared.subproc import run_hidden

LogTarget = Literal["router", "agent", "llama", "tray"]
ServiceTarget = Literal["router", "agent", "llama"]

_LOG_FILE_MAP: dict[str, str] = {
    "router": "router.log",
    "agent": "agent.log",
    "llama": "llama-server.log",
    "tray": "tray.log",
}
_SYSTEMD_UNIT_MAP: dict[str, str] = {
    "router": "splitch-router.service",
    "agent": "splitch-agent.service",
    "llama": "splitch-llama.service",
}
_LAUNCHD_LABEL_MAP: dict[str, str] = {
    "router": "com.splitch.router",
    "agent": "com.splitch.agent",
    "llama": "com.splitch.llama",
}
_WIN_TASK_MAP: dict[str, str] = {
    "router": "SplitchRouter",
    "agent": "SplitchAgent",
    "llama": "SplitchLlama",
}
_EXTRA_LOG_SECRET_RE = re.compile(
    r"(?i)(?:Bearer\s+[A-Za-z0-9._\-+/=]{8,}|spj_[A-Za-z0-9_\-]{6,}|SPLITCH_API_KEY\s*=\s*\S+|SPLITCH_AGENT_TOKEN\s*=\s*\S+)"
)


def host_label() -> str:
    """Return a concise human-readable hostname for the current machine."""
    return (platform.node() or os.getenv("HOSTNAME", "") or "localhost").strip()


def redact_log_line(line: str) -> str:
    """Redact API keys, join tokens, Bearer headers, and secret patterns from log lines."""
    cleaned = redact_secrets(line)
    return _EXTRA_LOG_SECRET_RE.sub("[REDACTED]", cleaned)


def _read_logs_sync(
    target: LogTarget,
    tail: int,
    *,
    scope: Literal["router", "node"] = "router",
    node_id: str | None = None,
) -> SystemLogResponse:
    clamped_tail = max(1, min(1000, int(tail)))
    data_root = default_data_root()
    log_path = data_root / "logs" / _LOG_FILE_MAP[target]
    hlabel = host_label()

    if log_path.is_file():
        try:
            raw_lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError as exc:
            return SystemLogResponse(
                target=target,
                path=str(log_path),
                exists=True,
                lines=[f"Failed to read log file: {exc}"],
                total_lines=0,
                redacted=True,
                source="file",
                host_label=hlabel,
                node_id=node_id,
                scope=scope,
            )
        selected = [redact_log_line(ln) for ln in raw_lines[-clamped_tail:]]
        return SystemLogResponse(
            target=target,
            path=str(log_path),
            exists=True,
            lines=selected,
            total_lines=len(raw_lines),
            redacted=True,
            source="file",
            host_label=hlabel,
            node_id=node_id,
            scope=scope,
        )

    if sys.platform.startswith("linux") and shutil.which("journalctl") and target in _SYSTEMD_UNIT_MAP:
        unit = _SYSTEMD_UNIT_MAP[target]
        proc = run_hidden(
            ["journalctl", "--user", "-u", unit, "-n", str(clamped_tail), "--no-pager"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5.0,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            raw_lines = proc.stdout.splitlines()
            selected = [redact_log_line(ln) for ln in raw_lines[-clamped_tail:]]
            return SystemLogResponse(
                target=target,
                path=f"journald:{unit}",
                exists=True,
                lines=selected,
                total_lines=len(raw_lines),
                redacted=True,
                source="journalctl",
                host_label=hlabel,
                node_id=node_id,
                scope=scope,
            )

    return SystemLogResponse(
        target=target,
        path=str(log_path),
        exists=False,
        lines=[],
        total_lines=0,
        redacted=True,
        source="missing",
        host_label=hlabel,
        node_id=node_id,
        scope=scope,
    )


def _pid_file_alive(name: str) -> bool:
    p = default_data_root() / name
    if not p.is_file():
        return False
    try:
        pid = int(p.read_text(encoding="utf-8").strip())
        return pid > 0 and psutil.pid_exists(pid)
    except (OSError, ValueError, psutil.Error):
        return False


def _query_services_sync(
    *,
    targets: tuple[ServiceTarget, ...] = ("router", "agent", "llama"),
    scope: Literal["router", "node"] = "router",
    node_id: str | None = None,
) -> SystemServicesResponse:
    plat = sys.platform
    hlabel = host_label()
    items: list[ServiceItemStatus] = []

    if plat.startswith("linux") and shutil.which("systemctl"):
        for tgt in targets:
            unit = _SYSTEMD_UNIT_MAP[tgt]
            proc = run_hidden(
                ["systemctl", "--user", "is-active", unit],
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )
            st = (proc.stdout or "").strip() or "inactive"
            active = proc.returncode == 0 and st == "active"
            installed = st != "not-found" and "could not be found" not in (proc.stderr or "").lower()
            items.append(
                ServiceItemStatus(
                    target=tgt,
                    unit=unit,
                    platform=plat,
                    installed=installed,
                    active=active,
                    status_text=st,
                )
            )
        return SystemServicesResponse(
            platform=plat,
            manager="systemd",
            services=items,
            host_label=hlabel,
            node_id=node_id,
            scope=scope,
        )

    if plat == "darwin" and shutil.which("launchctl"):
        uid = os.getuid()
        for tgt in targets:
            lbl = _LAUNCHD_LABEL_MAP[tgt]
            proc = run_hidden(
                ["launchctl", "print", f"gui/{uid}/{lbl}"],
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )
            loaded = proc.returncode == 0
            items.append(
                ServiceItemStatus(
                    target=tgt,
                    unit=lbl,
                    platform=plat,
                    installed=loaded,
                    active=loaded,
                    status_text="loaded" if loaded else "not loaded",
                )
            )
        return SystemServicesResponse(
            platform=plat,
            manager="launchd",
            services=items,
            host_label=hlabel,
            node_id=node_id,
            scope=scope,
        )

    if plat == "win32":
        pid_map = {"router": "router.pid", "agent": "agent.pid"}
        for tgt in targets:
            tn = _WIN_TASK_MAP[tgt]
            proc = run_hidden(
                ["schtasks", "/Query", "/TN", tn, "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=4.0,
                check=False,
            )
            installed = proc.returncode == 0
            out = (proc.stdout or "").strip()
            active = "running" in out.lower() or (tgt in pid_map and _pid_file_alive(pid_map[tgt]))
            st_txt = out.split(",")[-1].strip().strip('"') if (installed and out) else "not installed"
            if active and st_txt.lower() in ("not installed", "ready"):
                st_txt = "running (process)"
            items.append(
                ServiceItemStatus(
                    target=tgt,
                    unit=tn,
                    platform=plat,
                    installed=installed,
                    active=active,
                    status_text=st_txt,
                )
            )
        return SystemServicesResponse(
            platform=plat,
            manager="task_scheduler",
            services=items,
            host_label=hlabel,
            node_id=node_id,
            scope=scope,
        )

    return SystemServicesResponse(
        platform=plat,
        manager="none",
        services=items,
        host_label=hlabel,
        node_id=node_id,
        scope=scope,
    )


def _restart_service_sync(target: ServiceTarget) -> ServiceRestartResponse:
    plat = sys.platform
    if plat.startswith("linux") and shutil.which("systemctl"):
        unit = _SYSTEMD_UNIT_MAP[target]
        proc = run_hidden(
            ["systemctl", "--user", "restart", unit],
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
        )
        ok = proc.returncode == 0
        return ServiceRestartResponse(
            ok=ok,
            target=target,
            message=f"Restarted {unit}" if ok else (proc.stderr or proc.stdout or "restart failed").strip(),
        )

    if plat == "darwin" and shutil.which("launchctl"):
        lbl = _LAUNCHD_LABEL_MAP[target]
        uid = os.getuid()
        proc = run_hidden(
            ["launchctl", "kickstart", "-k", f"gui/{uid}/{lbl}"],
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
        )
        ok = proc.returncode == 0
        return ServiceRestartResponse(
            ok=ok,
            target=target,
            message=f"Restarted {lbl}" if ok else (proc.stderr or proc.stdout or "restart failed").strip(),
        )

    if plat == "win32":
        tn = _WIN_TASK_MAP[target]
        run_hidden(["schtasks", "/End", "/TN", tn], capture_output=True, timeout=6.0, check=False)
        proc = run_hidden(
            ["schtasks", "/Run", "/TN", tn],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8.0,
            check=False,
        )
        if proc.returncode == 0:
            return ServiceRestartResponse(ok=True, target=target, message=f"Restarted scheduled task {tn}")
        if target in ("router", "agent"):
            from backend.shared.updater import _restart_detached_process

            data_root = default_data_root()
            if _restart_detached_process(data_root / f"{target}.pid", data_root / f"{target}_launch.json"):
                return ServiceRestartResponse(ok=True, target=target, message=f"Restarted detached {target} process")
        return ServiceRestartResponse(
            ok=False,
            target=target,
            message=(proc.stderr or proc.stdout or f"Task {tn} not installed").strip(),
        )

    return ServiceRestartResponse(
        ok=False,
        target=target,
        message=f"Service restart is not supported on platform '{plat}'",
    )


def _normalize_sandbox_backend(raw: str) -> Literal["bwrap", "seatbelt", "appcontainer", "none"]:
    cleaned = (raw or "").strip().lower().split("+", 1)[0]
    if cleaned in ("bwrap", "wsl-bwrap"):
        return "bwrap"
    if cleaned == "seatbelt":
        return "seatbelt"
    if cleaned == "appcontainer":
        return "appcontainer"
    return "none"


def collect_sandbox_posture_sync(
    *,
    node_id: str = "local",
    tools_enabled: bool = False,
    workspace_root: str = "",
    sandbox_mode: str = "required",
    allow_net: bool = False,
) -> SandboxPosture:
    """Collect OS sandbox availability and workspace ACL posture for this node."""
    from backend.agent.tools import detect_effective_sandbox
    from backend.agent.workspace_acl import load_workspace_acl

    raw_backend = detect_effective_sandbox(sandbox_mode, allow_net=allow_net)
    backend = _normalize_sandbox_backend(raw_backend)
    available = backend != "none"

    acl_default = "exec"
    acl_rule_count = 0
    acl_configured = False
    try:
        acl_default, rules, acl_configured = load_workspace_acl()
        acl_rule_count = len(rules)
    except Exception:  # noqa: BLE001 — fail closed on malformed ACL
        acl_default = "deny"
        acl_configured = True

    return SandboxPosture(
        node_id=node_id,
        host_label=host_label(),
        platform=sys.platform,
        tools_enabled=bool(tools_enabled),
        workspace_root=workspace_root,
        sandbox_backend=backend,
        sandbox_available=available,
        acl_configured=acl_configured,
        acl_default=acl_default,
        acl_rule_count=acl_rule_count,
        online=True,
    )
