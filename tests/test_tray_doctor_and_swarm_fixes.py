"""Spec-first independent verification tests for Splitch v0.72.5 fix bundle.

Covers:
  1. Doctor Tray Service Rule (`desktop_tray_service`, rule #11 in `backend/shared/doctor_registry.py`)
  2. Safe macOS Tray Restart (`set_tray_autostart`, `_reexec_tray`, `_restart_active_services`)
  3. `@git_diff:all` / `""` / `"git-diff"` Mention Fix (`backend/router/chat_context.py`)
  4. Swarm Worker Tool Approval — HMAC Fallback & Node-Bound Replay Rejection (`backend/router/swarm.py`)
"""

from __future__ import annotations

import asyncio
import json
import os
import plistlib
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from backend.agent import main as agent_main
from backend.desktop.shortcuts import set_tray_autostart
from backend.desktop.tray import _reexec_tray
from backend.router.chat_context import prepare_chat_turn
from backend.router.chat_store import ChatStore
from backend.router.config import SplitchConfig
from backend.router.swarm import SwarmManager
from backend.router.telemetry import ClusterState
from backend.shared.doctor_registry import (
    DOCTOR_REPAIRS,
    DoctorContext,
    DoctorRepairRule,
    get_repair_rule,
    run_registry_repairs,
)
from backend.shared.models import (
    ChatMentionRef,
    ConversationCreate,
    ConversationSummary,
    NodeStatus,
    NodeTelemetry,
    SwarmAgentRecord,
)
from backend.shared.secrets import (
    generate_ed25519_keypair,
    load_ed25519_private_key,
    load_ed25519_public_key,
)
from backend.shared.updater import DoctorCheck, _restart_active_services

_AGENT_ORIGIN = "http://127.0.0.1:8090"


def _setup_doctor_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Path, Path, Path, DoctorContext]:
    home_dir = tmp_path / "home"
    home_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home_dir))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home_dir))

    data_root = tmp_path / "data_root"
    data_dir = data_root / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(data_root))

    app_dir = tmp_path / "app"
    app_dir.mkdir(parents=True, exist_ok=True)
    ctx = DoctorContext(
        app_dir=app_dir,
        data_root=data_root,
        data_dir=data_dir,
        meta={"mode": "managed"},
        install_mode="managed",
    )
    return home_dir, data_root, data_dir, ctx


def _write_fake_launchctl(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    loaded_labels: set[str] | None = None,
    state: str = "running",
    pid: int = 4242,
) -> Path:
    fake_bin = tmp_path / "fake_bin"
    fake_bin.mkdir(parents=True, exist_ok=True)
    log_file = tmp_path / "launchctl.log"
    labels = sorted(loaded_labels or set())
    labels_case = " ".join(labels) if labels else "__none__"

    lc = fake_bin / "launchctl"
    lc.write_text(
        "#!/usr/bin/env sh\n"
        f'echo "$*" >> "{log_file}"\n'
        'if [ "$1" = "print" ]; then\n'
        '  target="$2"\n'
        '  label="${target##*/}"\n'
        f'  for known in {labels_case}; do\n'
        '    if [ "$label" = "$known" ]; then\n'
        f'      printf "%s = {{\\n\\tstate = {state}\\n\\tpid = {pid}\\n}}\\n" "$target"\n'
        "      exit 0\n"
        "    fi\n"
        "  done\n"
        "  exit 1\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    lc.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}")
    return log_file


