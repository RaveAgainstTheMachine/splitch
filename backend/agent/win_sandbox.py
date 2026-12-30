"""
Windows OS-level command sandboxing for `splitch-agent` (`run_command`).

Two isolation backends:
  1. Primary (zero prereqs, Windows 10/11 Home & Pro): Native Win32 AppContainer +
     Win32 Job Object (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`).
     - Kernel blocks all reads/writes outside explicitly ACL-granted `WORKSPACE_ROOT`
       (so `%USERPROFILE%`, `.ssh`, browser profiles, and Splitch vault are inaccessible).
     - Kernel blocks all outbound TCP/UDP sockets unless `allow_net=True` grants
       `WinCapabilityInternetClientSid`.
  2. Fallback / opt-in (`SPLITCH_CMD_SANDBOX=wsl-bwrap`): Delegates to WSL2 + Linux `bwrap`
     for systems with WSL2 already installed.
"""

from __future__ import annotations

import contextlib
import ctypes
import ctypes.wintypes as wt
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

from backend.shared.models import ToolExecResponse
from backend.shared.subproc import run_hidden

APPCONTAINER_PROFILE_NAME = "Splitch.WorkspaceSandbox"
APPCONTAINER_DISPLAY_NAME = "Splitch Workspace Sandbox"
APPCONTAINER_DESCRIPTION = "Isolated AppContainer for Splitch agent workspace commands"

MAX_CMD_STDOUT_BYTES = 64 * 1024
MAX_CMD_DRAIN_BYTES = 4 * 1024 * 1024
MAX_CMD_OUTPUT_CHARS = 12_000

_APPCONTAINER_PROBE_CACHE: bool | None = None
_WSL_BWRAP_PROBE_CACHE: bool | None = None
_GRANTED_WORKSPACES: set[str] = set()

_WIN_DRIVE_RE = re.compile(r"^([A-Za-z]):[\\/](.*)$")


def reset_win_sandbox_caches() -> None:
    global _APPCONTAINER_PROBE_CACHE, _WSL_BWRAP_PROBE_CACHE
    _APPCONTAINER_PROBE_CACHE = None
    _WSL_BWRAP_PROBE_CACHE = None
    _GRANTED_WORKSPACES.clear()


def win_path_to_wsl(path: Path | str) -> str:
    """Convert a Windows path (`C:\\Users\\alice\\repo`) into a WSL mount path (`/mnt/c/Users/alice/repo`)."""
    raw = str(path).strip()
    m = _WIN_DRIVE_RE.match(raw)
    if m:
        drive = m.group(1).lower()
        rest = m.group(2).replace("\\", "/").lstrip("/")
        return f"/mnt/{drive}/{rest}" if rest else f"/mnt/{drive}"
    if len(raw) == 2 and raw[1] == ":" and raw[0].isalpha():
        return f"/mnt/{raw[0].lower()}"
    return raw.replace("\\", "/")


def build_wsl_bwrap_argv(
    cmd: str,
    ws_root: Path,
    cwd: Path,
    *,
    allow_net: bool = False,
    wsl_bin: str = "wsl.exe",
) -> list[str]:
    """Build a `wsl.exe -- bwrap ...` command mirroring Linux `bwrap` workspace isolation."""
    wsl_ws = win_path_to_wsl(ws_root)
    wsl_cwd = win_path_to_wsl(cwd)
    argv = [
        wsl_bin,
        "--",
        "bwrap",
        "--ro-bind",
        "/",
        "/",
        "--dev",
        "/dev",
        "--proc",
        "/proc",
        "--tmpfs",
        "/tmp",
        "--tmpfs",
        "/root",
        "--tmpfs",
        "/home",
        "--tmpfs",
        "/mnt",
        "--bind",
        wsl_ws,
        wsl_ws,
    ]
    ws_resolved = ws_root.resolve()
    for rel in (
        ".ssh",
        ".aws",
        ".gnupg",
        "AppData/Local/splitch",
        "AppData/Roaming/splitch",
    ):
        sens = ws_resolved / rel
        if sens.exists() and sens.is_dir():
            argv.extend(["--tmpfs", win_path_to_wsl(sens)])
    if (ws_root / ".git").exists():
        wsl_git = win_path_to_wsl(ws_root / ".git")
        argv.extend(["--ro-bind", wsl_git, wsl_git])
    argv.extend([
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
        "--cap-drop",
        "ALL",
        "--chdir",
        wsl_cwd,
        "--die-with-parent",
    ])
    if not allow_net:
        argv.append("--unshare-net")
    argv.extend(["--", "/bin/sh", "-c", cmd])
    return argv


