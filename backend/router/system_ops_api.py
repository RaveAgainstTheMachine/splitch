"""Authenticated, secret-redacted system logs and OS service status/restart API.

Powers Settings -> Security & System -> System Logs & Services (matches `splitch logs` and
`splitch service` CLI commands).
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import sys
from collections.abc import Callable
from typing import Annotated, Literal

import psutil
from fastapi import APIRouter, HTTPException, Query, Request

from backend.router.config import default_data_root
from backend.router.memory_store import redact_secrets
from backend.shared.models.platform import (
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


def redact_log_line(line: str) -> str:
    """Redact API keys, join tokens, Bearer headers, and secret patterns from log lines."""
    cleaned = redact_secrets(line)
    return _EXTRA_LOG_SECRET_RE.sub("[REDACTED]", cleaned)


def _read_logs_sync(target: LogTarget, tail: int) -> SystemLogResponse:
    clamped_tail = max(1, min(1000, int(tail)))
    data_root = default_data_root()
    log_path = data_root / "logs" / _LOG_FILE_MAP[target]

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
            )

    return SystemLogResponse(
        target=target,
        path=str(log_path),
        exists=False,
        lines=[],
        total_lines=0,
        redacted=True,
        source="missing",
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


def _query_services_sync() -> SystemServicesResponse:
    plat = sys.platform
    items: list[ServiceItemStatus] = []

    if plat.startswith("linux") and shutil.which("systemctl"):
        for tgt in ("router", "agent", "llama"):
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
                    target=tgt,  # type: ignore[arg-type]
                    unit=unit,
                    platform=plat,
                    installed=installed,
                    active=active,
                    status_text=st,
                )
            )
        return SystemServicesResponse(platform=plat, manager="systemd", services=items)

    if plat == "darwin" and shutil.which("launchctl"):
        uid = os.getuid()
        for tgt in ("router", "agent", "llama"):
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
                    target=tgt,  # type: ignore[arg-type]
                    unit=lbl,
                    platform=plat,
                    installed=loaded,
                    active=loaded,
                    status_text="loaded" if loaded else "not loaded",
                )
            )
        return SystemServicesResponse(platform=plat, manager="launchd", services=items)

    if plat == "win32":
        pid_map = {"router": "router.pid", "agent": "agent.pid"}
        for tgt in ("router", "agent", "llama"):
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
                    target=tgt,  # type: ignore[arg-type]
                    unit=tn,
                    platform=plat,
                    installed=installed,
                    active=active,
                    status_text=st_txt,
                )
            )
        return SystemServicesResponse(platform=plat, manager="task_scheduler", services=items)

    return SystemServicesResponse(platform=plat, manager="none", services=items)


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
        # Fallback for standalone/non-scheduled installs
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


def build_system_ops_router(
    assert_ui_update_allowed: Callable[[Request], None],
) -> APIRouter:
    """Mount `/api/system/logs`, `/api/system/services`, and `/api/system/services/{target}/restart`."""
    router = APIRouter(tags=["system"])

    @router.get("/api/system/logs", response_model=SystemLogResponse)
    async def get_system_logs(
        target: Annotated[LogTarget, Query()] = "agent",
        tail: Annotated[int, Query(ge=1, le=1000)] = 200,
    ) -> SystemLogResponse:
        return await asyncio.to_thread(_read_logs_sync, target, tail)

    @router.get("/api/system/services", response_model=SystemServicesResponse)
    async def get_system_services() -> SystemServicesResponse:
        return await asyncio.to_thread(_query_services_sync)

    @router.post("/api/system/services/{target}/restart", response_model=ServiceRestartResponse)
    async def restart_system_service(
        target: ServiceTarget,
        request: Request,
    ) -> ServiceRestartResponse:
        assert_ui_update_allowed(request)
        if target not in ("router", "agent", "llama"):
            raise HTTPException(status_code=400, detail=f"Unsupported service target: {target}")
        return await asyncio.to_thread(_restart_service_sync, target)

    return router
