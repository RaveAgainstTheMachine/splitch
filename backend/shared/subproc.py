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


def popen_hidden(*args: Any, **kwargs: Any) -> subprocess.Popen[Any]:
    """Execute `subprocess.Popen` with hidden console flags on Windows."""
    return subprocess.Popen(
        *args,
        **_merge_win_kwargs(kwargs, is_real_posix_call=(subprocess.Popen is _REAL_SUBPROCESS_POPEN)),
    )
