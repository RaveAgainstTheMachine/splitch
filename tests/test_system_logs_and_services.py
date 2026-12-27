"""Acceptance tests for System Logs & Services API (backend/router/system_ops_api.py)."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from backend.router.system_ops_api import build_system_ops_router, redact_log_line
from backend.shared.models.platform import (
    ServiceRestartResponse,
    SystemLogResponse,
    SystemServicesResponse,
)


def _make_client(*, allow_update: bool = True) -> tuple[TestClient, list[Request]]:
    """Build a TestClient with system_ops_api router and tracked update guard."""
    calls: list[Request] = []

    def _guard(request: Request) -> None:
        calls.append(request)
        if not allow_update:
            raise HTTPException(status_code=403, detail="UI updates are disabled")

    app = FastAPI()
    app.include_router(build_system_ops_router(_guard))
    return TestClient(app), calls


def test_redact_log_line_strips_secrets_and_preserves_benign_text() -> None:
    """redact_log_line strips Bearer, spj_, SPLITCH_API_KEY, and SPLITCH_AGENT_TOKEN."""
    secrets = [
        "sk-secret-1234567890",
        "spj_abcdef123456",
        "supersecret",
        "tok123",
    ]
    sample = (
        "2026-01-01 INFO Authorization: Bearer sk-secret-1234567890 "
        "join=spj_abcdef123456 SPLITCH_API_KEY=supersecret SPLITCH_AGENT_TOKEN=tok123"
    )
    redacted = redact_log_line(sample)
    for secret in secrets:
        assert secret not in redacted
    assert "2026-01-01 INFO" in redacted

    benign = "2026-01-01 INFO splitch-agent healthy latency=12ms"
    assert redact_log_line(benign) == benign


def test_get_system_logs_missing_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GET /api/system/logs returns exists=False, source='missing' when log is absent."""
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))
    monkeypatch.setattr(shutil, "which", lambda _name: None)

    client, _ = _make_client()
    resp = client.get("/api/system/logs", params={"target": "agent", "tail": 20})

    assert resp.status_code == 200
    payload = SystemLogResponse.model_validate(resp.json())
    assert payload.target == "agent"
    assert payload.exists is False
    assert payload.source == "missing"
    assert payload.lines == []


def test_get_system_logs_reads_trailing_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GET /api/system/logs respects tail parameter when log file exists."""
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))
    log_dir = tmp_path / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "agent.log"
    all_lines = [f"2026-01-01 INFO line-{i}" for i in range(35)]
    log_file.write_text("\n".join(all_lines) + "\n", encoding="utf-8")

    client, _ = _make_client()
    resp = client.get("/api/system/logs", params={"target": "agent", "tail": 20})

    assert resp.status_code == 200
    payload = SystemLogResponse.model_validate(resp.json())
    assert payload.exists is True
    assert payload.source == "file"
    assert payload.total_lines == 35
    assert len(payload.lines) == 20
    assert payload.lines == all_lines[-20:]


def test_get_system_logs_redacts_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GET /api/system/logs redacts secrets and sets redacted=True."""
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))
    log_dir = tmp_path / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "agent.log"
    raw_lines = [
        "INFO starting agent",
        "DEBUG header Authorization: Bearer sk-secret-1234567890",
        "DEBUG token spj_abcdef123456",
        "DEBUG env SPLITCH_API_KEY=supersecret",
        "DEBUG env SPLITCH_AGENT_TOKEN=tok123",
    ]
    log_file.write_text("\n".join(raw_lines) + "\n", encoding="utf-8")

    client, _ = _make_client()
    resp = client.get("/api/system/logs", params={"target": "agent", "tail": 20})

    assert resp.status_code == 200
    payload = SystemLogResponse.model_validate(resp.json())
    assert payload.exists is True
    assert payload.redacted is True
    body_text = resp.text
    for secret in (
        "sk-secret-1234567890",
        "spj_abcdef123456",
        "supersecret",
        "tok123",
    ):
        assert secret not in body_text


