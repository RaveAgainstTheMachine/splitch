"""Spec-first independent acceptance tests for the Splitch Settings Overhaul (v0.91.0).

Covers:
1. Shared system ops (`backend/shared/system_ops.py`) and agent routes
   (`backend/agent/system_ops_routes.py`) mounted on real `backend.agent.main:app`.
2. Updated Pydantic schemas in `backend/shared/models/platform.py`.
3. Router system ops (`backend/router/system_ops_api.py`) including backward compatibility,
   local router scope, real loopback agent proxying via `uvicorn`, auth forwarding via
   `internal_auth_headers_getter`, error handling (400/422/403/404/502/503), and
   `GET /api/system/posture`.
4. Router settings (`backend/router/settings_api.py`) health hysteresis thresholds and
   router host/platform metadata persistence & restart restoration.
"""

from __future__ import annotations

import json
import shutil
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
from pydantic import ValidationError

from backend.agent import main as agent_mod
from backend.router.config import NodeConfig, SplitchConfig
from backend.router.settings_api import apply_persisted_settings, build_settings_router
from backend.router.system_ops_api import build_system_ops_router
from backend.router.telemetry import ClusterState
from backend.shared.models.platform import (
    ClusterPostureResponse,
    RuntimeSettings,
    RuntimeSettingsPatch,
    SandboxPosture,
    ServiceRestartResponse,
    SystemLogResponse,
    SystemServicesResponse,
)