def _patch_hybrid_httpx(
    monkeypatch: pytest.MonkeyPatch,
    agent_origin: str = _AGENT_ORIGIN,
    *,
    on_agent_response: Callable[[httpx.Request, httpx.Response], None] | None = None,
) -> None:
    """Route `httpx.AsyncClient` requests for `agent_origin` to real `agent_main.app`."""
    orig_async_client = httpx.AsyncClient
    asgi_tx = httpx.ASGITransport(app=agent_main.app)

    class _DispatchTransport(httpx.AsyncBaseTransport):
        def __init__(self, http_tx: httpx.AsyncBaseTransport) -> None:
            self._http_tx = http_tx

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            port_part = f":{request.url.port}" if request.url.port is not None else ""
            if f"{request.url.scheme}://{request.url.host}{port_part}" == agent_origin:
                resp = await asgi_tx.handle_async_request(request)
                if on_agent_response is not None:
                    on_agent_response(request, resp)
                return resp
            return await self._http_tx.handle_async_request(request)

        async def aclose(self) -> None:
            await self._http_tx.aclose()

    def _hybrid_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        if kwargs.get("transport") is not None:
            return orig_async_client(*args, **kwargs)
        http_tx = httpx.AsyncHTTPTransport(
            verify=kwargs.get("verify", True),
            limits=kwargs.get("limits") or httpx.Limits(),
        )
        kwargs["transport"] = _DispatchTransport(http_tx)
        return orig_async_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _hybrid_client)


# ---------------------------------------------------------------------------
# Spec 1: Doctor Tray Service Rule (`desktop_tray_service`, rule #11)
# ---------------------------------------------------------------------------


def test_doctor_tray_service_rule_registered() -> None:
    rule = get_repair_rule("desktop_tray_service")
    assert isinstance(rule, DoctorRepairRule)
    assert rule.id == "desktop_tray_service"
    assert rule.introduced_in == "v0.72.5"
    assert rule.check_name == "desktop_tray"
    assert any(r.id == "desktop_tray_service" for r in DOCTOR_REPAIRS)


def test_doctor_tray_service_darwin_detect_repair_and_idempotency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform == "win32":
        pytest.skip("POSIX launchd test")

    monkeypatch.setattr(sys, "platform", "darwin")
    home_dir, data_root, _, ctx = _setup_doctor_env(tmp_path, monkeypatch)
    (data_root / "desktop.json").write_text(
        json.dumps({"mode": "local", "autostart": True, "auto_tray": True}),
        encoding="utf-8",
    )

    uid = os.getuid()
    plist_path = home_dir / "Library" / "LaunchAgents" / "com.splitch.tray.plist"

    # 1) Missing plist + service not loaded -> warn, repair writes KeepAlive/SuccessfulExit & starts
    log_file = _write_fake_launchctl(tmp_path, monkeypatch, loaded_labels=set())
    rule = get_repair_rule("desktop_tray_service")
    chk = rule.detect(ctx)
    assert isinstance(chk, DoctorCheck)
    assert chk.name == "desktop_tray"
    assert chk.status == "warn"

    actions = run_registry_repairs(ctx, rule_ids={"desktop_tray_service"})
    assert len(actions) >= 1
    assert plist_path.is_file()
    plist_txt = plist_path.read_text(encoding="utf-8")
    assert "<key>KeepAlive</key>" in plist_txt
    assert "<key>SuccessfulExit</key><false/>" in plist_txt
    parsed_plist = plistlib.loads(plist_path.read_bytes())
    assert parsed_plist.get("KeepAlive") == {"SuccessfulExit": False}
    launchctl_log = log_file.read_text(encoding="utf-8")
    assert ("bootstrap" in launchctl_log) or ("kickstart" in launchctl_log)

    # 2) Legacy <key>KeepAlive</key><false/> plist even when loaded -> warn mentioning KeepAlive/plist
    plist_path.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<plist version="1.0"><dict>\n'
        "  <key>Label</key><string>com.splitch.tray</string>\n"
        "  <key>ProgramArguments</key><array><string>/usr/local/bin/splitch</string><string>tray</string></array>\n"
        "  <key>RunAtLoad</key><true/>\n"
        "  <key>KeepAlive</key><false/>\n"
        "</dict></plist>\n",
        encoding="utf-8",
    )
    (data_root / "tray.pid").write_text(str(os.getpid()), encoding="utf-8")
    log_file.write_text("", encoding="utf-8")
    _write_fake_launchctl(
        tmp_path, monkeypatch, loaded_labels={"com.splitch.tray"}, state="running"
    )
    chk_legacy = rule.detect(ctx)
    assert isinstance(chk_legacy, DoctorCheck)
    assert chk_legacy.name == "desktop_tray"
    assert chk_legacy.status == "warn"
    combined_msg = f"{chk_legacy.summary} {chk_legacy.detail or ''} {chk_legacy.fix or ''}".lower()
    assert ("keepalive" in combined_msg) or ("plist" in combined_msg)

    actions_legacy = run_registry_repairs(ctx, rule_ids={"desktop_tray_service"})
    assert len(actions_legacy) >= 1
    repaired_txt = plist_path.read_text(encoding="utf-8")
    assert "<key>KeepAlive</key><false/>" not in repaired_txt
    assert "<key>SuccessfulExit</key><false/>" in repaired_txt
    assert plistlib.loads(plist_path.read_bytes()).get("KeepAlive") == {"SuccessfulExit": False}
    assert f"kickstart -k gui/{uid}/com.splitch.tray" in log_file.read_text(encoding="utf-8")

    # 3) Running + valid plist + live PID -> None and strict idempotency
    assert rule.detect(ctx) is None
    assert run_registry_repairs(ctx, rule_ids={"desktop_tray_service"}) == []

    # 4) Dead tray.pid OR non-running launchctl state -> warn
    (data_root / "tray.pid").write_text("99999999", encoding="utf-8")
    _write_fake_launchctl(
        tmp_path, monkeypatch, loaded_labels={"com.splitch.tray"}, state="waiting"
    )
    chk_dead = rule.detect(ctx)
    assert isinstance(chk_dead, DoctorCheck)
    assert chk_dead.name == "desktop_tray"
    assert chk_dead.status == "warn"