def probe_wsl_bwrap_works() -> bool:
    """Return True on Windows when `wsl.exe` is installed and has `bwrap` available."""
    global _WSL_BWRAP_PROBE_CACHE
    if _WSL_BWRAP_PROBE_CACHE is not None:
        return _WSL_BWRAP_PROBE_CACHE
    if sys.platform != "win32":
        _WSL_BWRAP_PROBE_CACHE = False
        return False
    wsl = shutil.which("wsl") or shutil.which("wsl.exe")
    if not wsl:
        _WSL_BWRAP_PROBE_CACHE = False
        return False
    try:
        proc = run_hidden(
            [wsl, "--", "which", "bwrap"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=4.0,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
        )
        _WSL_BWRAP_PROBE_CACHE = proc.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        _WSL_BWRAP_PROBE_CACHE = False
    return _WSL_BWRAP_PROBE_CACHE


# ── Native Win32 AppContainer + Job Object Implementation ───────────────────

_PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES = 0x00020009
_EXTENDED_STARTUPINFO_PRESENT = 0x00080000
_CREATE_UNICODE_ENVIRONMENT = 0x00000400
_CREATE_NO_WINDOW = 0x08000000
_CREATE_SUSPENDED = 0x00000004
_STARTF_USESTDHANDLES = 0x00000100
_HANDLE_FLAG_INHERIT = 0x00000001
_JOB_OBJECT_EXTENDED_LIMIT_INFO = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_SE_GROUP_ENABLED = 0x00000004
_WIN_CAPABILITY_INTERNET_CLIENT_SID = 78
_WAIT_TIMEOUT = 0x00000102
_ERROR_ALREADY_EXISTS_HRESULT = -2147024713  # 0x800700B7


def _build_win32_env_block(env: Mapping[str, str]) -> ctypes.Array[ctypes.c_wchar]:
    """Encode a scrubbed environment mapping as a sorted, double-null-terminated Win32 block."""
    from backend.agent.tools import build_scrubbed_sandbox_env

    scrubbed = build_scrubbed_sandbox_env(env)
    items = sorted(scrubbed.items(), key=lambda kv: kv[0].casefold())
    raw = "".join(f"{k}={v}\0" for k, v in items) + "\0"
    return ctypes.create_unicode_buffer(raw, len(raw))


class _SID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wt.DWORD)]


class _SECURITY_CAPABILITIES(ctypes.Structure):
    _fields_ = [
        ("AppContainerSid", ctypes.c_void_p),
        ("Capabilities", ctypes.POINTER(_SID_AND_ATTRIBUTES)),
        ("CapabilityCount", wt.DWORD),
        ("Reserved", wt.DWORD),
    ]


class _SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("nLength", wt.DWORD),
        ("lpSecurityDescriptor", ctypes.c_void_p),
        ("bInheritHandle", wt.BOOL),
    ]


class _STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", wt.DWORD),
        ("lpReserved", wt.LPWSTR),
        ("lpDesktop", wt.LPWSTR),
        ("lpTitle", wt.LPWSTR),
        ("dwX", wt.DWORD),
        ("dwY", wt.DWORD),
        ("dwXSize", wt.DWORD),
        ("dwYSize", wt.DWORD),
        ("dwXCountChars", wt.DWORD),
        ("dwYCountChars", wt.DWORD),
        ("dwFillAttribute", wt.DWORD),
        ("dwFlags", wt.DWORD),
        ("wShowWindow", wt.WORD),
        ("cbReserved2", wt.WORD),
        ("lpReserved2", ctypes.POINTER(ctypes.c_byte)),
        ("hStdInput", wt.HANDLE),
        ("hStdOutput", wt.HANDLE),
        ("hStdError", wt.HANDLE),
    ]


