"""
Cross-platform subprocess helpers that suppress flashing console windows on Windows.

On Windows (`win32`), spawning child processes (`git`, `nvidia-smi`, `llama-server`,
`powershell`, etc.) from a GUI/tray host (`pythonw.exe`) or background service pops a
visible `cmd.exe` window unless `CREATE_NO_WINDOW` and `STARTF_USESHOWWINDOW` are set.
Every `subprocess.run` / `subprocess.Popen` call in `backend/` must go through these
helpers (enforced by `tests/test_windows_hardening.py`).
"""

from __future__ import annotations

import os
import subprocess
import sys
from typing import Any

_REAL_SUBPROCESS_RUN = subprocess.run
_REAL_SUBPROCESS_POPEN = subprocess.Popen


def win_subprocess_kwargs() -> dict[str, Any]:
    """Return kwargs that hide console windows on Windows; `{}` elsewhere."""
    if sys.platform != "win32":
        return {}
    create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    kwargs: dict[str, Any] = {"creationflags": create_no_window}
    startupinfo_cls = getattr(subprocess, "STARTUPINFO", None)
    if startupinfo_cls is not None:
        si = startupinfo_cls()
        si.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 1)
        si.wShowWindow = 0  # SW_HIDE
        kwargs["startupinfo"] = si
    return kwargs


def _merge_win_kwargs(kwargs: dict[str, Any], *, is_real_posix_call: bool = False) -> dict[str, Any]:
    if is_real_posix_call and os.name != "nt":
        return kwargs
    win_kw = win_subprocess_kwargs()
    if not win_kw:
        return kwargs
    merged = dict(kwargs)
    if "creationflags" in win_kw:
        merged["creationflags"] = int(merged.get("creationflags") or 0) | int(win_kw["creationflags"])
    if "startupinfo" in win_kw and "startupinfo" not in merged:
        merged["startupinfo"] = win_kw["startupinfo"]
    return merged


def run_hidden(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
    """Execute `subprocess.run` with hidden console flags on Windows."""
    merged = _merge_win_kwargs(kwargs, is_real_posix_call=(subprocess.run is _REAL_SUBPROCESS_RUN))
    merged.setdefault("check", False)
    return subprocess.run(*args, **merged)  # noqa: PLW1510


def win_async_subprocess_kwargs() -> dict[str, Any]:
    """Return kwargs for `asyncio.create_subprocess_exec` that hide console windows on Windows."""
    if sys.platform != "win32":
        return {}
    return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}


def attach_to_kill_on_close_job(pids: list[int]) -> int | None:
    """Bind child PIDs to a Win32 Job Object with `KILL_ON_JOB_CLOSE` on Windows.

    Returns the open Job handle (caller must keep it alive until shutdown, or let OS close it
    on process exit to auto-terminate bound children). Returns `None` on non-Windows or error.
    """
    if sys.platform != "win32" or not pids:
        return None
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        h_job = kernel32.CreateJobObjectW(None, None)
        if not h_job:
            return None

        class _IO_COUNTERS(ctypes.Structure):
            _fields_ = [(f, ctypes.c_uint64) for f in ("r", "w", "o", "rt", "wt", "ot")]

        class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
                ("IoInfo", _IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
        JobObjectExtendedLimitInformation = 9
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        kernel32.SetInformationJobObject(
            h_job,
            JobObjectExtendedLimitInformation,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        PROCESS_SET_QUOTA = 0x0100
        PROCESS_TERMINATE = 0x0001
        for pid in pids:
            h_proc = kernel32.OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE, False, int(pid))
            if h_proc:
                try:
                    kernel32.AssignProcessToJobObject(h_job, h_proc)
                finally:
                    kernel32.CloseHandle(h_proc)
        return int(h_job)
    except (OSError, AttributeError, ValueError, RuntimeError):
        return None


def popen_hidden(*args: Any, **kwargs: Any) -> subprocess.Popen[Any]:
    """Execute `subprocess.Popen` with hidden console flags on Windows."""
    return subprocess.Popen(
        *args,
        **_merge_win_kwargs(kwargs, is_real_posix_call=(subprocess.Popen is _REAL_SUBPROCESS_POPEN)),
    )
