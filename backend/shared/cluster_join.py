"""Graceful conversion from a standalone Splitch install to a cluster worker node."""

from __future__ import annotations

import contextlib
import json
import os
import platform
import shutil
import socket
import ssl
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx

from backend.router.config import default_data_root
from backend.shared.models.platform import JoinClusterResult
from backend.shared.models.telemetry import NodeRole
from backend.shared.subproc import run_hidden
from backend.shared.tls import generate_agent_csr
from backend.shared.updater import read_install_meta, write_install_meta

_ROUTER_STATE_PATTERNS: tuple[str, ...] = (
    "chats.db",
    "chats.db-wal",
    "chats.db-shm",
    "memories.db",
    "memories.db-wal",
    "memories.db-shm",
    "traces.db",
    "traces.db-wal",
    "traces.db-shm",
    "aliases.json",
    "deleted_aliases.json",
    "router_ed25519.pem",
    ".splitch_state.json",
)


def _guess_lan_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 80))
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def _stop_and_disable_local_router(data_root: Path) -> list[str]:
    stopped: list[str] = []
    if sys.platform.startswith("linux") and shutil.which("systemctl"):
        unit = "splitch-router.service"
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            rc = run_hidden(
                ["systemctl", "--user", "is-active", unit],
                capture_output=True,
                text=True,
                timeout=4.0,
                check=False,
            )
            if rc.stdout.strip() == "active":
                run_hidden(
                    ["systemctl", "--user", "disable", "--now", unit],
                    capture_output=True,
                    timeout=10.0,
                    check=False,
                )
                stopped.append(unit)
    elif sys.platform == "darwin" and shutil.which("launchctl"):
        label = "com.splitch.router"
        target = f"gui/{os.getuid()}/{label}"
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            rc = run_hidden(
                ["launchctl", "print", target],
                capture_output=True,
                timeout=4.0,
                check=False,
            )
            if rc.returncode == 0:
                run_hidden(
                    ["launchctl", "bootout", target],
                    capture_output=True,
                    timeout=10.0,
                    check=False,
                )
                stopped.append(label)

    # Stop managed router PID if running (never kill current process here — API route schedules exit).
    router_pid_file = data_root / "router.pid"
    if router_pid_file.is_file():
        with contextlib.suppress(OSError, ValueError):
            rpid = int(router_pid_file.read_text(encoding="utf-8").strip())
            if rpid > 0 and rpid != os.getpid():
                try:
                    import psutil

                    if psutil.pid_exists(rpid):
                        proc = psutil.Process(rpid)
                        proc.terminate()
                        try:
                            proc.wait(timeout=5.0)
                        except psutil.TimeoutExpired:
                            proc.kill()
                            proc.wait(timeout=3.0)
                        stopped.append(f"router.pid:{rpid}")
                except (ImportError, OSError):
                    pass
                router_pid_file.unlink(missing_ok=True)
    return stopped


def _archive_or_purge_router_state(
    data_root: Path,
    *,
    purge: bool = False,
) -> tuple[str | None, list[str]]:
    """Archive or delete unused standalone router files while preserving `models/` untouched."""
    data_dir = data_root / "data"
    candidates: list[Path] = []
    for search_dir in (data_dir, data_root):
        if not search_dir.is_dir():
            continue
        for name in _ROUTER_STATE_PATTERNS:
            p = search_dir / name
            if p.is_file():
                candidates.append(p)
    if not candidates:
        return None, []

    moved_names: list[str] = []
    if purge:
        for p in candidates:
            with contextlib.suppress(OSError):
                p.unlink()
                moved_names.append(p.name)
        return None, moved_names

    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    archive_dir = data_root / "archive" / f"standalone-{stamp}"
    archive_dir.mkdir(parents=True, exist_ok=True)
    for p in candidates:
        dest = archive_dir / p.name
        if dest.exists():
            dest = archive_dir / f"{p.parent.name}-{p.name}"
        with contextlib.suppress(OSError):
            shutil.move(str(p), str(dest))
            moved_names.append(p.name)
    return str(archive_dir), moved_names


