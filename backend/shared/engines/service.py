"""Persistent OS service installation for managed llama-server (systemd/launchd/Task Scheduler)."""

from __future__ import annotations

import contextlib
import os
import shutil
import sys
from pathlib import Path

from backend.router.config import default_data_root
from backend.shared.engines.common import _run_cmd, read_engine_meta
from backend.shared.engines.models import EngineActionResult


def install_llama_service(
    *,
    storage_path: str = "",
    host: str = "127.0.0.1",
    port: int = 8081,
    ctx_size: int = 32768,
    flash_attn: bool = True,
    models_max: int = 1,
    sleep_idle_seconds: int = 600,
    bin_dir: Path | None = None,
    start_now: bool = True,
) -> EngineActionResult:
    """Create/update a persistent llama-server user service (systemd on Linux, LaunchAgent on macOS)."""
    import plistlib
    import shlex

    data_root = default_data_root()
    meta = read_engine_meta()
    target_bin_dir = bin_dir or (
        data_root / "bin" if sys.platform == "win32" else Path.home() / ".local" / "bin"
    )
    default_shim = target_bin_dir / ("llama-server.cmd" if sys.platform == "win32" else "llama-server")
    meta_shim = str(meta.get("shim_path") or "").strip()
    if bin_dir is not None and default_shim.is_file():
        llama_bin = str(default_shim)
    elif meta_shim and Path(meta_shim).is_file():
        llama_bin = meta_shim
    elif default_shim.is_file():
        llama_bin = str(default_shim)
    else:
        llama_bin = shutil.which("llama-server") or ""
    if not llama_bin:
        return EngineActionResult(
            ok=False,
            engine="llama.cpp",
            action="install",
            error="No llama-server binary found. Run `splitch engine install llama.cpp` first.",
        )

    eff_storage = (
        storage_path.strip()
        or os.getenv("SPLITCH_STORAGE_PATH", "").strip()
        or str(data_root / "models")
    )
    storage_dir = Path(eff_storage).expanduser()
    kv_dir = storage_dir / ".splitch_kv_cache"
    cache_dir = data_root / "cache"
    log_dir = data_root / "logs"
    for d in (storage_dir, kv_dir, cache_dir, log_dir):
        d.mkdir(parents=True, exist_ok=True)

    exec_args = [
        llama_bin,
        "--host",
        host,
        "--port",
        str(port),
        "--models-dir",
        str(storage_dir),
        "--slot-save-path",
        str(kv_dir),
        "--models-max",
        str(models_max),
        "--sleep-idle-seconds",
        str(sleep_idle_seconds),
        "--ctx-size",
        str(ctx_size),
        "--cache-type-k",
        "q8_0",
        "--cache-type-v",
        "q8_0",
        "--fit",
        "on",
        "--flash-attn",
        "on" if flash_attn else "off",
    ]
    steps: list[str] = []

    if sys.platform.startswith("linux"):
        unit_dir = Path.home() / ".config" / "systemd" / "user"
        unit_dir.mkdir(parents=True, exist_ok=True)
        unit_file = unit_dir / "splitch-llama.service"
        mkdir_bin = shutil.which("mkdir") or "/usr/bin/mkdir"
        unit_txt = (
            "[Unit]\n"
            "Description=Splitch llama-server\n"
            "After=network-online.target\n\n"
            "[Service]\n"
            "Type=simple\n"
            f'Environment="LLAMA_CACHE={cache_dir}"\n'
            f"ExecStartPre={shlex.quote(mkdir_bin)} -p {shlex.quote(str(kv_dir))}\n"
            f"ExecStart={' '.join(shlex.quote(a) for a in exec_args)}\n"
            "Restart=on-failure\n"
            "RestartSec=5\n\n"
            "[Install]\n"
            "WantedBy=default.target\n"
        )
        unit_file.write_text(unit_txt, encoding="utf-8")
        steps.append(f"Wrote systemd user unit -> {unit_file}")
        if start_now and shutil.which("systemctl"):
            _run_cmd(["systemctl", "--user", "daemon-reload"], timeout=8.0)
            rc_en, _, err_en = _run_cmd(
                ["systemctl", "--user", "enable", "--now", "splitch-llama.service"],
                timeout=12.0,
            )
            if rc_en == 0:
                steps.append("Enabled and started splitch-llama.service")
            else:
                steps.append(f"systemctl enable --now returned {rc_en}: {err_en}")
        return EngineActionResult(
            ok=True,
            engine="llama.cpp",
            action="install",
            binary_path=llama_bin,
            shim_path=llama_bin,
            steps=steps,
        )

    if sys.platform == "darwin":
        agents_dir = Path.home() / "Library" / "LaunchAgents"
        agents_dir.mkdir(parents=True, exist_ok=True)
        plist_file = agents_dir / "com.splitch.llama.plist"
        plist_data = {
            "Label": "com.splitch.llama",
            "ProgramArguments": exec_args,
            "EnvironmentVariables": {
                "PATH": f"{target_bin_dir}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
                "LLAMA_CACHE": str(cache_dir),
            },
            "RunAtLoad": True,
            "KeepAlive": True,
            "StandardOutPath": str(log_dir / "com.splitch.llama.out.log"),
            "StandardErrorPath": str(log_dir / "com.splitch.llama.err.log"),
        }
        plist_file.write_bytes(plistlib.dumps(plist_data))
        with contextlib.suppress(OSError):
            plist_file.chmod(0o600)
        steps.append(f"Wrote LaunchAgent plist -> {plist_file}")
        if start_now and shutil.which("launchctl"):
            uid = os.getuid()
            _run_cmd(["launchctl", "bootout", f"gui/{uid}/com.splitch.llama"], timeout=6.0)
            rc_bs, _, err_bs = _run_cmd(
                ["launchctl", "bootstrap", f"gui/{uid}", str(plist_file)], timeout=8.0
            )
            if rc_bs == 0:
                _run_cmd(["launchctl", "kickstart", "-k", f"gui/{uid}/com.splitch.llama"], timeout=8.0)
                steps.append("Loaded and started com.splitch.llama")
            else:
                steps.append(f"launchctl bootstrap returned {rc_bs}: {err_bs}")
        return EngineActionResult(
            ok=True,
            engine="llama.cpp",
            action="install",
            binary_path=llama_bin,
            shim_path=llama_bin,
            steps=steps,
        )

    if sys.platform == "win32":
        task_name = "SplitchLlama"
        win_llama_log = log_dir / "llama-server.log"
        win_args = [*exec_args, "--log-file", str(win_llama_log)]
        # Resolve .cmd shim to concrete llama-server.exe so conhost --headless runs zero windows
        win_exe = win_args[0]
        if win_exe.lower().endswith(".cmd"):
            cand_exe = data_root / "engines" / "llama.cpp" / "llama-server.exe"
            if cand_exe.is_file():
                win_exe = str(cand_exe)
        conhost_exe = str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "conhost.exe")
        if Path(conhost_exe).is_file() and win_exe.lower().endswith(".exe"):
            task_exec = conhost_exe
            task_args_list = ["--headless", win_exe, *win_args[1:]]
        else:
            task_exec = win_exe
            task_args_list = win_args[1:]
        exec_cmd = " ".join(f'"{a}"' if " " in a else a for a in [task_exec, *task_args_list])
        ps_bin = shutil.which("powershell") or shutil.which("pwsh")
        if ps_bin:
            def _ps_esc(s: str) -> str:
                return s.replace("'", "''")

            args_str = " ".join(f'"{a}"' if " " in a else a for a in task_args_list)
            ps_script = (
                f"$action = New-ScheduledTaskAction -Execute '{_ps_esc(task_exec)}' "
                f"-Argument '{_ps_esc(args_str)}' -WorkingDirectory '{_ps_esc(str(default_data_root()))}'; "
                "$trigger = New-ScheduledTaskTrigger -AtLogOn; "
                "$settings = New-ScheduledTaskSettingsSet -Hidden -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries "
                "-RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit (New-TimeSpan -Seconds 0) "
                "-StartWhenAvailable; "
                f"Register-ScheduledTask -TaskName '{task_name}' -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null"
            )
            rc_t, _, err_t = _run_cmd(
                [ps_bin, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
                timeout=15.0,
            )
            if rc_t == 0:
                steps.append(f"Registered headless Windows Task Scheduler task '{task_name}' (ONLOGON + RestartCount=3)")
                if start_now:
                    rc_s, _, err_s = _run_cmd(["schtasks", "/Run", "/TN", task_name], timeout=8.0)
                    if rc_s == 0:
                        steps.append(f"Started scheduled task '{task_name}'")
                    else:
                        steps.append(f"schtasks /Run returned {rc_s}: {err_s}")
                return EngineActionResult(
                    ok=True,
                    engine="llama.cpp",
                    action="install",
                    binary_path=llama_bin,
                    shim_path=llama_bin,
                    steps=steps,
                )
            steps.append(f"PowerShell Register-ScheduledTask returned {rc_t}: {err_t}")
        # Fallback to schtasks.exe when PowerShell cmdlet is unavailable
        rc_fb, _, err_fb = _run_cmd(
            ["schtasks", "/Create", "/TN", task_name, "/TR", exec_cmd, "/SC", "ONLOGON", "/F"],
            timeout=10.0,
        )
        if rc_fb != 0:
            return EngineActionResult(
                ok=False,
                engine="llama.cpp",
                action="install",
                error=f"Failed to register Windows scheduled task '{task_name}': {err_fb}",
            )
        steps.append(f"Registered Windows Task Scheduler task '{task_name}' via schtasks")
        if start_now:
            _run_cmd(["schtasks", "/Run", "/TN", task_name], timeout=8.0)
        return EngineActionResult(
            ok=True,
            engine="llama.cpp",
            action="install",
            binary_path=llama_bin,
            shim_path=llama_bin,
            steps=steps,
        )

    return EngineActionResult(
        ok=False,
        engine="llama.cpp",
        action="install",
        error=f"install-service is not supported on platform '{sys.platform}' (use systemd on Linux, launchd on macOS, or Task Scheduler on Windows).",
    )