AGENT_TEST_TOKEN = "settings-overhaul-agent-tok-98765"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextmanager
def _running_agent_uvicorn(
    *,
    node_id: str,
    agent_token: str,
    workspace_root: Path,
    enable_tools: bool = True,
) -> Iterator[str]:
    """Run the real `backend.agent.main:app` on a loopback uvicorn port with Bearer auth."""
    old_pub = agent_mod.ROUTER_PUBLIC_KEY
    old_tok = agent_mod.AGENT_TOKEN
    old_nid = agent_mod.NODE_ID
    old_ws = agent_mod.WORKSPACE_ROOT
    old_tools = agent_mod.ENABLE_TOOLS

    agent_mod.ROUTER_PUBLIC_KEY = None
    agent_mod.AGENT_TOKEN = agent_token
    agent_mod.NODE_ID = node_id
    agent_mod.WORKSPACE_ROOT = str(workspace_root)
    agent_mod.ENABLE_TOOLS = enable_tools

    port = _free_port()
    config = uvicorn.Config(
        agent_mod.app,
        host="127.0.0.1",
        port=port,
        log_level="error",
        lifespan="off",
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, name="agent-settings-uvicorn", daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{port}"

    deadline = time.monotonic() + 5.0
    ready = False
    while time.monotonic() < deadline:
        try:
            r = httpx.get(f"{url}/health", timeout=0.5)
            if r.status_code == 200:
                ready = True
                break
        except httpx.HTTPError:
            time.sleep(0.05)
    if not ready:
        server.should_exit = True
        thread.join(timeout=3.0)
        raise RuntimeError(f"Agent uvicorn failed to start on {url}")

    try:
        yield url
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
        agent_mod.ROUTER_PUBLIC_KEY = old_pub
        agent_mod.AGENT_TOKEN = old_tok
        agent_mod.NODE_ID = old_nid
        agent_mod.WORKSPACE_ROOT = old_ws
        agent_mod.ENABLE_TOOLS = old_tools


def _write_agent_log_with_secrets(data_root: Path) -> list[str]:
    secrets = [
        "sk-agent-secret-11223344",
        "spj_agentjoin998877",
        "api-key-val-5566",
        "agent-tok-val-7788",
    ]
    log_dir = data_root / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    lines = [
        "2026-12-31 INFO splitch-agent booted",
        f"2026-12-31 DEBUG Authorization: Bearer {secrets[0]}",
        f"2026-12-31 DEBUG join={secrets[1]}",
        f"2026-12-31 DEBUG SPLITCH_API_KEY={secrets[2]}",
        f"2026-12-31 DEBUG SPLITCH_AGENT_TOKEN={secrets[3]}",
    ]
    (log_dir / "agent.log").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return secrets


def _make_cluster(tmp_path: Path, nodes: list[NodeConfig]) -> ClusterState:
    data_dir = tmp_path / "router_data"
    data_dir.mkdir(parents=True, exist_ok=True)
    cfg = SplitchConfig(nodes=nodes)
    cluster = ClusterState(cfg, data_dir=data_dir)
    cluster.agent_token = ""
    cluster.router_private_key = None
    return cluster


def _make_router_client(
    *,
    allow_update: bool = True,
    cluster: ClusterState | None = None,
    header_getter: Any = None,
) -> tuple[TestClient, list[Request]]:
    calls: list[Request] = []

    def _guard(request: Request) -> None:
        calls.append(request)
        if not allow_update:
            raise HTTPException(status_code=403, detail="UI updates are disabled")

    app = FastAPI()
    if cluster is None and header_getter is None:
        app.include_router(build_system_ops_router(_guard))
    else:
        app.include_router(
            build_system_ops_router(
                _guard,
                cluster=cluster,
                internal_auth_headers_getter=header_getter,
            )
        )
    return TestClient(app), calls


# ── 1. Pydantic Model Contracts ──────────────────────────────────────────────


def test_platform_models_defaults_and_validation() -> None:
    """New fields and schemas on backend.shared.models.platform satisfy spec."""
    log_resp = SystemLogResponse(target="agent", path="/tmp/agent.log", exists=False)
    assert log_resp.host_label == ""
    assert log_resp.node_id is None
    assert log_resp.scope == "router"

    log_node = SystemLogResponse(
        target="agent",
        path="/tmp/agent.log",
        exists=True,
        host_label="worker-1",
        node_id="gpu-1",
        scope="node",
    )
    assert log_node.scope == "node"
    assert log_node.node_id == "gpu-1"

    svc_resp = SystemServicesResponse(platform="linux", manager="systemd")
    assert svc_resp.host_label == ""
    assert svc_resp.node_id is None
    assert svc_resp.scope == "router"

    posture = SandboxPosture(node_id="gpu-1")
    assert posture.host_label == ""
    assert posture.platform == ""
    assert posture.tools_enabled is False
    assert posture.workspace_root == ""
    assert posture.sandbox_backend == "none"
    assert posture.sandbox_available is False
    assert posture.acl_configured is False
    assert posture.acl_default == "exec"
    assert posture.acl_rule_count == 0
    assert posture.online is True
    assert posture.error is None

    with pytest.raises(ValidationError):
        SandboxPosture(node_id="gpu-1", sandbox_backend="docker")  # type: ignore[arg-type]

    cluster_posture = ClusterPostureResponse()
    assert cluster_posture.nodes == []

    rt = RuntimeSettings()
    assert rt.health_offline_threshold == 3
    assert rt.health_online_threshold == 2
    assert rt.router_host_label == ""
    assert rt.router_platform == ""

    assert RuntimeSettingsPatch(health_offline_threshold=1, health_online_threshold=1)
    assert RuntimeSettingsPatch(health_offline_threshold=20, health_online_threshold=10)
    for bad_off in (0, 21):
        with pytest.raises(ValidationError):
            RuntimeSettingsPatch(health_offline_threshold=bad_off)
    for bad_on in (0, 11):
        with pytest.raises(ValidationError):
            RuntimeSettingsPatch(health_online_threshold=bad_on)


# ── 2. Shared System Ops Exports & Behavior ──────────────────────────────────


def test_shared_system_ops_exports_and_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """backend.shared.system_ops exports all specified helpers and redacts secrets."""
    from backend.shared import system_ops

    for attr in (
        "LogTarget",
        "ServiceTarget",
        "redact_log_line",
        "_read_logs_sync",
        "_query_services_sync",
        "_restart_service_sync",
        "collect_sandbox_posture_sync",
    ):
        assert hasattr(system_ops, attr), f"Missing export: {attr}"

    sample = (
        "INFO Authorization: Bearer sk-1234567890abcdef "
        "spj_token998877 SPLITCH_API_KEY=alpha SPLITCH_AGENT_TOKEN=beta"
    )
    cleaned = system_ops.redact_log_line(sample)
    for secret in ("sk-1234567890abcdef", "spj_token998877", "alpha", "beta"):
        assert secret not in cleaned

    benign = "INFO healthy latency=4ms"
    assert system_ops.redact_log_line(benign) == benign

    acl_json = json.dumps({"default": "read-only", "rules": {"docs": "read-only", "src": "exec"}})
    monkeypatch.setenv("SPLITCH_WORKSPACE_ACL", acl_json)
    posture = SandboxPosture.model_validate(
        system_ops.collect_sandbox_posture_sync(
            node_id="n1",
            tools_enabled=True,
            workspace_root=str(tmp_path),
        )
        if "node_id" in system_ops.collect_sandbox_posture_sync.__code__.co_varnames
        else system_ops.collect_sandbox_posture_sync()
    )
    assert posture.sandbox_backend in ("bwrap", "seatbelt", "appcontainer", "none")
    assert isinstance(posture.sandbox_available, bool)
    assert posture.acl_configured is True
    assert posture.acl_default == "read-only"
    assert posture.acl_rule_count == 2


# ── 3. Agent `/system/*` Routes & Auth Enforcement ───────────────────────────


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/system/services"),
        ("GET", "/system/logs?target=agent&tail=20"),
        ("POST", "/system/services/agent/restart"),
        ("GET", "/system/posture"),
    ],
)
def test_agent_system_routes_require_auth(
    method: str, path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """All agent /system/* routes return 401 when AGENT_TOKEN is set and auth is missing/wrong."""
    monkeypatch.setattr(agent_mod, "AGENT_TOKEN", AGENT_TEST_TOKEN)
    monkeypatch.setattr(agent_mod, "ROUTER_PUBLIC_KEY", None)
    client = TestClient(agent_mod.app)

    r_none = client.request(method, path)
    assert r_none.status_code == 401

    r_bad = client.request(method, path, headers={"Authorization": "Bearer wrong-token"})
    assert r_bad.status_code == 401


def test_agent_system_services_logs_restart_and_posture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Agent /system/* endpoints return node-scoped redacted data and block target=router."""
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv(
        "SPLITCH_WORKSPACE_ACL",
        json.dumps({"default": "read-only", "rules": {"docs": "read-only"}}),
    )
    monkeypatch.setattr(agent_mod, "AGENT_TOKEN", AGENT_TEST_TOKEN)
    monkeypatch.setattr(agent_mod, "ROUTER_PUBLIC_KEY", None)
    monkeypatch.setattr(agent_mod, "NODE_ID", "worker-alpha")
    monkeypatch.setattr(agent_mod, "ENABLE_TOOLS", True)
    monkeypatch.setattr(agent_mod, "WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(
        shutil, "which", lambda name: "/usr/bin/systemctl" if name == "systemctl" else None
    )

    executed: list[list[str]] = []

    def _fake_run(cmd: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        parts = [str(x) for x in cmd] if isinstance(cmd, (list, tuple)) else [str(cmd)]
        executed.append(parts)
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="active\n", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    secrets = _write_agent_log_with_secrets(tmp_path)
    headers = {"Authorization": f"Bearer {AGENT_TEST_TOKEN}"}
    client = TestClient(agent_mod.app)

    # Services: node scope, lists agent & llama, never router
    r_svc = client.get("/system/services", headers=headers)
    assert r_svc.status_code == 200
    svc_payload = SystemServicesResponse.model_validate(r_svc.json())
    assert svc_payload.scope == "node"
    assert svc_payload.host_label
    targets = {item.target for item in svc_payload.services}
    assert "agent" in targets
    assert "llama" in targets
    assert "router" not in targets

    # Logs: redacted on the agent before HTTP response
    r_log = client.get("/system/logs", params={"target": "agent", "tail": 200}, headers=headers)
    assert r_log.status_code == 200
    log_payload = SystemLogResponse.model_validate(r_log.json())
    assert log_payload.scope == "node"
    assert log_payload.redacted is True
    assert log_payload.exists is True
    for secret in secrets:
        assert secret not in r_log.text

    # target=router is rejected on node agent
    r_bad_log = client.get("/system/logs", params={"target": "router"}, headers=headers)
    assert r_bad_log.status_code in (400, 422)

    # Restart valid targets works; target=router is rejected
    r_rst = client.post("/system/services/agent/restart", headers=headers)
    assert r_rst.status_code == 200
    rst_payload = ServiceRestartResponse.model_validate(r_rst.json())
    assert rst_payload.ok is True
    assert rst_payload.target == "agent"
    assert any("systemctl" in " ".join(c) for c in executed)

    r_rst_llama = client.post("/system/services/llama/restart", headers=headers)
    assert r_rst_llama.status_code == 200

    r_rst_router = client.post("/system/services/router/restart", headers=headers)
    assert r_rst_router.status_code in (400, 422)

    # Posture endpoint
    r_pos = client.get("/system/posture", headers=headers)
    assert r_pos.status_code == 200
    pos = SandboxPosture.model_validate(r_pos.json())
    assert pos.node_id == "worker-alpha"
    assert pos.host_label
    assert pos.platform
    assert pos.tools_enabled is True
    assert pos.workspace_root == str(tmp_path)
    assert pos.sandbox_backend in ("bwrap", "seatbelt", "appcontainer", "none")
    assert isinstance(pos.sandbox_available, bool)
    assert pos.acl_configured is True
    assert pos.acl_default == "read-only"
    assert pos.acl_rule_count == 1


# ── 4. Router System Ops (Local, Real Loopback Proxy, Posture) ───────────────


@pytest.mark.parametrize("node_param", [None, "", "__router__"])
def test_router_system_ops_local_scope_and_backward_compat(
    node_param: str | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """1-arg build_system_ops_router stays compatible and returns router scope metadata."""
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))
    monkeypatch.setattr(shutil, "which", lambda _name: None)

    client, _ = _make_router_client()
    params: dict[str, str] = {"target": "router", "tail": "10"}
    svc_params: dict[str, str] = {}
    if node_param is not None:
        params["node_id"] = node_param
        svc_params["node_id"] = node_param

    r_log = client.get("/api/system/logs", params=params)
    assert r_log.status_code == 200
    log_payload = SystemLogResponse.model_validate(r_log.json())
    assert log_payload.scope == "router"
    assert log_payload.node_id is None
    assert log_payload.host_label

    r_svc = client.get("/api/system/services", params=svc_params)
    assert r_svc.status_code == 200
    svc_payload = SystemServicesResponse.model_validate(r_svc.json())
    assert svc_payload.scope == "router"
    assert svc_payload.node_id is None
    assert svc_payload.host_label


def test_router_proxies_to_real_agent_and_aggregates_posture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Router proxies logs/services/restart/posture to real backend.agent.main:app on loopback."""
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))
    monkeypatch.setenv(
        "SPLITCH_WORKSPACE_ACL",
        json.dumps({"default": "read-only", "rules": {"notes": "read-only"}}),
    )
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(
        shutil, "which", lambda name: "/usr/bin/systemctl" if name == "systemctl" else None
    )

    executed: list[list[str]] = []

    def _fake_run(cmd: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        parts = [str(x) for x in cmd] if isinstance(cmd, (list, tuple)) else [str(cmd)]
        executed.append(parts)
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="active\n", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)

    secrets = _write_agent_log_with_secrets(tmp_path)
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir(parents=True, exist_ok=True)
    dead_port = _free_port()

    with _running_agent_uvicorn(
        node_id="gpu-worker",
        agent_token=AGENT_TEST_TOKEN,
        workspace_root=ws_dir,
        enable_tools=True,
    ) as agent_url:
        nodes_cfg = [
            NodeConfig(
                id="gpu-worker",
                display_name="GPU Worker",
                agent_url=agent_url,
                engine_url=f"http://127.0.0.1:{dead_port}",
            ),
            NodeConfig(
                id="dead-worker",
                display_name="Dead Worker",
                agent_url=f"http://127.0.0.1:{dead_port}",
                engine_url=f"http://127.0.0.1:{dead_port}",
            ),
            NodeConfig(
                id="offline-worker",
                display_name="Offline Worker",
                agent_url=f"http://127.0.0.1:{dead_port}",
                engine_url=f"http://127.0.0.1:{dead_port}",
            ),
        ]
        cluster = _make_cluster(tmp_path, nodes_cfg)
        cluster.nodes["gpu-worker"].online = True
        cluster.nodes["dead-worker"].online = True
        cluster.nodes["offline-worker"].online = False

        header_calls: list[str | None] = []

        def _header_getter(node_id: str | None = None) -> dict[str, str]:
            header_calls.append(node_id)
            return {"Authorization": f"Bearer {AGENT_TEST_TOKEN}"}

        client, calls = _make_router_client(
            allow_update=True,
            cluster=cluster,
            header_getter=_header_getter,
        )

        # Remote logs
        r_log = client.get(
            "/api/system/logs",
            params={"target": "agent", "tail": 50, "node_id": "gpu-worker"},
        )
        assert r_log.status_code == 200
        log_payload = SystemLogResponse.model_validate(r_log.json())
        assert log_payload.scope == "node"
        assert log_payload.node_id == "gpu-worker"
        assert log_payload.host_label
        assert log_payload.redacted is True
        for secret in secrets:
            assert secret not in r_log.text
        assert "gpu-worker" in header_calls

        # Remote services
        r_svc = client.get("/api/system/services", params={"node_id": "gpu-worker"})
        assert r_svc.status_code == 200
        svc_payload = SystemServicesResponse.model_validate(r_svc.json())
        assert svc_payload.scope == "node"
        assert svc_payload.node_id == "gpu-worker"
        assert svc_payload.host_label
        assert "router" not in {s.target for s in svc_payload.services}

        # Remote restart (allowed)
        r_rst = client.post(
            "/api/system/services/agent/restart", params={"node_id": "gpu-worker"}
        )
        assert r_rst.status_code == 200
        assert len(calls) == 1
        rst_payload = ServiceRestartResponse.model_validate(r_rst.json())
        assert rst_payload.ok is True
        assert rst_payload.target == "agent"

        # Remote invalid targets
        r_bad_log = client.get(
            "/api/system/logs", params={"target": "router", "node_id": "gpu-worker"}
        )
        assert r_bad_log.status_code in (400, 422)
        r_bad_rst = client.post(
            "/api/system/services/router/restart", params={"node_id": "gpu-worker"}
        )
        assert r_bad_rst.status_code in (400, 422)

        # Remote restart denied by guard (even for remote node_id)
        executed.clear()
        denied_client, denied_calls = _make_router_client(
            allow_update=False,
            cluster=cluster,
            header_getter=_header_getter,
        )
        r_deny = denied_client.post(
            "/api/system/services/agent/restart", params={"node_id": "gpu-worker"}
        )
        assert r_deny.status_code == 403
        assert len(denied_calls) == 1
        assert executed == []

        # Unknown node_id -> 404
        assert (
            client.get(
                "/api/system/logs", params={"target": "agent", "node_id": "missing-node"}
            ).status_code
            == 404
        )
        assert client.get("/api/system/services", params={"node_id": "missing-node"}).status_code == 404
        assert (
            client.post(
                "/api/system/services/agent/restart", params={"node_id": "missing-node"}
            ).status_code
            == 404
        )

        # Unreachable node -> 502 or 503
        assert (
            client.get(
                "/api/system/logs", params={"target": "agent", "node_id": "dead-worker"}
            ).status_code
            in (502, 503)
        )
        assert client.get("/api/system/services", params={"node_id": "dead-worker"}).status_code in (
            502,
            503,
        )

        # Cluster posture: online real node succeeds; offline/unreachable nodes degrade cleanly
        r_pos = client.get("/api/system/posture")
        assert r_pos.status_code == 200
        cluster_pos = ClusterPostureResponse.model_validate(r_pos.json())
        by_id = {n.node_id: n for n in cluster_pos.nodes}
        assert set(by_id) >= {"gpu-worker", "dead-worker", "offline-worker"}

        online_pos = by_id["gpu-worker"]
        assert online_pos.online is True
        assert online_pos.host_label
        assert online_pos.tools_enabled is True
        assert online_pos.workspace_root == str(ws_dir)
        assert online_pos.acl_configured is True
        assert online_pos.acl_default == "read-only"
        assert online_pos.acl_rule_count == 1

        assert by_id["offline-worker"].online is False
        assert by_id["dead-worker"].online is False
        assert by_id["dead-worker"].error


# ── 5. Router Settings Health Hysteresis & Metadata ──────────────────────────


def test_settings_health_thresholds_and_router_host_metadata(tmp_path: Path) -> None:
    """GET/PATCH /api/settings expose host metadata and validate/persist health thresholds."""
    data_dir = tmp_path / "settings_data"
    cfg = SplitchConfig()
    cluster = ClusterState(cfg, data_dir=data_dir)
    app = FastAPI()
    app.include_router(build_settings_router(cluster, data_dir, api_key_getter=lambda: ""))
    client = TestClient(app)

    r_get = client.get("/api/settings")
    assert r_get.status_code == 200
    initial = RuntimeSettings.model_validate(r_get.json())
    assert initial.health_offline_threshold == 3
    assert initial.health_online_threshold == 2
    assert initial.router_host_label
    assert initial.router_platform

    # Validation bounds
    assert client.patch("/api/settings", json={"health_offline_threshold": 0}).status_code == 422
    assert client.patch("/api/settings", json={"health_offline_threshold": 21}).status_code == 422
    assert client.patch("/api/settings", json={"health_online_threshold": 0}).status_code == 422
    assert client.patch("/api/settings", json={"health_online_threshold": 11}).status_code == 422

    # Valid update mutates live config and persists to settings.json
    r_patch = client.patch(
        "/api/settings",
        json={"health_offline_threshold": 7, "health_online_threshold": 4},
    )
    assert r_patch.status_code == 200
    updated = RuntimeSettings.model_validate(r_patch.json())
    assert updated.health_offline_threshold == 7
    assert updated.health_online_threshold == 4
    assert cluster.config.router.health_offline_threshold == 7
    assert cluster.config.router.health_online_threshold == 4

    persisted = json.loads((data_dir / "settings.json").read_text(encoding="utf-8"))
    assert persisted["health_offline_threshold"] == 7
    assert persisted["health_online_threshold"] == 4

    # Restart restoration via apply_persisted_settings
    fresh_cluster = ClusterState(SplitchConfig(), data_dir=data_dir)
    assert fresh_cluster.config.router.health_offline_threshold == 3
    assert fresh_cluster.config.router.health_online_threshold == 2
    apply_persisted_settings(fresh_cluster, data_dir)
    assert fresh_cluster.config.router.health_offline_threshold == 7
    assert fresh_cluster.config.router.health_online_threshold == 4
