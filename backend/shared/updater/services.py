"""Cross-OS service reconciliation, detached process restarts, and scheduled task management."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from backend.router.config import default_data_root
from backend.shared.subproc import popen_hidden
from backend.shared.updater.env import _run

_WIN_ALLOWED_TASKS: dict[str, str] = {
    "SplitchAgent": "*backend.cli agent*",
    "SplitchRouter": "*backend.cli router*",
    "SplitchLlama": "*llama-server*",
}


def _restart_detached_process(pid_file: Path, launch_file: Path) -> bool:
    """Restart a detached/Windows Splitch process recorded in `<name>.pid` + `<name>_launch.json`."""
    import signal as _signal

    if not pid_file.is_file() or not launch_file.is_file():
        return False
    try:
        raw_pid = pid_file.read_text(encoding="utf-8").strip()
        target_pid = int(raw_pid)
        launch_cfg = json.loads(launch_file.read_text(encoding="utf-8"))
        argv = launch_cfg.get("argv")
        cwd = str(launch_cfg.get("cwd") or "")
        saved_env = launch_cfg.get("env")
        if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
            return False
    except (OSError, ValueError, TypeError):
        return False

    if target_pid <= 0:
        return False

    is_self = target_pid == os.getpid()
    spawn_kwargs: dict = {
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "stdin": subprocess.DEVNULL,
        "close_fds": True,
    }
    if isinstance(saved_env, dict) and saved_env:
        merged_env = os.environ.copy()
        for k, v in saved_env.items():
            if isinstance(k, str) and isinstance(v, str):
                merged_env[k] = v
        spawn_kwargs["env"] = merged_env
    if cwd and Path(cwd).is_dir():
        spawn_kwargs["cwd"] = cwd
    if os.name == "nt":
        creationflags = getattr(subprocess, "DETACHED_PROCESS", 0x00000008) | getattr(
            subprocess, "CREATE_NO_WINDOW", 0x08000000
        )
        spawn_kwargs["creationflags"] = creationflags
    else:
        spawn_kwargs["start_new_session"] = True

    if is_self:
        # Spawn replacement first so we never kill ourselves before launching the new process.
        try:
            proc = popen_hidden(argv, **spawn_kwargs)
            pid_file.write_text(str(proc.pid), encoding="utf-8")
            return True
        except OSError:
            return False

    # Check if old PID is alive, terminate cleanly, then respawn.
    try:
        import psutil as _psutil

        if _psutil.pid_exists(target_pid):
            old_proc = _psutil.Process(target_pid)
            old_proc.terminate()
            try:
                old_proc.wait(timeout=5.0)
            except _psutil.TimeoutExpired:
                old_proc.kill()
                old_proc.wait(timeout=3.0)
    except ImportError:
        with contextlib.suppress(OSError):
            os.kill(target_pid, _signal.SIGTERM)
        time.sleep(0.5)
    except OSError:
        with contextlib.suppress(OSError):
            os.kill(target_pid, _signal.SIGTERM)
        time.sleep(0.5)

    try:
        new_proc = popen_hidden(argv, **spawn_kwargs)
        pid_file.write_text(str(new_proc.pid), encoding="utf-8")
        if os.name != "nt":
            with contextlib.suppress(OSError):
                os.chmod(pid_file, 0o600)
        return True
    except OSError:
        return False


def _restart_detached_agent() -> bool:
    """Restart a detached/Windows `splitch agent` recorded in `agent.pid` + `agent_launch.json`."""
    data_root = default_data_root()
    return _restart_detached_process(
        data_root / "agent.pid",
        data_root / "agent_launch.json",
    )


def _touch_tray_restart_stamp() -> None:
    """Write `<data_root>/tray_restart.ts` so running trays self-reexec outside service cgroups."""
    stamp_file = default_data_root() / "tray_restart.ts"
    with contextlib.suppress(OSError):
        stamp_file.parent.mkdir(parents=True, exist_ok=True)
        stamp_file.write_text(f"{time.time():.6f}\n", encoding="utf-8")


def reconcile_os_services(data_root: Path | None = None) -> list[str]:
    """Idempotently repair OS service definitions, desktop.json, and agent_launch.json drift."""
    root = (data_root or default_data_root()).expanduser()
    changes: list[str] = []
    cache_dir = root / "cache"

    meta: dict[str, Any] = {}
    meta_file = root / "install_meta.json"
    if meta_file.is_file():
        with contextlib.suppress(OSError, ValueError):
            loaded = json.loads(meta_file.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict):
                meta = loaded

    is_worker = bool(meta.get("agent_only"))
    joined_url = str(meta.get("joined_router_url") or "").strip().rstrip("/")
    is_valid_joined = joined_url.startswith(("http://", "https://")) and (
        "127.0.0.1" not in joined_url and "localhost" not in joined_url
    )

    if is_worker and is_valid_joined:
        desk_file = root / "desktop.json"
        if desk_file.is_file():
            with contextlib.suppress(OSError, ValueError):
                desk = json.loads(desk_file.read_text(encoding="utf-8-sig"))
                if isinstance(desk, dict):
                    cur_url = str(desk.get("router_url") or "")
                    if desk.get("mode") != "remote" or "127.0.0.1" in cur_url or "localhost" in cur_url:
                        desk["mode"] = "remote"
                        desk["router_url"] = joined_url
                        desk_file.write_text(json.dumps(desk, indent=2), encoding="utf-8")
                        changes.append(f"Repaired desktop.json -> remote ({joined_url})")

        launch_file = root / "agent_launch.json"
        if launch_file.is_file():
            with contextlib.suppress(OSError, ValueError):
                ldata = json.loads(launch_file.read_text(encoding="utf-8-sig"))
                if isinstance(ldata, dict) and isinstance(ldata.get("argv"), list):
                    argv = [str(x) for x in ldata["argv"]]
                    dirty = False
                    if "--host" in argv:
                        idx = argv.index("--host")
                        if idx + 1 < len(argv) and argv[idx + 1] in ("127.0.0.1", "localhost"):
                            argv[idx + 1] = "0.0.0.0"
                            dirty = True
                    else:
                        argv.extend(["--host", "0.0.0.0"])
                        dirty = True
                    if dirty:
                        ldata["argv"] = argv
                        launch_file.write_text(json.dumps(ldata, indent=2), encoding="utf-8")
                        changes.append("Updated agent_launch.json to bind --host 0.0.0.0")

    if sys.platform == "darwin":
        llama_plist = Path.home() / "Library" / "LaunchAgents" / "com.splitch.llama.plist"
        if llama_plist.is_file():
            with contextlib.suppress(OSError, ValueError):
                import plistlib

                pdata = plistlib.loads(llama_plist.read_bytes())
                env = pdata.setdefault("EnvironmentVariables", {})
                dirty = False
                if not env.get("LLAMA_CACHE"):
                    cache_dir.mkdir(parents=True, exist_ok=True)
                    env["LLAMA_CACHE"] = str(cache_dir)
                    dirty = True
                cur_path = str(env.get("PATH") or "")
                if "/opt/homebrew/bin" not in cur_path:
                    env["PATH"] = f"/opt/homebrew/bin:{cur_path}".strip(":")
                    dirty = True
                prog_args = pdata.get("ProgramArguments")
                if isinstance(prog_args, list) and "--host" in prog_args:
                    h_idx = prog_args.index("--host")
                    if h_idx + 1 < len(prog_args) and prog_args[h_idx + 1] == "0.0.0.0":
                        prog_args[h_idx + 1] = "127.0.0.1"
                        pdata["ProgramArguments"] = prog_args
                        dirty = True
                        changes.append("Migrated com.splitch.llama.plist --host 0.0.0.0 -> 127.0.0.1")
                if dirty:
                    llama_plist.write_bytes(plistlib.dumps(pdata))
                    changes.append("Patched com.splitch.llama.plist (LLAMA_CACHE/PATH/host)")

    if sys.platform.startswith("linux"):
        if any(ch in str(cache_dir) for ch in ("\n", "\r", "\x00", '"')):
            raise ValueError(f"Invalid cache directory path (forbidden characters): {cache_dir!r}")
        llama_unit = Path.home() / ".config" / "systemd" / "user" / "splitch-llama.service"
        if llama_unit.is_file():
            with contextlib.suppress(OSError):
                text = llama_unit.read_text(encoding="utf-8")
                new_text = text
                unit_dirty = False
                if "LLAMA_CACHE=" not in new_text and "[Service]" in new_text:
                    cache_dir.mkdir(parents=True, exist_ok=True)
                    new_text = new_text.replace(
                        "[Service]",
                        f'[Service]\nEnvironment="LLAMA_CACHE={cache_dir}"',
                        1,
                    )
                    unit_dirty = True
                if "--host 0.0.0.0" in new_text:
                    new_text = new_text.replace("--host 0.0.0.0", "--host 127.0.0.1")
                    unit_dirty = True
                    changes.append("Migrated splitch-llama.service --host 0.0.0.0 -> 127.0.0.1")
                if unit_dirty:
                    llama_unit.write_text(new_text, encoding="utf-8")
                    if "--host 0.0.0.0" not in text:
                        changes.append("Patched splitch-llama.service (LLAMA_CACHE)")
        llama_dropin = (
            Path.home()
            / ".config"
            / "systemd"
            / "user"
            / "splitch-llama.service.d"
            / "99-splitch-runtime.conf"
        )
        if llama_dropin.is_file():
            with contextlib.suppress(OSError):
                dtext = llama_dropin.read_text(encoding="utf-8")
                if "--host 0.0.0.0" in dtext:
                    llama_dropin.write_text(
                        dtext.replace("--host 0.0.0.0", "--host 127.0.0.1"),
                        encoding="utf-8",
                    )
                    changes.append(
                        "Migrated splitch-llama.service.d/99-splitch-runtime.conf --host 0.0.0.0 -> 127.0.0.1"
                    )

    if sys.platform == "win32" and not os.getenv("PYTEST_CURRENT_TEST"):
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            rc_q, out_q, _ = _run(["schtasks", "/Query", "/TN", "SplitchLlama", "/XML"], timeout=6.0)
            if rc_q == 0 and "--host 0.0.0.0" in out_q:
                from backend.shared.engines import install_llama_service

                res_mig = install_llama_service(host="127.0.0.1", start_now=False)
                if res_mig.ok:
                    changes.append("Migrated SplitchLlama scheduled task --host 0.0.0.0 -> 127.0.0.1")

    return changes


def _build_win_task_restart_script(task_names: list[str], *, delay_ms: int = 600) -> str:
    """Build a detached PowerShell snippet to stop/restart allowed Windows Scheduled Tasks."""
    valid = list(dict.fromkeys(t for t in task_names if t in _WIN_ALLOWED_TASKS))
    if not valid:
        return ""
    clamped_delay = max(0, min(int(delay_ms), 30_000))
    lines = [
        "$ErrorActionPreference = 'SilentlyContinue'",
        f"Start-Sleep -Milliseconds {clamped_delay}",
    ]
    for task in valid:
        pattern = _WIN_ALLOWED_TASKS[task]
        lines.append(f"Stop-ScheduledTask -TaskName '{task}' -ErrorAction SilentlyContinue")
        lines.append(
            f"Get-CimInstance Win32_Process | "
            f"Where-Object {{ $_.ProcessId -ne $PID -and $_.CommandLine -like '{pattern}' }} | "
            f"ForEach-Object {{ Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }}"
        )
    lines.append("Start-Sleep -Milliseconds 1000")
    for task in valid:
        lines.append(f"schtasks /Run /TN '{task}' | Out-Null")
    return "; ".join(lines)


def _restart_win_scheduled_tasks() -> list[str]:
    """Query existing Windows Splitch Scheduled Tasks and launch a detached hidden restarter."""
    if sys.platform != "win32" or os.getenv("PYTEST_CURRENT_TEST"):
        return []
    ps_bin = shutil.which("powershell") or shutil.which("pwsh")
    if not ps_bin:
        return []
    present: list[str] = []
    for task in ("SplitchAgent", "SplitchRouter"):
        rc, _, _ = _run(["schtasks", "/Query", "/TN", task], timeout=5.0)
        if rc == 0:
            present.append(task)
    if not present:
        return []
    script = _build_win_task_restart_script(present, delay_ms=600)
    if not script:
        return []
    try:
        popen_hidden(
            [ps_bin, "-NoProfile", "-WindowStyle", "Hidden", "-ExecutionPolicy", "Bypass", "-Command", script],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
        )
    except OSError:
        return []
    return present


def _restart_active_services() -> list[str]:
    restarted: list[str] = []
    agent_restarted = False
    tray_restarted = False

    # On macOS, check first if a managed LaunchAgent owns the tray so we kickstart it cleanly
    # (fresh PID in Aqua session) instead of racing with tray_restart.ts / os.execv().
    darwin_tray_label: str | None = None
    if sys.platform == "darwin" and shutil.which("launchctl"):
        uid = os.getuid()
        for tlabel in ("com.splitch.tray", "ai.splitch.tray"):
            rc_t, _, _ = _run(["launchctl", "print", f"gui/{uid}/{tlabel}"], timeout=4.0)
            if rc_t == 0:
                darwin_tray_label = tlabel
                break

    # Signal any running tray process across Linux/Windows (or unmanaged macOS tray) BEFORE
    # restarting services so even if restarting our process tears down our cgroup, tray reloads.
    if not os.getenv("PYTEST_CURRENT_TEST") and darwin_tray_label is None:
        _touch_tray_restart_stamp()
    if sys.platform.startswith("linux") and shutil.which("systemctl"):
        for unit in ("splitch-agent.service", "splitch-router.service"):
            rc, active, _ = _run(["systemctl", "--user", "is-active", unit], timeout=4.0)
            if rc == 0 and active == "active":
                rc2, _, _ = _run(["systemctl", "--user", "restart", unit], timeout=10.0)
                if rc2 == 0:
                    restarted.append(unit)
                    if unit == "splitch-agent.service":
                        agent_restarted = True
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            for unit in ("splitch-agent.service", "splitch-router.service"):
                if unit in restarted:
                    continue
                rc, active, _ = _run(["systemctl", "is-active", unit], timeout=4.0)
                if rc == 0 and active == "active":
                    rc2, _, _ = _run(["systemctl", "restart", unit], timeout=10.0)
                    if rc2 == 0:
                        restarted.append(f"system:{unit}")
                        if unit == "splitch-agent.service":
                            agent_restarted = True
    elif sys.platform == "darwin" and shutil.which("launchctl"):
        uid = os.getuid()
        for label in (
            "com.splitch.agent",
            "ai.splitch.agent",
            "com.splitch.router",
            "ai.splitch.router",
            "com.splitch.tray",
            "ai.splitch.tray",
        ):
            target = f"gui/{uid}/{label}"
            rc, _, _ = _run(["launchctl", "print", target], timeout=4.0)
            if rc == 0:
                rc2, _, _ = _run(["launchctl", "kickstart", "-k", target], timeout=10.0)
                if rc2 == 0:
                    restarted.append(label)
                    if label.endswith(".agent"):
                        agent_restarted = True
                    elif label.endswith(".tray"):
                        tray_restarted = True
    elif sys.platform == "win32":
        for win_task in _restart_win_scheduled_tasks():
            restarted.append(win_task)
            if win_task == "SplitchAgent":
                agent_restarted = True

    if not agent_restarted and _restart_detached_agent():
        restarted.append("splitch-agent")

    if not any("router" in r.lower() for r in restarted) and _restart_detached_process(
        default_data_root() / "router.pid",
        default_data_root() / "router_launch.json",
    ):
        restarted.append("splitch-router")

    # Also restart a running `splitch tray` process if not already managed/restarted via launchd
    if not tray_restarted and not os.getenv("PYTEST_CURRENT_TEST"):
        try:
            import signal as _signal

            import psutil as _psutil

            from backend.desktop.shortcuts import read_live_pid, start_tray_detached

            pid_file = default_data_root() / "tray.pid"
            tpid = read_live_pid(pid_file)
            if tpid is not None and tpid != os.getpid():
                if sys.platform == "win32":
                    stop_stamp = default_data_root() / "tray_stop.ts"
                    with contextlib.suppress(OSError):
                        stop_stamp.parent.mkdir(parents=True, exist_ok=True)
                        stop_stamp.write_text(f"{time.time():.6f}\n", encoding="utf-8")
                    try:
                        proc = _psutil.Process(tpid)
                        try:
                            proc.wait(timeout=2.5)
                        except _psutil.TimeoutExpired:
                            proc.terminate()
                            proc.wait(timeout=2.0)
                    except (_psutil.Error, OSError):
                        pass
                else:
                    try:
                        proc = _psutil.Process(tpid)
                        proc.send_signal(_signal.SIGTERM)
                        proc.wait(timeout=3.0)
                    except (_psutil.Error, OSError):
                        pass
                with contextlib.suppress(OSError):
                    pid_file.unlink(missing_ok=True)
                if start_tray_detached() is not None:
                    restarted.append("splitch-tray")
        except (ImportError, OSError):
            pass
    return restarted