class _STARTUPINFOEXW(ctypes.Structure):
    _fields_ = [
        ("StartupInfo", _STARTUPINFOW),
        ("lpAttributeList", ctypes.c_void_p),
    ]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", wt.HANDLE),
        ("hThread", wt.HANDLE),
        ("dwProcessId", wt.DWORD),
        ("dwThreadId", wt.DWORD),
    ]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wt.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wt.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wt.DWORD),
        ("SchedulingClass", wt.DWORD),
    ]


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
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


def _get_or_create_appcontainer_sid() -> tuple[ctypes.c_void_p, str]:
    """Ensure Splitch's Win32 AppContainer profile exists and return `(sid_ptr, sid_string)`."""
    userenv = ctypes.WinDLL("userenv", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    userenv.CreateAppContainerProfile.argtypes = [
        wt.LPCWSTR,
        wt.LPCWSTR,
        wt.LPCWSTR,
        ctypes.c_void_p,
        wt.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    userenv.CreateAppContainerProfile.restype = ctypes.c_long

    userenv.DeriveAppContainerSidFromAppContainerName.argtypes = [
        wt.LPCWSTR,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    userenv.DeriveAppContainerSidFromAppContainerName.restype = ctypes.c_long

    sid_ptr = ctypes.c_void_p()
    hr = userenv.CreateAppContainerProfile(
        APPCONTAINER_PROFILE_NAME,
        APPCONTAINER_DISPLAY_NAME,
        APPCONTAINER_DESCRIPTION,
        None,
        0,
        ctypes.byref(sid_ptr),
    )
    if hr != 0:
        if hr == _ERROR_ALREADY_EXISTS_HRESULT:
            hr2 = userenv.DeriveAppContainerSidFromAppContainerName(
                APPCONTAINER_PROFILE_NAME,
                ctypes.byref(sid_ptr),
            )
            if hr2 != 0 or not sid_ptr.value:
                raise OSError(f"DeriveAppContainerSidFromAppContainerName failed: 0x{hr2 & 0xFFFFFFFF:08x}")
        else:
            raise OSError(f"CreateAppContainerProfile failed: 0x{hr & 0xFFFFFFFF:08x}")

    advapi32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wt.LPWSTR)]
    advapi32.ConvertSidToStringSidW.restype = wt.BOOL
    advapi32.FreeSid.argtypes = [ctypes.c_void_p]
    advapi32.FreeSid.restype = ctypes.c_void_p
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]

    str_ptr = wt.LPWSTR()
    if not advapi32.ConvertSidToStringSidW(sid_ptr, ctypes.byref(str_ptr)):
        advapi32.FreeSid(sid_ptr)
        raise OSError(f"ConvertSidToStringSidW failed: {ctypes.get_last_error()}")
    try:
        sid_str = str(str_ptr.value)
    finally:
        kernel32.LocalFree(str_ptr)
    return sid_ptr, sid_str


def probe_appcontainer_works() -> bool:
    """Return True on Windows if Win32 AppContainer profile creation/derivation succeeds."""
    global _APPCONTAINER_PROBE_CACHE
    if _APPCONTAINER_PROBE_CACHE is not None:
        return _APPCONTAINER_PROBE_CACHE
    if sys.platform != "win32":
        _APPCONTAINER_PROBE_CACHE = False
        return False
    try:
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        advapi32.FreeSid.argtypes = [ctypes.c_void_p]
        advapi32.FreeSid.restype = ctypes.c_void_p
        sid_ptr, sid_str = _get_or_create_appcontainer_sid()
        if sid_ptr.value:
            advapi32.FreeSid(sid_ptr)
        _APPCONTAINER_PROBE_CACHE = bool(sid_str.startswith("S-1-15-2-"))
    except (OSError, AttributeError):
        _APPCONTAINER_PROBE_CACHE = False
    return _APPCONTAINER_PROBE_CACHE