def _update_desktop_config(data_root: Path, router_url: str) -> None:
    desk_file = data_root / "desktop.json"
    if not desk_file.is_file():
        return
    try:
        raw = json.loads(desk_file.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return
    except (OSError, ValueError):
        return
    raw["router_url"] = router_url.rstrip("/")
    raw["mode"] = "remote"
    with contextlib.suppress(OSError):
        desk_file.write_text(json.dumps(raw, indent=2), encoding="utf-8")


def _update_agent_launch_env(data_root: Path, pub_key: str) -> None:
    if not pub_key:
        return
    launch_file = data_root / "agent_launch.json"
    if not launch_file.is_file():
        return
    try:
        raw = json.loads(launch_file.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return
    except (OSError, ValueError):
        return
    env_map = raw.get("env")
    if not isinstance(env_map, dict):
        env_map = {}
    env_map["SPLITCH_ROUTER_PUBLIC_KEY"] = pub_key
    raw["env"] = env_map
    with contextlib.suppress(OSError):
        launch_file.write_text(json.dumps(raw, indent=2), encoding="utf-8")


def convert_standalone_to_worker(
    router_url: str,
    *,
    join_token: str = "",
    api_key: str = "",
    node_id: str = "",
    display_name: str = "",
    role: NodeRole = "gpu",
    advertise_host: str = "",
    agent_port: int = 8090,
    engine_port: int = 8081,
    agent_scheme: str = "https",
    purge_router_data: bool = False,
    dry_run: bool = False,
    ca_bundle: str = "",
    data_root: Path | None = None,
) -> JoinClusterResult:
    """Register with an existing cluster router and cleanly convert local standalone install."""
    clean_router = router_url.strip().rstrip("/")
    if not clean_router.startswith(("http://", "https://")):
        return JoinClusterResult(
            ok=False,
            router_url=clean_router,
            error="Router URL must start with http:// or https://",
        )

    root = data_root or default_data_root()
    resolved_id = (
        node_id.strip().lower()
        or platform.node().split(".")[0].lower()
        or "worker"
    )
    resolved_id = "".join(c if c.isalnum() or c in "-_" else "-" for c in resolved_id).strip("-_") or "worker"
    resolved_name = display_name.strip() or platform.node() or resolved_id
    lan_ip = advertise_host.strip() or _guess_lan_ip()
    models_dir = str(root / "models")

    csr_pem = ""
    if not dry_run:
        with contextlib.suppress(OSError, ValueError):
            _, csr_pem = generate_agent_csr(
                root / "certs" / "agent.key",
                node_id=resolved_id,
                ips=[lan_ip] if lan_ip else None,
            )

    reg_payload: dict[str, Any] = {
        "id": resolved_id,
        "display_name": resolved_name,
        "role": role,
        "yield_on_gaming": (role == "gpu"),
        "yield_gpu_indices": [],
        "agent_url": f"{agent_scheme}://{lan_ip}:{agent_port}",
        "engine_url": f"http://{lan_ip}:{engine_port}",
        "media_url": "",
        "storage_path": models_dir,
        "csr_pem": csr_pem,
    }
    headers: dict[str, str] = {}
    if join_token.strip():
        headers["X-Splitch-Join-Token"] = join_token.strip()
    elif api_key.strip():
        headers["Authorization"] = f"Bearer {api_key.strip()}"

    verify_opt: bool | ssl.SSLContext = True
    if ca_bundle.strip():
        verify_opt = ssl.create_default_context(cafile=ca_bundle.strip())

    # 1. Fail-fast remote registration before touching ANY local state.
    if dry_run:
        return JoinClusterResult(
            ok=True,
            router_url=clean_router,
            node_id=resolved_id,
            dry_run=True,
        )

    try:
        resp = httpx.post(
            f"{clean_router}/api/nodes",
            json=reg_payload,
            headers=headers,
            verify=verify_opt,
            timeout=10.0,
        )
        if resp.status_code >= 400:
            return JoinClusterResult(
                ok=False,
                router_url=clean_router,
                node_id=resolved_id,
                error=f"Registration rejected (HTTP {resp.status_code}): {resp.text[:240]}",
            )
    except httpx.HTTPError as exc:
        return JoinClusterResult(
            ok=False,
            router_url=clean_router,
            node_id=resolved_id,
            error=f"Failed to contact target router: {exc}",
        )

    router_pub_key = resp.headers.get("x-splitch-router-public-key", "").strip()
    with contextlib.suppress(ValueError, OSError):
        body = resp.json()
        if isinstance(body, dict):
            certs_dir = root / "certs"
            certs_dir.mkdir(parents=True, exist_ok=True)
            agent_cert_pem = str(body.get("agent_cert_pem") or "").strip()
            ca_bundle_pem = str(body.get("ca_bundle_pem") or "").strip()
            if agent_cert_pem:
                cp = certs_dir / "agent.crt"
                cp.write_text(agent_cert_pem, encoding="utf-8")
                if sys.platform != "win32":
                    cp.chmod(0o644)
            if ca_bundle_pem:
                cap = certs_dir / "cluster-ca.pem"
                cap.write_text(ca_bundle_pem, encoding="utf-8")
                if sys.platform != "win32":
                    cap.chmod(0o644)

    # 2. Stop & disable local standalone router (keep agent & engine alive).
    stopped_services = _stop_and_disable_local_router(root)

    # 3. Flip install_meta.json to agent_only worker mode.
    meta = read_install_meta()
    meta["agent_only"] = True
    meta["joined_router_url"] = clean_router
    meta["node_id"] = resolved_id
    if router_pub_key:
        meta["router_public_key"] = router_pub_key
    write_install_meta(meta)

    # 4. Repoint desktop.json to the existing router URL.
    _update_desktop_config(root, clean_router)

    # 5. Archive (default) or purge unused standalone router DBs/files (never touch models/).
    archived_path, handled_files = _archive_or_purge_router_state(
        root, purge=purge_router_data
    )

    # 6. Pin target router Ed25519 public key into agent_launch.json.
    _update_agent_launch_env(root, router_pub_key)

    return JoinClusterResult(
        ok=True,
        router_url=clean_router,
        node_id=resolved_id,
        router_public_key_pinned=bool(router_pub_key),
        stopped_services=stopped_services,
        archived_path=archived_path,
        handled_files=handled_files,
        purged=purge_router_data,
    )