def test_get_system_logs_journalctl_fallback_redacts_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When log file is missing on Linux and journalctl is present, output is redacted."""
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(
        shutil, "which", lambda name: "/usr/bin/journalctl" if name == "journalctl" else None
    )

    def _fake_run(cmd: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=0,
            stdout=(
                "Apr 01 12:00:00 host splitch[1]: Authorization: Bearer sk-secret-1234567890\n"
                "Apr 01 12:00:01 host splitch[1]: SPLITCH_API_KEY=supersecret\n"
            ),
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", _fake_run)

    client, _ = _make_client()
    resp = client.get("/api/system/logs", params={"target": "agent", "tail": 20})

    assert resp.status_code == 200
    payload = SystemLogResponse.model_validate(resp.json())
    assert payload.exists is True
    assert payload.source == "journalctl"
    assert payload.redacted is True
    assert "sk-secret-1234567890" not in resp.text
    assert "supersecret" not in resp.text


@pytest.mark.parametrize("bad_target", ["../../etc/passwd", "evil", "../agent"])
def test_get_system_logs_rejects_invalid_target(
    bad_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GET /api/system/logs rejects unknown or path-traversal targets with 422."""
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))
    client, _ = _make_client()
    resp = client.get("/api/system/logs", params={"target": bad_target, "tail": 20})
    assert resp.status_code == 422


@pytest.mark.parametrize("bad_tail", [0, -5, 5000])
def test_get_system_logs_rejects_out_of_range_tail(
    bad_tail: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GET /api/system/logs rejects out-of-range tail values with 422."""
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))
    client, _ = _make_client()
    resp = client.get("/api/system/logs", params={"target": "agent", "tail": bad_tail})
    assert resp.status_code == 422


@pytest.mark.parametrize(
    ("platform_name", "binary_name", "expected_manager"),
    [
        ("linux", "systemctl", "systemd"),
        ("darwin", "launchctl", "launchd"),
        ("win32", "schtasks", "task_scheduler"),
        ("linux", None, "none"),
    ],
)
def test_get_system_services_reports_platform_manager_and_services(
    platform_name: str,
    binary_name: str | None,
    expected_manager: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GET /api/system/services returns platform, manager, and services list."""
    monkeypatch.setattr(sys, "platform", platform_name)
    if platform_name == "darwin" and not hasattr(os, "getuid"):
        monkeypatch.setattr(os, "getuid", lambda: 501, raising=False)
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name: f"/usr/bin/{name}" if binary_name and name == binary_name else None,
    )

    def _fake_run(cmd: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=cmd, returncode=1, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)

    client, _ = _make_client()
    resp = client.get("/api/system/services")

    assert resp.status_code == 200
    payload = SystemServicesResponse.model_validate(resp.json())
    assert payload.platform == platform_name
    assert payload.manager == expected_manager
    assert isinstance(payload.services, list)


def test_post_service_restart_fails_closed_when_guard_forbids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """POST /api/system/services/{target}/restart returns 403 when guard raises 403."""
    invoked: list[Any] = []
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **kwargs: invoked.append(cmd)
        or subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr=""),
    )

    client, calls = _make_client(allow_update=False)
    resp = client.post("/api/system/services/agent/restart")

    assert resp.status_code == 403
    assert len(calls) == 1
    assert invoked == []


def test_post_service_restart_rejects_invalid_target() -> None:
    """POST /api/system/services/evil/restart returns 422."""
    client, _ = _make_client(allow_update=True)
    resp = client.post("/api/system/services/evil/restart")
    assert resp.status_code == 422


@pytest.mark.parametrize(
    ("platform_name", "expected_bin"),
    [
        ("linux", "systemctl"),
        ("darwin", "launchctl"),
        ("win32", "schtasks"),
    ],
)
def test_post_service_restart_executes_os_command_when_allowed(
    platform_name: str,
    expected_bin: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """POST /api/system/services/{target}/restart executes OS restart command."""
    monkeypatch.setattr(sys, "platform", platform_name)
    if platform_name == "darwin" and not hasattr(os, "getuid"):
        monkeypatch.setattr(os, "getuid", lambda: 501, raising=False)
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name: f"/usr/bin/{name}" if name == expected_bin else None,
    )

    executed: list[list[str]] = []

    def _fake_run(cmd: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        cmd_list = [str(part) for part in cmd] if isinstance(cmd, (list, tuple)) else [str(cmd)]
        executed.append(cmd_list)
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="restarted", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)

    client, calls = _make_client(allow_update=True)
    resp = client.post("/api/system/services/agent/restart")

    assert resp.status_code == 200
    assert len(calls) == 1
    payload = ServiceRestartResponse.model_validate(resp.json())
    assert payload.ok is True
    assert payload.target == "agent"
    assert isinstance(payload.message, str)
    assert any(expected_bin in " ".join(cmd) for cmd in executed)
