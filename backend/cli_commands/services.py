"""Cross-platform OS service management and log viewing CLI commands."""

from __future__ import annotations

import argparse
import os
import shutil
import sys
import time
from pathlib import Path

from backend.router.config import default_data_root
from backend.shared.subproc import run_hidden


def _win_register_task(task_name: str, executable: str, arguments: str, cwd: str) -> tuple[bool, str]:
    """Register a per-user Windows Task Scheduler task with crash-restart policy."""
    ps_bin = shutil.which("powershell") or shutil.which("pwsh")
    if ps_bin:
        def _esc(s: str) -> str:
            return s.replace("'", "''")

        ps_script = (
            f"$action = New-ScheduledTaskAction -Execute '{_esc(executable)}' "
            f"-Argument '{_esc(arguments)}' -WorkingDirectory '{_esc(cwd)}'; "
            "$trigger = New-ScheduledTaskTrigger -AtLogOn; "
            "$settings = New-ScheduledTaskSettingsSet -Hidden -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries "
            "-RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit (New-TimeSpan -Seconds 0) "
            "-StartWhenAvailable; "
            f"Register-ScheduledTask -TaskName '{task_name}' -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null"
        )
        proc = run_hidden(
            [ps_bin, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15.0,
            check=False,
        )
        if proc.returncode == 0:
            return True, f"Registered Task Scheduler task '{task_name}' (ONLOGON + RestartCount=3)"
    tr = f'"{executable}" {arguments}'.strip()
    proc2 = run_hidden(
        ["schtasks", "/Create", "/TN", task_name, "/TR", tr, "/SC", "ONLOGON", "/F"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10.0,
        check=False,
    )
    if proc2.returncode == 0:
        return True, f"Registered Task Scheduler task '{task_name}'"
    return False, (proc2.stderr or proc2.stdout or "schtasks failed").strip()


def _cmd_service(args: argparse.Namespace) -> int:
    """Unified cross-platform persistent background service management."""
    action = args.service_cmd
    target = getattr(args, "target", "all") or "all"
    data_root = default_data_root()
    roles = ["router", "agent", "llama"] if target == "all" else [target]

    if sys.platform == "win32":
        task_map = {"router": "SplitchRouter", "agent": "SplitchAgent", "llama": "SplitchLlama"}
        py_exe = sys.executable
        if Path(py_exe).name.lower() == "python.exe":
            sib = Path(py_exe).with_name("pythonw.exe")
            if sib.is_file():
                py_exe = str(sib)
        if action == "install":
            for r in roles:
                if r == "llama":
                    from backend.shared.engines import install_llama_service

                    res = install_llama_service(start_now=False)
                    print(f"  [{'ok' if res.ok else 'err'}] llama: {res.steps[-1] if res.steps else res.error}")
                    continue
                cli_args = f"-m backend.cli {r}"
                ok, msg = _win_register_task(task_map[r], py_exe, cli_args, str(data_root))
                print(f"  [{'ok' if ok else 'err'}] {r}: {msg}")
                if not ok:
                    return 1
            return 0
        if action == "uninstall":
            for r in roles:
                tn = task_map[r]
                run_hidden(["schtasks", "/End", "/TN", tn], capture_output=True, timeout=6.0, check=False)
                run_hidden(["schtasks", "/Delete", "/TN", tn, "/F"], capture_output=True, timeout=6.0, check=False)
                print(f"  [ok] Removed scheduled task '{tn}'")
            return 0
        if action == "restart":
            for r in roles:
                tn = task_map[r]
                run_hidden(["schtasks", "/End", "/TN", tn], capture_output=True, timeout=6.0, check=False)
                proc = run_hidden(["schtasks", "/Run", "/TN", tn], capture_output=True, text=True, timeout=8.0, check=False)
                print(f"  [{'ok' if proc.returncode == 0 else 'warn'}] Restarted '{tn}'")
            return 0
        if action == "status":
            for r in roles:
                tn = task_map[r]
                proc = run_hidden(
                    ["schtasks", "/Query", "/TN", tn, "/FO", "CSV", "/NH"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=6.0,
                    check=False,
                )
                state = proc.stdout.strip() if proc.returncode == 0 else "not installed"
                print(f"  {r:<8} {tn:<16} {state}")
            return 0

    if sys.platform.startswith("linux") and shutil.which("systemctl"):
        unit_map = {
            "router": "splitch-router.service",
            "agent": "splitch-agent.service",
            "llama": "splitch-llama.service",
        }
        if action == "status":
            for r in roles:
                u = unit_map[r]
                proc = run_hidden(["systemctl", "--user", "is-active", u], capture_output=True, text=True, timeout=4.0, check=False)
                print(f"  {r:<8} {u:<24} {(proc.stdout or 'inactive').strip()}")
            return 0
        if action == "restart":
            for r in roles:
                u = unit_map[r]
                proc = run_hidden(["systemctl", "--user", "restart", u], capture_output=True, text=True, timeout=10.0, check=False)
                print(f"  [{'ok' if proc.returncode == 0 else 'warn'}] {u}")
            return 0
        if action == "install" and target in ("all", "llama"):
            from backend.shared.engines import install_llama_service

            res = install_llama_service(start_now=False)
            print(f"  [{'ok' if res.ok else 'err'}] llama: {res.steps[-1] if res.steps else res.error}")
            return 0 if res.ok else 1
        print(f"[splitch] Use install.sh --install-service or systemctl --user for '{action}' on Linux.")
        return 0

    if sys.platform == "darwin":
        label_map = {"router": "com.splitch.router", "agent": "com.splitch.agent", "llama": "com.splitch.llama"}
        uid = os.getuid()
        for r in roles:
            lbl = label_map[r]
            if action == "status":
                proc = run_hidden(["launchctl", "print", f"gui/{uid}/{lbl}"], capture_output=True, text=True, timeout=4.0, check=False)
                print(f"  {r:<8} {lbl:<22} {'loaded' if proc.returncode == 0 else 'not loaded'}")
            elif action == "restart":
                proc = run_hidden(["launchctl", "kickstart", "-k", f"gui/{uid}/{lbl}"], capture_output=True, text=True, timeout=8.0, check=False)
                print(f"  [{'ok' if proc.returncode == 0 else 'warn'}] {lbl}")
        return 0

    print(f"[splitch] service '{action}' is not supported on platform '{sys.platform}'.", file=sys.stderr)
    return 1


def _cmd_logs(args: argparse.Namespace) -> int:
    """View Splitch component logs (`router`, `agent`, `llama`, `tray`) across OSes."""
    target = args.target
    lines = max(1, int(args.tail))
    follow = bool(args.follow)
    log_name_map = {
        "router": "router.log",
        "agent": "agent.log",
        "llama": "llama-server.log",
        "tray": "tray.log",
    }
    log_path = default_data_root() / "logs" / log_name_map[target]

    if sys.platform.startswith("linux") and shutil.which("journalctl") and not log_path.is_file():
        unit = {"router": "splitch-router", "agent": "splitch-agent", "llama": "splitch-llama"}.get(target)
        if unit:
            cmd = ["journalctl", "--user", "-u", unit, "-n", str(lines), "--no-pager"]
            if follow:
                cmd.append("-f")
            return run_hidden(cmd, check=False).returncode

    if not log_path.is_file():
        print(f"[splitch] No log file found at {log_path}")
        return 0

    content = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    for line in content[-lines:]:
        print(line)
    if follow:
        try:
            with log_path.open("r", encoding="utf-8", errors="replace") as fh:
                fh.seek(0, os.SEEK_END)
                while True:
                    line = fh.readline()
                    if line:
                        print(line, end="", flush=True)
                    else:
                        time.sleep(0.35)
        except KeyboardInterrupt:
            pass
    return 0