def test_doctor_tray_service_linux_gui_and_headless(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    _, data_root, _, ctx = _setup_doctor_env(tmp_path, monkeypatch)
    (data_root / "desktop.json").write_text(
        json.dumps({"mode": "local", "auto_tray": True, "autostart": False}),
        encoding="utf-8",
    )

    rule = get_repair_rule("desktop_tray_service")

    # Headless Linux (no DISPLAY and no WAYLAND_DISPLAY) -> never warns
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    assert rule.detect(ctx) is None

    # GUI Linux with DISPLAY=":0" and missing/dead tray.pid -> warn
    monkeypatch.setenv("DISPLAY", ":0")
    chk_missing = rule.detect(ctx)
    assert isinstance(chk_missing, DoctorCheck)
    assert chk_missing.name == "desktop_tray"
    assert chk_missing.status == "warn"

    (data_root / "tray.pid").write_text("99999999", encoding="utf-8")
    chk_dead = rule.detect(ctx)
    assert isinstance(chk_dead, DoctorCheck)
    assert chk_dead.name == "desktop_tray"
    assert chk_dead.status == "warn"

    # Live PID -> None
    (data_root / "tray.pid").write_text(str(os.getpid()), encoding="utf-8")
    assert rule.detect(ctx) is None


# ---------------------------------------------------------------------------
# Spec 2: Safe macOS Tray Restart
# ---------------------------------------------------------------------------


def test_set_tray_autostart_darwin_writes_successful_exit_keepalive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform == "win32":
        pytest.skip("POSIX launchd test")

    monkeypatch.setattr(sys, "platform", "darwin")
    home_dir, _, _, _ = _setup_doctor_env(tmp_path, monkeypatch)
    _write_fake_launchctl(tmp_path, monkeypatch, loaded_labels=set())

    plist_path = set_tray_autostart(True, splitch_bin="/usr/local/bin/splitch")
    expected_plist = home_dir / "Library" / "LaunchAgents" / "com.splitch.tray.plist"
    assert plist_path == expected_plist
    assert expected_plist.is_file()

    txt = expected_plist.read_text(encoding="utf-8")
    assert "<key>KeepAlive</key><false/>" not in txt
    assert "<key>KeepAlive</key>" in txt
    assert "<key>SuccessfulExit</key><false/>" in txt
    parsed = plistlib.loads(expected_plist.read_bytes())
    assert parsed.get("KeepAlive") == {"SuccessfulExit": False}


def test_reexec_tray_darwin_uses_launchctl_kickstart_without_execv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform == "win32":
        pytest.skip("POSIX launchd test")

    monkeypatch.setattr(sys, "platform", "darwin")
    home_dir, data_root, _, _ = _setup_doctor_env(tmp_path, monkeypatch)
    log_file = _write_fake_launchctl(
        tmp_path, monkeypatch, loaded_labels={"com.splitch.tray"}
    )

    plist_path = home_dir / "Library" / "LaunchAgents" / "com.splitch.tray.plist"
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    plist_path.write_text("<plist version=\"1.0\"><dict/></plist>\n", encoding="utf-8")
    pid_file = data_root / "tray.pid"
    pid_file.write_text("12345", encoding="utf-8")

    def _forbid_execv(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("os.execv must never be called on darwin")

    def _sentinel_exit(code: int) -> None:
        raise SystemExit(code)

    spawned_procs: list[subprocess.Popen[Any]] = []
    orig_popen = subprocess.Popen

    def _capture_popen(cmd: Any, *args: Any, **kwargs: Any) -> subprocess.Popen[Any]:
        proc = orig_popen(cmd, *args, **kwargs)
        spawned_procs.append(proc)
        return proc

    monkeypatch.setattr(os, "execv", _forbid_execv)
    monkeypatch.setattr(os, "_exit", _sentinel_exit)
    monkeypatch.setattr(subprocess, "Popen", _capture_popen)

    with pytest.raises(SystemExit) as exc_info:
        _reexec_tray("https://127.0.0.1:8080")
    assert exc_info.value.code == 0

    for proc in spawned_procs:
        proc.wait(timeout=3.0)

    uid = os.getuid()
    assert not pid_file.exists()
    assert len(spawned_procs) >= 1
    assert f"kickstart -k gui/{uid}/com.splitch.tray" in log_file.read_text(encoding="utf-8")


def test_restart_active_services_darwin_kickstarts_tray_without_pid_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform == "win32":
        pytest.skip("POSIX launchd test")

    monkeypatch.setattr(sys, "platform", "darwin")
    _, data_root, _, _ = _setup_doctor_env(tmp_path, monkeypatch)
    log_file = _write_fake_launchctl(
        tmp_path, monkeypatch, loaded_labels={"com.splitch.tray"}, state="running"
    )
    # Exercise the tray fallback block if it were NOT skipped after launchd kickstart
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)

    dummy_tray = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    pid_file = data_root / "tray.pid"
    pid_file.write_text(str(dummy_tray.pid), encoding="utf-8")

    try:
        restarted = _restart_active_services()
        uid = os.getuid()
        assert "com.splitch.tray" in restarted
        assert "splitch-tray" not in restarted
        assert f"kickstart -k gui/{uid}/com.splitch.tray" in log_file.read_text(encoding="utf-8")
        assert dummy_tray.poll() is None
        assert pid_file.exists()
    finally:
        dummy_tray.terminate()
        dummy_tray.wait(timeout=3.0)


# ---------------------------------------------------------------------------
# Spec 3: `@git_diff:all` Mention Fix (`backend/router/chat_context.py`)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mention_val", ["all", "", "git-diff"])
def test_mentions_git_diff_all_variants_against_real_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mention_val: str
) -> None:
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    subprocess.run(["git", "init"], cwd=ws_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=ws_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=ws_dir, check=True)
    (ws_dir / "app.py").write_text("line1\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=ws_dir, check=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=ws_dir, check=True, capture_output=True)
    (ws_dir / "app.py").write_text("line1\nmodified_line\n", encoding="utf-8")

    diff_statuses: list[int] = []

    def _record_resp(request: httpx.Request, resp: httpx.Response) -> None:
        if request.url.path == "/workspace/git/diff":
            diff_statuses.append(resp.status_code)

    monkeypatch.setattr(agent_main, "WORKSPACE_ROOT", str(ws_dir))
    monkeypatch.setattr(agent_main, "ENABLE_TOOLS", True)
    monkeypatch.setattr(agent_main, "AGENT_TOKEN", "mention-git-diff-tok")
    monkeypatch.setattr(agent_main, "ROUTER_PUBLIC_KEY", None)
    monkeypatch.setattr(agent_main, "ALLOW_UNAUTH_TOOLS", False)
    _patch_hybrid_httpx(monkeypatch, on_agent_response=_record_resp)

    data_dir = tmp_path / "data"
    skills_dir = data_dir / "skills"
    skills_dir.mkdir(parents=True)
    store = ChatStore(data_dir / "chat.db")
    conv = store.create_conversation(ConversationCreate(title=f"Git Diff {mention_val!r}"))

    cluster = ClusterState(SplitchConfig(), data_dir=data_dir)
    cluster.agent_token = "mention-git-diff-tok"
    cluster.router_private_key = None
    cluster.nodes["node-a"] = NodeStatus(
        node_id="node-a",
        display_name="Node A",
        role="gpu",
        agent_url=_AGENT_ORIGIN,
        engine_url=_AGENT_ORIGIN,
        online=True,
        telemetry=NodeTelemetry(
            node_id=agent_main.NODE_ID,
            platform="linux",
            timestamp=time.time(),
            tools_enabled=True,
            workspace_root=str(ws_dir),
        ),
    )

    _, turn = asyncio.run(
        prepare_chat_turn(
            conv=conv,
            cluster=cluster,
            store=store,
            data_dir=data_dir,
            skills_dir=skills_dir,
            scopes_file=data_dir / "scopes.json",
            media_service=None,
            user_prompt="Review workspace diff",
            mentions=[ChatMentionRef(kind="git_diff", value=mention_val, label=mention_val or "diff")],
        )
    )

    assert diff_statuses == [200]
    sys_msg = turn.openai_msgs[0]["content"]
    assert "### Git Diff (`workspace`)" in sys_msg
    assert "+modified_line" in sys_msg


# ---------------------------------------------------------------------------
# Spec 4: Swarm Worker Tool Approval — HMAC Fallback & Node-Bound Replay
# ---------------------------------------------------------------------------


def _run_swarm_tool_case(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    exec_telemetry_node_id: str,
    use_ed25519: bool,
    t_name: str = "write_file",
    parsed_args: dict[str, Any] | None = None,
) -> tuple[bool, str, Path]:
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir(parents=True, exist_ok=True)
    target_file = ws_dir / "worker_out.txt"
    target_file.write_text("original\n", encoding="utf-8")

    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(agent_main, "WORKSPACE_ROOT", str(ws_dir))
    monkeypatch.setattr(agent_main, "ENABLE_TOOLS", True)
    monkeypatch.setattr(agent_main, "AGENT_TOKEN", "swarm-hmac-tok-1")
    monkeypatch.setattr(agent_main, "ALLOW_UNAUTH_TOOLS", False)

    cluster = ClusterState(SplitchConfig(), data_dir=data_dir)
    cluster.agent_token = "swarm-hmac-tok-1"

    if use_ed25519:
        priv_path, pub_compact = generate_ed25519_keypair(data_dir / "router_ed25519.pem")
        cluster.router_private_key = load_ed25519_private_key(str(priv_path))
        monkeypatch.setattr(agent_main, "ROUTER_PUBLIC_KEY", load_ed25519_public_key(pub_compact))
    else:
        cluster.router_private_key = None
        monkeypatch.setattr(agent_main, "ROUTER_PUBLIC_KEY", None)

    cluster.nodes["node-exec"] = NodeStatus(
        node_id="node-exec",
        display_name="Exec Node",
        role="gpu",
        agent_url=_AGENT_ORIGIN,
        engine_url=_AGENT_ORIGIN,
        online=True,
        telemetry=NodeTelemetry(
            node_id=exec_telemetry_node_id,
            platform="linux",
            timestamp=time.time(),
            tools_enabled=True,
            workspace_root=str(ws_dir),
        ),
    )

    store = ChatStore(data_dir / "chat.db")
    conv = ConversationSummary(
        id="conv-swarm-auth",
        title="Swarm Auth Test",
        created_at=1.0,
        updated_at=1.0,
        swarm_enabled=True,
        tools_enabled=True,
        exec_node="node-exec",
    )
    agent = SwarmAgentRecord(
        id="ag-worker-1",
        run_id="run-1",
        conversation_id=conv.id,
        role="Coder",
        task="Write worker output",
        readonly=False,
        node_id="node-exec",
        created_at=1.0,
        updated_at=1.0,
    )
    args = parsed_args or {"path": "worker_out.txt", "content": "updated-by-swarm\n"}

    async def _exec() -> tuple[bool, str]:
        cluster._proxy_client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=agent_main.app),
            timeout=30.0,
        )
        try:
            mgr = SwarmManager(
                cluster=cluster,
                store=store,
                pending_approvals={},
                approval_checker=lambda *a, **kw: False,
                adjust_reasoning_fn=lambda *a, **kw: None,
                mcp_caller=lambda *a, **kw: None,
            )
            ok, out, _ = await mgr._execute_worker_tool(
                agent=agent,
                conv=conv,
                t_name=t_name,
                parsed_args=args,
                mcp_map={},
            )
            return ok, out
        finally:
            await cluster._proxy_client.aclose()
            cluster._proxy_client = None

    ok, out = asyncio.run(_exec())
    return ok, out, target_file


