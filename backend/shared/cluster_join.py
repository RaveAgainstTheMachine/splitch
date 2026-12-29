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
from backend.shared.subproc import popen_hidden, run_hidden
from backend.shared.tls import fetch_and_verify_cluster_ca, generate_agent_csr
from backend.shared.updater import read_install_meta, write_install_meta


def resolve_router_public_key(data_root: Path | None = None) -> str:
    """Resolve router Ed25519 public key from env var first, else `install_meta.json`."""
    env_val = os.getenv("SPLITCH_ROUTER_PUBLIC_KEY", "").strip()
    if env_val:
        return env_val
    root = data_root or default_data_root()
    meta_file = root / "install_meta.json"
    if meta_file.is_file():
        with contextlib.suppress(OSError, ValueError, TypeError):
            raw = json.loads(meta_file.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict):
                val = str(raw.get("router_public_key") or "").strip()
                if val:
                    return val
    return ""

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

    elif sys.platform == "win32" and shutil.which("schtasks"):
        task_name = "SplitchRouter"
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            q = run_hidden(
                ["schtasks", "/Query", "/TN", task_name],
                capture_output=True,
                timeout=6.0,
                check=False,
            )
            if q.returncode == 0:
                run_hidden(
                    ["schtasks", "/End", "/TN", task_name],
                    capture_output=True,
                    timeout=8.0,
                    check=False,
                )
                run_hidden(
                    ["schtasks", "/Delete", "/TN", task_name, "/F"],
                    capture_output=True,
                    timeout=8.0,
                    check=False,
                )
                stopped.append(task_name)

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


