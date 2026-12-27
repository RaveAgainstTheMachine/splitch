"""Independent spec-first acceptance & adversarial tests for Splitch v0.83.0 seamless lifecycle."""

from __future__ import annotations

import inspect
import json
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from backend.router import app as router_mod
from backend.router.auth import ensure_router_api_key
from backend.shared.cluster_join import finalize_worker_join
from backend.shared.updater import reconcile_os_services


def _flag_value(argv: list[str], flag: str) -> str | None:
    for idx, item in enumerate(argv):
        if item == flag and idx + 1 < len(argv):
            return argv[idx + 1]
        if item.startswith(f"{flag}="):
            return item.split("=", 1)[1]
    return None


def _stub_os_service_commands(
    monkeypatch: pytest.MonkeyPatch,
) -> list[list[str]]:
    """Intercept external systemctl/launchctl/schtasks calls without touching host services."""
    calls: list[list[str]] = []

    def _fake_which(name: str) -> str | None:
        if name in {"systemctl", "launchctl", "schtasks"}:
            return f"/usr/bin/{name}"
        return None

    def _fake_run(cmd: list[str], *args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append([str(c) for c in cmd])
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(shutil, "which", _fake_which)
    monkeypatch.setattr(subprocess, "run", _fake_run)
    return calls


# ---------------------------------------------------------------------------
# 1. backend/shared/cluster_join.py :: finalize_worker_join()
# ---------------------------------------------------------------------------


def test_finalize_worker_join_signature_and_defaults() -> None:
    sig = inspect.signature(finalize_worker_join)
    expected_defaults: dict[str, Any] = {
        "role": "gpu",
        "agent_port": 8090,
        "engine_port": 8081,
        "router_pub_key": "",
        "data_root": None,
        "purge_router_data": False,
        "restart_tray": False,
    }
    assert "router_url" in sig.parameters
    assert "node_id" in sig.parameters
    for name, default_val in expected_defaults.items():
        assert name in sig.parameters
        assert sig.parameters[name].default == default_val
        assert type(sig.parameters[name].default) is type(default_val)


def test_finalize_worker_join_rewrites_configs_archives_state_and_preserves_models(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))
    cmd_calls = _stub_os_service_commands(monkeypatch)

    # Seed Linux user systemd router unit so _stop_and_disable_local_router has work to report.
    unit_dir = Path.home() / ".config" / "systemd" / "user"
    unit_dir.mkdir(parents=True, exist_ok=True)
    (unit_dir / "splitch-router.service").write_text(
        "[Unit]\nDescription=Splitch Router\n[Service]\nExecStart=/usr/bin/python3 -m backend.router.app\n",
        encoding="utf-8",
    )

    data_dir = tmp_path / "data"
    models_dir = tmp_path / "models"
    data_dir.mkdir(parents=True, exist_ok=True)
    models_dir.mkdir(parents=True, exist_ok=True)

    (data_dir / "chats.db").write_bytes(b"SQLite format 3\x00chats")
    (data_dir / "aliases.json").write_text('{"fast": {"model": "demo"}}', encoding="utf-8")
    (tmp_path / ".splitch_state.json").write_text('{"gaming_mode": false}', encoding="utf-8")
    model_sentinel = b"GGUF-WEIGHTS-MUST-SURVIVE"
    (models_dir / "demo.gguf").write_bytes(model_sentinel)

    (tmp_path / "desktop.json").write_text(
        json.dumps(
            {
                "mode": "local",
                "router_url": "http://127.0.0.1:8080",
                "theme": "obsidian",
                "sidebar_collapsed": True,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    (tmp_path / "agent_launch.json").write_text(
        json.dumps(
            {
                "argv": [
                    sys.executable,
                    "-m",
                    "backend.agent.main",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    "8090",
                    "--role",
                    "cpu",
                    "--id",
                    "desktop-s85b8ho",
                ],
                "env": {
                    "SPLITCH_NODE_ID": "desktop-s85b8ho",
                    "SPLITCH_NODE_ROLE": "cpu",
                    "SPLITCH_ROUTER_PUBLIC_KEY": "ed25519:STALE_OLD_KEY",
                    "CUSTOM_VAR": "preserve-me",
                },
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    (tmp_path / "install_meta.json").write_text(
        json.dumps(
            {"install_mode": "source", "agent_only": False, "branch": "main"},
            indent=2,
        ),
        encoding="utf-8",
    )

    pub_key = "ed25519:CLUSTER_HUB_PUBKEY_V083"
    result = finalize_worker_join(
        "https://hub.example.internal:8443/",
        node_id="gpu-worker-42",
        role="gpu",
        agent_port=8190,
        engine_port=8081,
        router_pub_key=pub_key,
        data_root=tmp_path,
        purge_router_data=False,
        restart_tray=False,
    )

    for required_key in ("stopped_services", "archived_path", "handled_files", "desktop_updated"):
        assert required_key in result

    assert result["desktop_updated"] is True
    assert isinstance(result["stopped_services"], list)
    assert result["archived_path"] is not None
    archive_dir = Path(result["archived_path"])
    assert archive_dir.is_dir()
    assert "chats.db" in result["handled_files"]
    assert (archive_dir / "chats.db").is_file()
    assert not (data_dir / "chats.db").exists()
    assert (models_dir / "demo.gguf").read_bytes() == model_sentinel

    # Local router service stop/disable invoked cleanly.
    assert any("systemctl" in cmd[0] and "splitch-router.service" in cmd for cmd in cmd_calls)

    # desktop.json flipped to remote with trailing slash stripped & theme preserved.
    desk = json.loads((tmp_path / "desktop.json").read_text(encoding="utf-8"))
    assert desk["mode"] == "remote"
    assert desk["router_url"] == "https://hub.example.internal:8443"
    assert desk["theme"] == "obsidian"
    assert desk["sidebar_collapsed"] is True

    # agent_launch.json flags & env updated, stale values gone.
    launch = json.loads((tmp_path / "agent_launch.json").read_text(encoding="utf-8"))
    argv = [str(x) for x in launch["argv"]]
    assert _flag_value(argv, "--host") == "0.0.0.0"
    assert _flag_value(argv, "--port") == "8190"
    assert _flag_value(argv, "--role") == "gpu"
    assert _flag_value(argv, "--id") == "gpu-worker-42"
    assert "desktop-s85b8ho" not in argv
    assert "127.0.0.1" not in argv

    env = launch["env"]
    assert env["SPLITCH_NODE_ID"] == "gpu-worker-42"
    assert env["SPLITCH_NODE_ROLE"] == "gpu"
    assert env["SPLITCH_ROUTER_PUBLIC_KEY"] == pub_key
    assert env["CUSTOM_VAR"] == "preserve-me"

    # install_meta.json updated while preserving existing metadata.
    meta = json.loads((tmp_path / "install_meta.json").read_text(encoding="utf-8"))
    assert meta["agent_only"] is True
    assert meta["joined_router_url"] == "https://hub.example.internal:8443"
    assert meta["node_id"] == "gpu-worker-42"
    assert meta["router_public_key"] == pub_key
    assert meta["install_mode"] == "source"


def test_finalize_worker_join_purge_mode_and_empty_pubkey(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))
    _stub_os_service_commands(monkeypatch)

    data_dir = tmp_path / "data"
    models_dir = tmp_path / "models"
    data_dir.mkdir(parents=True, exist_ok=True)
    models_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "chats.db").write_bytes(b"SQLite format 3\x00purge")
    (data_dir / "aliases.json").write_text("{}", encoding="utf-8")
    (models_dir / "keep.gguf").write_bytes(b"KEEP-GGUF")

    (tmp_path / "desktop.json").write_text(
        json.dumps({"mode": "local", "router_url": "http://localhost:8080"}),
        encoding="utf-8",
    )
    (tmp_path / "agent_launch.json").write_text(
        json.dumps(
            {
                "argv": [sys.executable, "-m", "backend.agent.main"],
                "env": {"KEEP": "1"},
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "install_meta.json").write_text(
        json.dumps({"agent_only": False}),
        encoding="utf-8",
    )

    result = finalize_worker_join(
        "http://10.0.0.5:8080/",
        node_id="cpu-worker-2",
        role="cpu",
        agent_port=8095,
        router_pub_key="",
        data_root=tmp_path,
        purge_router_data=True,
        restart_tray=False,
    )

    assert result["desktop_updated"] is True
    assert result["archived_path"] is None
    assert "chats.db" in result["handled_files"]
    assert not (data_dir / "chats.db").exists()
    assert not (tmp_path / "archive").exists()
    assert (models_dir / "keep.gguf").read_bytes() == b"KEEP-GGUF"

    launch = json.loads((tmp_path / "agent_launch.json").read_text(encoding="utf-8"))
    argv = [str(x) for x in launch["argv"]]
    assert _flag_value(argv, "--host") == "0.0.0.0"
    assert _flag_value(argv, "--port") == "8095"
    assert _flag_value(argv, "--role") == "cpu"
    assert _flag_value(argv, "--id") == "cpu-worker-2"
    assert launch["env"]["SPLITCH_NODE_ID"] == "cpu-worker-2"
    assert launch["env"]["SPLITCH_NODE_ROLE"] == "cpu"
    assert launch["env"]["KEEP"] == "1"

    meta = json.loads((tmp_path / "install_meta.json").read_text(encoding="utf-8"))
    assert meta["agent_only"] is True
    assert meta["joined_router_url"] == "http://10.0.0.5:8080"
    assert meta["node_id"] == "cpu-worker-2"


# ---------------------------------------------------------------------------
# 2. backend/shared/updater.py :: reconcile_os_services()
# ---------------------------------------------------------------------------


def test_reconcile_os_services_repairs_worker_configs_and_is_idempotent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))
    _stub_os_service_commands(monkeypatch)

    (tmp_path / "install_meta.json").write_text(
        json.dumps(
            {
                "agent_only": True,
                "joined_router_url": "https://cluster-hub.internal:8443",
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "desktop.json").write_text(
        json.dumps(
            {
                "mode": "local",
                "router_url": "http://127.0.0.1:8080",
                "theme": "dark",
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "agent_launch.json").write_text(
        json.dumps(
            {
                "argv": [
                    sys.executable,
                    "-m",
                    "backend.agent.main",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    "8090",
                ],
                "env": {},
            }
        ),
        encoding="utf-8",
    )

    changes = reconcile_os_services(data_root=tmp_path)
    assert any("desktop.json" in msg for msg in changes), changes
    assert any("agent_launch.json" in msg for msg in changes), changes

    desk = json.loads((tmp_path / "desktop.json").read_text(encoding="utf-8"))
    assert desk["mode"] == "remote"
    assert desk["router_url"] == "https://cluster-hub.internal:8443"
    assert desk["theme"] == "dark"

    launch = json.loads((tmp_path / "agent_launch.json").read_text(encoding="utf-8"))
    argv = [str(x) for x in launch["argv"]]
    assert _flag_value(argv, "--host") == "0.0.0.0"
    assert "127.0.0.1" not in argv

    # Idempotent on second call.
    assert reconcile_os_services(data_root=tmp_path) == []

    # Adversarial case: mode="remote" with localhost URL, and --host flag omitted completely.
    (tmp_path / "desktop.json").write_text(
        json.dumps({"mode": "remote", "router_url": "http://localhost:8080"}),
        encoding="utf-8",
    )
    (tmp_path / "agent_launch.json").write_text(
        json.dumps({"argv": [sys.executable, "-m", "backend.agent.main", "--port", "8090"]}),
        encoding="utf-8",
    )
    changes_adv = reconcile_os_services(data_root=tmp_path)
    assert any("desktop.json" in msg for msg in changes_adv), changes_adv
    assert any("agent_launch.json" in msg for msg in changes_adv), changes_adv

    desk2 = json.loads((tmp_path / "desktop.json").read_text(encoding="utf-8"))
    assert desk2["mode"] == "remote"
    assert desk2["router_url"] == "https://cluster-hub.internal:8443"
    launch2 = json.loads((tmp_path / "agent_launch.json").read_text(encoding="utf-8"))
    assert _flag_value([str(x) for x in launch2["argv"]], "--host") == "0.0.0.0"
    assert reconcile_os_services(data_root=tmp_path) == []


def test_reconcile_os_services_does_not_rewrite_standalone_configs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))
    _stub_os_service_commands(monkeypatch)

    orig_desk = {"mode": "local", "router_url": "http://127.0.0.1:8080"}
    orig_launch = {
        "argv": [sys.executable, "-m", "backend.agent.main", "--host", "127.0.0.1", "--port", "8090"]
    }
    (tmp_path / "desktop.json").write_text(json.dumps(orig_desk), encoding="utf-8")
    (tmp_path / "agent_launch.json").write_text(json.dumps(orig_launch), encoding="utf-8")

    # Case 1: agent_only=False
    (tmp_path / "install_meta.json").write_text(
        json.dumps({"agent_only": False, "joined_router_url": "https://hub.example:8443"}),
        encoding="utf-8",
    )
    assert reconcile_os_services(data_root=tmp_path) == []
    assert json.loads((tmp_path / "desktop.json").read_text(encoding="utf-8")) == orig_desk
    assert json.loads((tmp_path / "agent_launch.json").read_text(encoding="utf-8")) == orig_launch

    # Case 2: agent_only=True without valid joined_router_url
    (tmp_path / "install_meta.json").write_text(
        json.dumps({"agent_only": True, "joined_router_url": ""}),
        encoding="utf-8",
    )
    assert reconcile_os_services(data_root=tmp_path) == []
    assert json.loads((tmp_path / "desktop.json").read_text(encoding="utf-8")) == orig_desk
    assert json.loads((tmp_path / "agent_launch.json").read_text(encoding="utf-8")) == orig_launch


def test_reconcile_os_services_darwin_patches_launchagent_plist_idempotently(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))
    _stub_os_service_commands(monkeypatch)

    launch_agents = Path.home() / "Library" / "LaunchAgents"
    launch_agents.mkdir(parents=True, exist_ok=True)
    plist_path = launch_agents / "com.splitch.llama.plist"

    # Case 1: EnvironmentVariables exists, missing LLAMA_CACHE and /opt/homebrew/bin in PATH.
    plist_path.write_bytes(
        plistlib.dumps(
            {
                "Label": "com.splitch.llama",
                "ProgramArguments": ["/opt/homebrew/bin/llama-server", "--port", "8081"],
                "EnvironmentVariables": {"PATH": "/usr/bin:/bin"},
            }
        )
    )

    changes = reconcile_os_services(data_root=tmp_path)
    assert any("com.splitch.llama.plist" in msg for msg in changes), changes

    patched = plistlib.loads(plist_path.read_bytes())
    env_vars = patched["EnvironmentVariables"]
    assert env_vars.get("LLAMA_CACHE")
    assert "/opt/homebrew/bin" in env_vars.get("PATH", "")
    assert "/usr/bin:/bin" in env_vars.get("PATH", "")
    assert patched["ProgramArguments"] == ["/opt/homebrew/bin/llama-server", "--port", "8081"]

    # Idempotent on second call.
    assert reconcile_os_services(data_root=tmp_path) == []

    # Case 2: EnvironmentVariables missing altogether.
    plist_path.write_bytes(
        plistlib.dumps(
            {
                "Label": "com.splitch.llama",
                "ProgramArguments": ["/usr/local/bin/llama-server", "--port", "8081"],
            }
        )
    )
    changes2 = reconcile_os_services(data_root=tmp_path)
    assert any("com.splitch.llama.plist" in msg for msg in changes2), changes2
    patched2 = plistlib.loads(plist_path.read_bytes())
    assert patched2["EnvironmentVariables"].get("LLAMA_CACHE")
    assert "/opt/homebrew/bin" in patched2["EnvironmentVariables"].get("PATH", "")
    assert reconcile_os_services(data_root=tmp_path) == []


def test_reconcile_os_services_linux_patches_systemd_unit_idempotently(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))
    _stub_os_service_commands(monkeypatch)

    unit_dir = Path.home() / ".config" / "systemd" / "user"
    unit_dir.mkdir(parents=True, exist_ok=True)
    unit_path = unit_dir / "splitch-llama.service"
    unit_path.write_text(
        "[Unit]\n"
        "Description=Splitch llama-server\n\n"
        "[Service]\n"
        "ExecStart=/usr/local/bin/llama-server --port 8081\n\n"
        "[Install]\n"
        "WantedBy=default.target\n",
        encoding="utf-8",
    )

    changes = reconcile_os_services(data_root=tmp_path)
    assert any("splitch-llama.service" in msg for msg in changes), changes

    updated_text = unit_path.read_text(encoding="utf-8")
    expected_cache = str(tmp_path / "cache")
    assert "LLAMA_CACHE=" in updated_text
    assert expected_cache in updated_text
    assert f'Environment="LLAMA_CACHE={expected_cache}"' in updated_text

    # Verify the Environment line lives inside the [Service] section (before [Install]).
    svc_idx = updated_text.index("[Service]")
    env_idx = updated_text.index("LLAMA_CACHE=")
    inst_idx = updated_text.index("[Install]")
    assert svc_idx < env_idx < inst_idx

    # Idempotent on second call.
    assert reconcile_os_services(data_root=tmp_path) == []


# ---------------------------------------------------------------------------
# 3. backend/router/app.py :: POST /api/nodes join token vs API key 401 errors
# ---------------------------------------------------------------------------


def _sample_node_payload(node_id: str = "seamless-test-node") -> dict[str, Any]:
    return {
        "id": node_id,
        "display_name": "Seamless Test Node",
        "role": "gpu",
        "agent_url": "https://127.0.0.1:8090",
        "engine_url": "http://127.0.0.1:8081",
    }


def test_post_nodes_invalid_or_consumed_join_token_returns_distinct_401_under_api_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(router_mod, "API_KEY", "master-router-secret-v083")
    monkeypatch.setattr(router_mod, "API_KEY_HASH", "")

    node_id = "seamless-join-node-apikey"
    payload = _sample_node_payload(node_id)

    with TestClient(router_mod.app, base_url="http://127.0.0.1:8080") as client:
        # 1. No join token and no API key -> "Invalid or missing API key".
        r_no_auth = client.post("/api/nodes", json=payload)
        assert r_no_auth.status_code == 401
        assert "Invalid or missing API key" in r_no_auth.json().get("detail", "")

        # 2. Empty/whitespace join token and no API key -> "Invalid or missing API key".
        r_empty_tok = client.post(
            "/api/nodes",
            headers={"X-Splitch-Join-Token": "   "},
            json=payload,
        )
        assert r_empty_tok.status_code == 401
        assert "Invalid or missing API key" in r_empty_tok.json().get("detail", "")

        # 3. Non-empty bogus join token -> "Invalid or expired join token".
        r_bad_tok = client.post(
            "/api/nodes",
            headers={"X-Splitch-Join-Token": "spj_invalid_never_minted_123"},
            json=payload,
        )
        assert r_bad_tok.status_code == 401
        bad_detail = r_bad_tok.json().get("detail", "")
        assert "Invalid or expired join token" in bad_detail
        assert "Invalid or missing API key" not in bad_detail

        # 4. Valid single-use token succeeds once, then replay returns "Invalid or expired join token".
        r_mint = client.post(
            "/api/provision/join-token",
            headers={"Authorization": "Bearer master-router-secret-v083"},
            json={"node_id": node_id, "router_url": "https://127.0.0.1:8443"},
        )
        assert r_mint.status_code == 200
        join_tok = r_mint.json()["token"]

        try:
            r_join = client.post(
                "/api/nodes",
                headers={"X-Splitch-Join-Token": join_tok},
                json=payload,
            )
            assert r_join.status_code == 200

            r_replay = client.post(
                "/api/nodes",
                headers={"X-Splitch-Join-Token": join_tok},
                json=payload,
            )
            assert r_replay.status_code == 401
            replay_detail = r_replay.json().get("detail", "")
            assert "Invalid or expired join token" in replay_detail
            assert "Invalid or missing API key" not in replay_detail
        finally:
            client.delete(
                f"/api/nodes/{node_id}",
                headers={"Authorization": "Bearer master-router-secret-v083"},
            )


def test_post_nodes_invalid_join_token_returns_distinct_401_under_api_key_hash(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw_key, key_hash, _ = ensure_router_api_key(tmp_path)
    monkeypatch.setattr(router_mod, "API_KEY", "")
    monkeypatch.setattr(router_mod, "API_KEY_HASH", key_hash)
    monkeypatch.delenv("SPLITCH_API_KEY", raising=False)
    monkeypatch.delenv("SPLITCH_API_KEY_HASH", raising=False)

    node_id = "seamless-join-node-hash"
    payload = _sample_node_payload(node_id)

    with TestClient(router_mod.app, base_url="http://127.0.0.1:8080") as client:
        # Missing auth -> "Invalid or missing API key".
        r_no_auth = client.post("/api/nodes", json=payload)
        assert r_no_auth.status_code == 401
        assert "Invalid or missing API key" in r_no_auth.json().get("detail", "")

        # Invalid join token -> "Invalid or expired join token".
        r_bad_tok = client.post(
            "/api/nodes",
            headers={"X-Splitch-Join-Token": "spj_expired_or_bogus_456"},
            json=payload,
        )
        assert r_bad_tok.status_code == 401
        detail = r_bad_tok.json().get("detail", "")
        assert "Invalid or expired join token" in detail
        assert "Invalid or missing API key" not in detail

        # Consumed token under API_KEY_HASH -> "Invalid or expired join token".
        r_mint = client.post(
            "/api/provision/join-token",
            headers={"Authorization": f"Bearer {raw_key}"},
            json={"node_id": node_id, "router_url": "https://127.0.0.1:8443"},
        )
        assert r_mint.status_code == 200
        join_tok = r_mint.json()["token"]

        try:
            assert (
                client.post(
                    "/api/nodes",
                    headers={"X-Splitch-Join-Token": join_tok},
                    json=payload,
                ).status_code
                == 200
            )
            r_replay = client.post(
                "/api/nodes",
                headers={"X-Splitch-Join-Token": join_tok},
                json=payload,
            )
            assert r_replay.status_code == 401
            replay_detail = r_replay.json().get("detail", "")
            assert "Invalid or expired join token" in replay_detail
            assert "Invalid or missing API key" not in replay_detail
        finally:
            client.delete(
                f"/api/nodes/{node_id}",
                headers={"Authorization": f"Bearer {raw_key}"},
            )


def test_stop_standalone_runtime_processes_does_not_match_update_subcommand(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exact CLI token check must never match `backend.cli update` when looking for `up`."""
    import psutil

    from backend.shared.cluster_join import _stop_standalone_runtime_processes

    terminated: list[int] = []

    class _FakeProc:
        def __init__(self, pid: int, cmdline: list[str]) -> None:
            self.info = {"pid": pid, "cmdline": cmdline}
            self._pid = pid

        def terminate(self) -> None:
            terminated.append(self._pid)

        def wait(self, timeout: float = 3.0) -> None:
            return None

        def kill(self) -> None:
            return None

    fake_procs = [
        _FakeProc(99001, ["python", "-m", "backend.cli", "update"]),
        _FakeProc(99002, ["python", "-m", "backend.cli", "up"]),
    ]
    monkeypatch.setattr(psutil, "process_iter", lambda _attrs=None: iter(fake_procs))

    stopped = _stop_standalone_runtime_processes(tmp_path)
    assert 99001 not in terminated
    assert 99002 in terminated
    assert "pid:99002" in stopped


def test_install_llama_service_win32_uses_hidden_and_log_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows install_llama_service passes -Hidden and --log-file llama-server.log."""
    import shutil
    import subprocess
    import sys

    from backend.shared.engines import install_llama_service

    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(shutil, "which", lambda name: "powershell.exe" if "powershell" in name else None)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    (bin_dir / "llama-server.cmd").write_text("@echo off\n", encoding="utf-8")
    llama_exe = tmp_path / "engines" / "llama.cpp" / "llama-server.exe"
    llama_exe.parent.mkdir(parents=True, exist_ok=True)
    llama_exe.write_bytes(b"MZ")

    captured_cmds: list[list[str]] = []

    def _fake_run(cmd: list[str], **_kwargs):
        captured_cmds.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)

    res = install_llama_service(
        bin_dir=bin_dir,
        host="0.0.0.0",
        port=8081,
        start_now=False,
    )
    assert res.ok is True
    assert captured_cmds, "Expected PowerShell Register-ScheduledTask invocation"
    ps_blob = " ".join(captured_cmds[0])
    assert "-Hidden" in ps_blob
    assert "--log-file" in ps_blob
    assert "llama-server.log" in ps_blob