def test_swarm_worker_tool_hmac_fallback_matching_and_mismatched_node(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ok_match, out_match, f_match = _run_swarm_tool_case(
        tmp_path / "match_write",
        monkeypatch,
        exec_telemetry_node_id=agent_main.NODE_ID,
        use_ed25519=False,
        t_name="write_file",
        parsed_args={"path": "worker_out.txt", "content": "updated-by-swarm\n"},
    )
    assert ok_match is True, out_match
    assert f_match.read_text(encoding="utf-8") == "updated-by-swarm\n"

    ok_edit, out_edit, f_edit = _run_swarm_tool_case(
        tmp_path / "match_edit",
        monkeypatch,
        exec_telemetry_node_id=agent_main.NODE_ID,
        use_ed25519=False,
        t_name="edit_file",
        parsed_args={"path": "worker_out.txt", "target": "original", "replacement": "edited-by-swarm"},
    )
    assert ok_edit is True, out_edit
    assert f_edit.read_text(encoding="utf-8") == "edited-by-swarm\n"

    ok_mismatch, out_mismatch, f_mismatch = _run_swarm_tool_case(
        tmp_path / "mismatch",
        monkeypatch,
        exec_telemetry_node_id="other-node-id",
        use_ed25519=False,
    )
    assert ok_mismatch is False
    assert "403" in out_mismatch
    assert f_mismatch.read_text(encoding="utf-8") == "original\n"


def test_swarm_worker_tool_ed25519_matching_and_mismatched_node(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ok_match, out_match, f_match = _run_swarm_tool_case(
        tmp_path / "ed_match",
        monkeypatch,
        exec_telemetry_node_id=agent_main.NODE_ID,
        use_ed25519=True,
    )
    assert ok_match is True, out_match
    assert f_match.read_text(encoding="utf-8") == "updated-by-swarm\n"

    ok_mismatch, out_mismatch, f_mismatch = _run_swarm_tool_case(
        tmp_path / "ed_mismatch",
        monkeypatch,
        exec_telemetry_node_id="other-node-id",
        use_ed25519=True,
    )
    assert ok_mismatch is False
    assert "403" in out_mismatch
    assert f_mismatch.read_text(encoding="utf-8") == "original\n"