def _update_desktop_config(data_root: Path, router_url: str) -> bool:
    desk_file = data_root / "desktop.json"
    if not desk_file.is_file():
        return False
    try:
        raw = json.loads(desk_file.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return False
    except (OSError, ValueError):
        return False
    clean = router_url.rstrip("/")
    changed = raw.get("router_url") != clean or raw.get("mode") != "remote"
    raw["router_url"] = clean
    raw["mode"] = "remote"
    if changed:
        with contextlib.suppress(OSError):
            desk_file.write_text(json.dumps(raw, indent=2), encoding="utf-8")
    return changed


def _is_standalone_runtime_cmdline(cmdline: list[str] | None) -> bool:
    """Return True only for local standalone `splitch up` or loopback `agent`/`tray` processes."""
    raw_parts = [str(p).lower() for p in (cmdline or [])]
    if not raw_parts:
        return False
    joined = " ".join(raw_parts)
    is_local_up = "backend.cli" in raw_parts and "up" in raw_parts
    is_local_agent = (
        "backend.agent.main:app" in raw_parts and "--host 127.0.0.1" in joined
    )
    is_local_tray = (
        "backend.cli" in raw_parts
        and "tray" in raw_parts
        and ("127.0.0.1" in joined or "localhost" in joined)
    )
    return is_local_up or is_local_agent or is_local_tray


def _stop_standalone_runtime_processes(data_root: Path) -> list[str]:
    """Stop local `splitch up` and loopback-bound `tray`/`agent` processes safely."""
    del data_root
    stopped: list[str] = []
    my_pid = os.getpid()
    try:
        import psutil

        for proc in psutil.process_iter(["pid", "cmdline"]):
            pid = proc.info.get("pid")
            if not pid or pid == my_pid:
                continue
            if not _is_standalone_runtime_cmdline(proc.info.get("cmdline")):
                continue
            with contextlib.suppress(psutil.NoSuchProcess, psutil.AccessDenied, OSError):
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except psutil.TimeoutExpired:
                    proc.kill()
                stopped.append(f"pid:{pid}")
    except (ImportError, OSError):
        pass
    return stopped


def finalize_worker_join(
    router_url: str,
    *,
    node_id: str,
    role: NodeRole = "gpu",
    agent_port: int = 8090,
    engine_port: int = 8081,
    router_pub_key: str = "",
    data_root: Path | None = None,
    purge_router_data: bool = False,
    restart_tray: bool = False,
) -> dict[str, Any]:
    """Canonical post-registration transition from standalone to cluster worker on ALL OSes."""
    del engine_port  # reserved for future engine service binding overrides
    root = data_root or default_data_root()
    clean_router = router_url.strip().rstrip("/")
    stopped_services = _stop_and_disable_local_router(root)
    stopped_services.extend(_stop_standalone_runtime_processes(root))

    meta = read_install_meta()
    meta["agent_only"] = True
    meta["joined_router_url"] = clean_router
    meta["node_id"] = node_id
    if router_pub_key:
        meta["router_public_key"] = router_pub_key
    write_install_meta(meta)

    desktop_updated = _update_desktop_config(root, clean_router)
    archived_path, handled_files = _archive_or_purge_router_state(
        root, purge=purge_router_data
    )

    # Always rewrite agent_launch.json cleanly to replace stale IDs/roles/loopback binds
    launch_file = root / "agent_launch.json"
    argv = [
        sys.executable,
        "-m",
        "backend.cli",
        "agent",
        "--host",
        "0.0.0.0",
        "--port",
        str(agent_port),
        "--role",
        role,
        "--id",
        node_id,
    ]
    env_map: dict[str, str] = {}
    if launch_file.is_file():
        with contextlib.suppress(OSError, ValueError):
            prev = json.loads(launch_file.read_text(encoding="utf-8"))
            if isinstance(prev, dict) and isinstance(prev.get("env"), dict):
                env_map = {
                    str(k): str(v) for k, v in prev["env"].items() if str(k) != "SPLITCH_JOIN_TOKEN"
                }
    env_map["SPLITCH_NODE_ID"] = node_id
    env_map["SPLITCH_NODE_ROLE"] = role
    if router_pub_key:
        env_map["SPLITCH_ROUTER_PUBLIC_KEY"] = router_pub_key
    root.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        launch_file.write_text(
            json.dumps({"argv": argv, "cwd": str(Path.cwd()), "env": env_map}, indent=2),
            encoding="utf-8",
        )
        if sys.platform != "win32":
            launch_file.chmod(0o600)

    if restart_tray and (root / "desktop.json").is_file():
        py_exe = sys.executable
        if sys.platform == "win32":
            sib = Path(py_exe).with_name("pythonw.exe")
            if sib.is_file():
                py_exe = str(sib)
        with contextlib.suppress(OSError):
            kwargs: dict[str, Any] = {
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
                "close_fds": True,
            }
            if sys.platform == "win32":
                kwargs["creationflags"] = (
                    getattr(subprocess, "DETACHED_PROCESS", 0)
                    | getattr(subprocess, "CREATE_NO_WINDOW", 0)
                )
            else:
                kwargs["start_new_session"] = True
            popen_hidden(
                [py_exe, "-m", "backend.cli", "tray", "--url", clean_router],
                **kwargs,
            )

    return {
        "stopped_services": stopped_services,
        "archived_path": archived_path,
        "handled_files": handled_files,
        "desktop_updated": desktop_updated,
    }


def _update_agent_launch_env(
    data_root: Path,
    pub_key: str,
    *,
    agent_port: int = 8090,
    node_id: str = "",
    role: NodeRole = "gpu",
) -> None:
    launch_file = data_root / "agent_launch.json"
    raw: dict[str, Any] = {}
    if launch_file.is_file():
        with contextlib.suppress(OSError, ValueError):
            loaded = json.loads(launch_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                raw = loaded
    if not raw.get("argv"):
        argv = [
            sys.executable,
            "-m",
            "backend.cli",
            "agent",
            "--host",
            "0.0.0.0",
            "--port",
            str(agent_port),
            "--role",
            role,
        ]
        if node_id:
            argv.extend(["--id", node_id])
        raw["argv"] = argv
    if not raw.get("cwd"):
        raw["cwd"] = str(Path.cwd())
    env_map = raw.get("env")
    if not isinstance(env_map, dict):
        env_map = {}
    if pub_key:
        env_map["SPLITCH_ROUTER_PUBLIC_KEY"] = pub_key
    raw["env"] = env_map
    data_root.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        launch_file.write_text(json.dumps(raw, indent=2), encoding="utf-8")
        if sys.platform != "win32":
            launch_file.chmod(0o600)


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
    ca_sha256: str = "",
    install_service: bool = False,
    start_agent: bool = False,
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
        "engine_url": f"http://127.0.0.1:{engine_port}",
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
    ca_path_resolved = ""
    if ca_bundle.strip():
        ca_path_resolved = ca_bundle.strip()
        verify_opt = ssl.create_default_context(cafile=ca_path_resolved)
    elif ca_sha256.strip():
        try:
            dest_ca = root / "certs" / "cluster-ca.pem"
            if dry_run:
                import tempfile

                with tempfile.TemporaryDirectory() as td:
                    tmp_ca = Path(td) / "cluster-ca.pem"
                    fetch_and_verify_cluster_ca(clean_router, ca_sha256.strip(), tmp_ca)
                    verify_opt = ssl.create_default_context(cafile=str(tmp_ca))
                    # Keep the context loaded before temp dir cleanup
                    probe_resp = httpx.get(f"{clean_router}/health", verify=verify_opt, timeout=10.0)
                    if probe_resp.status_code >= 400:
                        return JoinClusterResult(
                            ok=False,
                            router_url=clean_router,
                            node_id=resolved_id,
                            error=f"Router /health rejected probe (HTTP {probe_resp.status_code})",
                        )
                    return JoinClusterResult(
                        ok=True,
                        router_url=clean_router,
                        node_id=resolved_id,
                        dry_run=True,
                    )
            else:
                fetch_and_verify_cluster_ca(clean_router, ca_sha256.strip(), dest_ca)
                ca_path_resolved = str(dest_ca)
                verify_opt = ssl.create_default_context(cafile=ca_path_resolved)
        except (ValueError, OSError, ssl.SSLError, httpx.HTTPError) as exc:
            return JoinClusterResult(
                ok=False,
                router_url=clean_router,
                node_id=resolved_id,
                error=f"Cluster CA verification failed: {exc}",
            )
    else:
        default_ca = root / "certs" / "cluster-ca.pem"
        if default_ca.is_file():
            with contextlib.suppress(OSError, ssl.SSLError):
                ca_path_resolved = str(default_ca)
                verify_opt = ssl.create_default_context(cafile=ca_path_resolved)

    # 1. Fail-fast remote probe/registration before touching ANY local state.
    if dry_run:
        try:
            probe_resp = httpx.get(
                f"{clean_router}/health",
                verify=verify_opt,
                timeout=10.0,
            )
            if probe_resp.status_code >= 400:
                return JoinClusterResult(
                    ok=False,
                    router_url=clean_router,
                    node_id=resolved_id,
                    error=f"Router /health returned HTTP {probe_resp.status_code}",
                )
            if api_key.strip():
                auth_resp = httpx.get(
                    f"{clean_router}/api/status",
                    headers={"Authorization": f"Bearer {api_key.strip()}"},
                    verify=verify_opt,
                    timeout=10.0,
                )
                if auth_resp.status_code in (401, 403):
                    return JoinClusterResult(
                        ok=False,
                        router_url=clean_router,
                        node_id=resolved_id,
                        error=f"API key rejected by router (HTTP {auth_resp.status_code})",
                    )
        except httpx.HTTPError as exc:
            return JoinClusterResult(
                ok=False,
                router_url=clean_router,
                node_id=resolved_id,
                error=f"Failed to contact target router: {exc}",
            )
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

    # 2-6. Run canonical post-registration finalizer across all OSes.
    fin = finalize_worker_join(
        clean_router,
        node_id=resolved_id,
        role=role,
        agent_port=agent_port,
        engine_port=engine_port,
        router_pub_key=router_pub_key,
        data_root=root,
        purge_router_data=purge_router_data,
        restart_tray=start_agent,
    )
    stopped_services = fin["stopped_services"]
    archived_path = fin["archived_path"]
    handled_files = fin["handled_files"]

    if install_service and sys.platform == "win32":
        from backend.cli import _win_register_task

        cli_args = f"-m backend.cli agent --host 0.0.0.0 --port {agent_port} --role {role} --id {resolved_id}"
        py_exe = sys.executable
        if Path(py_exe).name.lower() == "python.exe":
            sib = Path(py_exe).with_name("pythonw.exe")
            if sib.is_file():
                py_exe = str(sib)
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            _win_register_task("SplitchAgent", py_exe, cli_args, str(root))

    if start_agent:
        from backend.shared.updater import _restart_active_services

        with contextlib.suppress(OSError, RuntimeError, subprocess.TimeoutExpired):
            _restart_active_services()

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