def _ensure_workspace_acl(ws_root: Path, sid_str: str) -> None:
    """Grant AppContainer SID modify access only on `ws_root`, keeping `.git` read-only. Fail closed."""
    ws_str = str(ws_root.resolve())
    cache_key = f"{sid_str}:{ws_str.lower()}"
    if cache_key in _GRANTED_WORKSPACES:
        return
    icacls = shutil.which("icacls") or "icacls.exe"
    cflags = _CREATE_NO_WINDOW if sys.platform == "win32" else 0
    try:
        grant_proc = run_hidden(
            [icacls, ws_str, "/grant", f"*{sid_str}:(OI)(CI)M", "/Q"],
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
            creationflags=cflags,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise OSError(f"icacls /grant failed for '{ws_str}': {exc}") from exc
    if grant_proc.returncode != 0:
        err = (grant_proc.stderr or grant_proc.stdout or "").strip()[:300]
        raise OSError(
            f"icacls /grant failed (exit {grant_proc.returncode}) for '{ws_str}': {err}"
        )
    # Explicitly deny sensitive credential/vault directories inside ws_root (e.g. when ws_root is %USERPROFILE%).
    ws_resolved = ws_root.resolve()
    sensitive_dirs: list[Path] = [
        ws_resolved / ".ssh",
        ws_resolved / ".aws",
        ws_resolved / ".gnupg",
        ws_resolved / "AppData" / "Local" / "splitch",
        ws_resolved / "AppData" / "Roaming" / "splitch",
    ]
    for sdir in sensitive_dirs:
        if sdir.exists() and sdir.is_dir():
            try:
                sdeny_proc = run_hidden(
                    [icacls, str(sdir), "/deny", f"*{sid_str}:(OI)(CI)F", "/Q"],
                    capture_output=True,
                    text=True,
                    timeout=10.0,
                    check=False,
                    creationflags=cflags,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise OSError(f"icacls /deny failed for sensitive dir '{sdir}': {exc}") from exc
            if sdeny_proc.returncode != 0:
                err = (sdeny_proc.stderr or sdeny_proc.stdout or "").strip()[:300]
                raise OSError(
                    f"icacls /deny failed (exit {sdeny_proc.returncode}) for sensitive dir '{sdir}': {err}"
                )

    # Grant read+execute on Python/venv toolchain directories so sandboxed commands can run python/pytest/uv.
    for tc_dir in {Path(sys.prefix).resolve(), Path(sys.base_prefix).resolve()}:
        if tc_dir.exists() and tc_dir.is_dir():
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                run_hidden(
                    [icacls, str(tc_dir), "/grant", f"*{sid_str}:(OI)(CI)RX", "/Q"],
                    capture_output=True,
                    text=True,
                    timeout=10.0,
                    check=False,
                    creationflags=cflags,
                )

    git_dir = ws_resolved / ".git"
    if git_dir.exists():
        # In git worktrees (Swarm), `.git` is a file — (OI)(CI) inheritance flags fail on files.
        deny_spec = f"*{sid_str}:(OI)(CI)(W,D)" if git_dir.is_dir() else f"*{sid_str}:(W,D)"
        try:
            deny_proc = run_hidden(
                [icacls, str(git_dir), "/deny", deny_spec, "/Q"],
                capture_output=True,
                text=True,
                timeout=10.0,
                check=False,
                creationflags=cflags,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise OSError(f"icacls /deny failed for '{git_dir}': {exc}") from exc
        if deny_proc.returncode != 0:
            err = (deny_proc.stderr or deny_proc.stdout or "").strip()[:300]
            raise OSError(
                f"icacls /deny failed (exit {deny_proc.returncode}) for '{git_dir}': {err}"
            )
    _GRANTED_WORKSPACES.add(cache_key)


def run_in_appcontainer(
    cmd: str,
    ws_root: Path,
    cwd: Path,
    *,
    timeout_s: float = 20.0,
    allow_net: bool = False,
) -> ToolExecResponse:
    """Execute `cmd` inside a native Win32 AppContainer + Job Object with bounded output & timeout."""
    sandbox_label = "appcontainer+net" if allow_net else "appcontainer"
    if sys.platform != "win32":
        return ToolExecResponse(
            ok=False,
            output="Win32 AppContainer sandbox is only available on Windows.",
            exit_code=1,
            sandbox="error",
        )

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

    # Explicit 64-bit-safe argtypes/restype so HANDLEs are never truncated to 32-bit c_int
    kernel32.CreatePipe.argtypes = [
        ctypes.POINTER(wt.HANDLE),
        ctypes.POINTER(wt.HANDLE),
        ctypes.POINTER(_SECURITY_ATTRIBUTES),
        wt.DWORD,
    ]
    kernel32.CreatePipe.restype = wt.BOOL
    kernel32.SetHandleInformation.argtypes = [wt.HANDLE, wt.DWORD, wt.DWORD]
    kernel32.SetHandleInformation.restype = wt.BOOL
    kernel32.InitializeProcThreadAttributeList.argtypes = [
        ctypes.c_void_p,
        wt.DWORD,
        wt.DWORD,
        ctypes.POINTER(ctypes.c_size_t),
    ]
    kernel32.InitializeProcThreadAttributeList.restype = wt.BOOL
    kernel32.UpdateProcThreadAttribute.argtypes = [
        ctypes.c_void_p,
        wt.DWORD,
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    kernel32.UpdateProcThreadAttribute.restype = wt.BOOL
    kernel32.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
    kernel32.DeleteProcThreadAttributeList.restype = None
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wt.LPCWSTR]
    kernel32.CreateJobObjectW.restype = wt.HANDLE
    kernel32.SetInformationJobObject.argtypes = [wt.HANDLE, wt.INT, ctypes.c_void_p, wt.DWORD]
    kernel32.SetInformationJobObject.restype = wt.BOOL
    kernel32.CreateProcessW.argtypes = [
        wt.LPCWSTR,
        wt.LPWSTR,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wt.BOOL,
        wt.DWORD,
        ctypes.c_void_p,
        wt.LPCWSTR,
        ctypes.c_void_p,
        ctypes.POINTER(_PROCESS_INFORMATION),
    ]
    kernel32.CreateProcessW.restype = wt.BOOL
    kernel32.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]
    kernel32.AssignProcessToJobObject.restype = wt.BOOL
    kernel32.ResumeThread.argtypes = [wt.HANDLE]
    kernel32.ResumeThread.restype = wt.DWORD
    kernel32.PeekNamedPipe.argtypes = [
        wt.HANDLE,
        ctypes.c_void_p,
        wt.DWORD,
        ctypes.c_void_p,
        ctypes.POINTER(wt.DWORD),
        ctypes.c_void_p,
    ]
    kernel32.PeekNamedPipe.restype = wt.BOOL
    kernel32.ReadFile.argtypes = [
        wt.HANDLE,
        ctypes.c_void_p,
        wt.DWORD,
        ctypes.POINTER(wt.DWORD),
        ctypes.c_void_p,
    ]
    kernel32.ReadFile.restype = wt.BOOL
    kernel32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
    kernel32.WaitForSingleObject.restype = wt.DWORD
    kernel32.TerminateJobObject.argtypes = [wt.HANDLE, wt.UINT]
    kernel32.TerminateJobObject.restype = wt.BOOL
    kernel32.TerminateProcess.argtypes = [wt.HANDLE, wt.UINT]
    kernel32.TerminateProcess.restype = wt.BOOL
    kernel32.GetExitCodeProcess.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
    kernel32.GetExitCodeProcess.restype = wt.BOOL
    kernel32.CloseHandle.argtypes = [wt.HANDLE]
    kernel32.CloseHandle.restype = wt.BOOL
    advapi32.FreeSid.argtypes = [ctypes.c_void_p]
    advapi32.FreeSid.restype = ctypes.c_void_p

    sid_ptr: ctypes.c_void_p | None = None
    inet_sid_buf: ctypes.Array[ctypes.c_byte] | None = None
    h_read = wt.HANDLE()
    h_write = wt.HANDLE()
    h_job = wt.HANDLE()
    pi = _PROCESS_INFORMATION()
    attr_buf: ctypes.Array[ctypes.c_byte] | None = None
    attr_inited = False

    try:
        sid_ptr, sid_str = _get_or_create_appcontainer_sid()
        _ensure_workspace_acl(ws_root, sid_str)

        caps = _SECURITY_CAPABILITIES()
        caps.AppContainerSid = sid_ptr
        if allow_net:
            cb_sid = wt.DWORD(68)
            inet_sid_buf = (ctypes.c_byte * 68)()
            advapi32.CreateWellKnownSid.argtypes = [
                wt.DWORD,
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.POINTER(wt.DWORD),
            ]
            advapi32.CreateWellKnownSid.restype = wt.BOOL
            if not advapi32.CreateWellKnownSid(
                _WIN_CAPABILITY_INTERNET_CLIENT_SID, None, inet_sid_buf, ctypes.byref(cb_sid)
            ):
                raise OSError(f"CreateWellKnownSid failed: {ctypes.get_last_error()}")
            cap_arr = (_SID_AND_ATTRIBUTES * 1)()
            cap_arr[0].Sid = ctypes.cast(inet_sid_buf, ctypes.c_void_p)
            cap_arr[0].Attributes = _SE_GROUP_ENABLED
            caps.Capabilities = cap_arr
            caps.CapabilityCount = 1
        else:
            caps.Capabilities = None
            caps.CapabilityCount = 0

        # Create inheritable stdout/stderr pipe
        sa = _SECURITY_ATTRIBUTES()
        sa.nLength = ctypes.sizeof(_SECURITY_ATTRIBUTES)
        sa.lpSecurityDescriptor = None
        sa.bInheritHandle = True
        if not kernel32.CreatePipe(ctypes.byref(h_read), ctypes.byref(h_write), ctypes.byref(sa), 0):
            raise OSError(f"CreatePipe failed: {ctypes.get_last_error()}")
        kernel32.SetHandleInformation(h_read, _HANDLE_FLAG_INHERIT, 0)

        # Initialize proc thread attribute list with SECURITY_CAPABILITIES
        attr_size = ctypes.c_size_t(0)
        kernel32.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(attr_size))
        attr_buf = (ctypes.c_byte * attr_size.value)()
        if not kernel32.InitializeProcThreadAttributeList(attr_buf, 1, 0, ctypes.byref(attr_size)):
            raise OSError(f"InitializeProcThreadAttributeList failed: {ctypes.get_last_error()}")
        attr_inited = True

        if not kernel32.UpdateProcThreadAttribute(
            attr_buf,
            0,
            _PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES,
            ctypes.byref(caps),
            ctypes.sizeof(caps),
            None,
            None,
        ):
            raise OSError(f"UpdateProcThreadAttribute failed: {ctypes.get_last_error()}")

        # Create Job Object with KILL_ON_JOB_CLOSE so child trees never leak on timeout
        h_job = kernel32.CreateJobObjectW(None, None)
        if not h_job:
            raise OSError(f"CreateJobObjectW failed: {ctypes.get_last_error()}")
        jinfo = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        jinfo.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel32.SetInformationJobObject(
            h_job, _JOB_OBJECT_EXTENDED_LIMIT_INFO, ctypes.byref(jinfo), ctypes.sizeof(jinfo)
        ):
            raise OSError(f"SetInformationJobObject failed: {ctypes.get_last_error()}")

        si = _STARTUPINFOEXW()
        si.StartupInfo.cb = ctypes.sizeof(_STARTUPINFOEXW)
        si.StartupInfo.dwFlags = _STARTF_USESTDHANDLES
        si.StartupInfo.hStdInput = None
        si.StartupInfo.hStdOutput = h_write
        si.StartupInfo.hStdError = h_write
        si.lpAttributeList = ctypes.cast(attr_buf, ctypes.c_void_p)

        env_block = _build_win32_env_block(os.environ)

        comspec = os.environ.get("COMSPEC", r"C:\Windows\System32\cmd.exe")
        cmd_line = ctypes.create_unicode_buffer(f'"{comspec}" /d /s /c "{cmd}"')

        ok = kernel32.CreateProcessW(
            None,
            cmd_line,
            None,
            None,
            True,
            _EXTENDED_STARTUPINFO_PRESENT
            | _CREATE_NO_WINDOW
            | _CREATE_SUSPENDED
            | _CREATE_UNICODE_ENVIRONMENT,
            ctypes.cast(env_block, ctypes.c_void_p),
            str(cwd.resolve()),
            ctypes.byref(si),
            ctypes.byref(pi),
        )
        if not ok:
            raise OSError(f"CreateProcessW (AppContainer) failed: {ctypes.get_last_error()}")

        if not kernel32.AssignProcessToJobObject(h_job, pi.hProcess):
            term_err = ""
            if not kernel32.TerminateProcess(pi.hProcess, 1):
                term_err = f" (cleanup terminate failed: {ctypes.get_last_error()})"
            raise OSError(f"AssignProcessToJobObject failed: {ctypes.get_last_error()}{term_err}")
        if kernel32.ResumeThread(pi.hThread) == 0xFFFFFFFF:
            term_err = ""
            if not kernel32.TerminateJobObject(h_job, 1) and not kernel32.TerminateProcess(
                pi.hProcess, 1
            ):
                term_err = f" (cleanup terminate failed: {ctypes.get_last_error()})"
            raise OSError(f"ResumeThread failed: {ctypes.get_last_error()}{term_err}")

        # Close write end in parent so pipe EOF occurs when child exits
        kernel32.CloseHandle(h_write)
        h_write = wt.HANDLE()

        buf = bytearray()
        truncated = False
        flood_killed = False
        timed_out = False
        read_chunk = (ctypes.c_char * 4096)()
        bytes_read = wt.DWORD(0)
        avail = wt.DWORD(0)
        total_read = 0
        import time as _time

        deadline = _time.monotonic() + timeout_s
        while True:
            if _time.monotonic() >= deadline:
                timed_out = True
                kernel32.TerminateJobObject(h_job, 124)
                break
            if kernel32.PeekNamedPipe(h_read, None, 0, None, ctypes.byref(avail), None) and avail.value > 0:
                to_read = min(4096, avail.value)
                if kernel32.ReadFile(h_read, read_chunk, to_read, ctypes.byref(bytes_read), None) and bytes_read.value > 0:
                    data = bytes(read_chunk[: bytes_read.value])
                    total_read += len(data)
                    rem = MAX_CMD_STDOUT_BYTES - len(buf)
                    if rem > 0:
                        buf.extend(data[:rem])
                    if len(data) > rem:
                        truncated = True
                    if total_read > MAX_CMD_DRAIN_BYTES:
                        flood_killed = True
                        kernel32.TerminateJobObject(h_job, 1)
                        break
                continue
            wait_rc = kernel32.WaitForSingleObject(pi.hProcess, 25)
            if wait_rc != _WAIT_TIMEOUT:
                # Drain any remaining bytes in pipe
                while (
                    kernel32.PeekNamedPipe(h_read, None, 0, None, ctypes.byref(avail), None)
                    and avail.value > 0
                ):
                    if not kernel32.ReadFile(
                        h_read, read_chunk, min(4096, avail.value), ctypes.byref(bytes_read), None
                    ) or bytes_read.value == 0:
                        break
                    data = bytes(read_chunk[: bytes_read.value])
                    rem = MAX_CMD_STDOUT_BYTES - len(buf)
                    if rem > 0:
                        buf.extend(data[:rem])
                break

        if timed_out:
            return ToolExecResponse(
                ok=False,
                output=f"Command timed out after {timeout_s:g}s",
                exit_code=124,
                sandbox=sandbox_label,
            )

        exit_code = wt.DWORD(1)
        kernel32.GetExitCodeProcess(pi.hProcess, ctypes.byref(exit_code))
        text = buf.decode("utf-8", errors="replace")
        if len(text) > MAX_CMD_OUTPUT_CHARS:
            text = text[:MAX_CMD_OUTPUT_CHARS]
            truncated = True
        if flood_killed:
            text += "\n... (output truncated; process terminated after exceeding 4 MB output limit)"
        elif truncated:
            text += "\n... (output truncated)"

        return ToolExecResponse(
            ok=(exit_code.value == 0 and not flood_killed),
            output=text or "(no output)",
            exit_code=int(exit_code.value),
            sandbox=sandbox_label,
        )
    except OSError as exc:
        return ToolExecResponse(ok=False, output=str(exc), exit_code=1, sandbox=sandbox_label)
    finally:
        if attr_inited and attr_buf is not None:
            with contextlib.suppress(Exception):
                kernel32.DeleteProcThreadAttributeList(attr_buf)
        for h in (h_write, h_read, pi.hThread, pi.hProcess, h_job):
            hv = h.value if hasattr(h, "value") else h
            if hv:
                with contextlib.suppress(Exception):
                    kernel32.CloseHandle(hv)
        if sid_ptr is not None and sid_ptr.value:
            with contextlib.suppress(Exception):
                advapi32.FreeSid(sid_ptr)
