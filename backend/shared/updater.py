"""
Splitch Environment Doctor & Self-Updater.

Powers:
  - `splitch doctor [--json]` and `GET /api/system/doctor`
  - `splitch update [--check] [--agent-only] [--rebuild-ui] [--no-restart] [--force]`
  - `GET /api/system/update-status`
"""

from __future__ import annotations

import contextlib
import json
import os
import platform
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Literal

import httpx
from pydantic import BaseModel, Field

from backend.router.config import default_data_root
from backend.shared.breadcrumb import discover_install, write_breadcrumb
from backend.shared.engines import (
    EngineBackend,
    EngineTarget,
    get_engine_status,
    install_or_update_engine,
    read_engine_meta,
    read_mlx_engine_meta,
    read_sd_engine_meta,
)
from backend.shared.progress import TerminalProgress, null_step
from backend.shared.runtime_manifest import (
    EngineChannel,
    detect_managed_runtimes,
    resolve_engine_channel,
    update_managed_runtimes,
)
from backend.shared.subproc import popen_hidden, run_hidden
from backend.version import __version__ as VERSION

CheckStatus = Literal["ok", "warn", "error", "info"]

DEFAULT_REPO_URL = "https://github.com/RaveAgainstTheMachine/splitch.git"
LEGACY_PLACEHOLDER_REPO_URLS = frozenset(
    {
        "https://github.com/splitch-ai/splitch.git",
        "https://github.com/splitch/splitch.git",
    }
)


class DoctorCheck(BaseModel):
    name: str
    status: CheckStatus
    summary: str
    detail: str | None = None
    fix: str | None = None


class DoctorReport(BaseModel):
    version: str = VERSION
    platform: str
    arch: str
    app_dir: str
    data_root: str
    install_mode: str = "source"
    ok: bool = True
    checks: list[DoctorCheck] = Field(default_factory=list)


class UpdateStatus(BaseModel):
    version: str = VERSION
    app_dir: str
    install_mode: str = "source"
    is_git_repo: bool = False
    branch: str = ""
    local_sha: str = ""
    remote_sha: str = ""
    remote_version: str = ""
    dirty: bool = False
    behind_count: int = 0
    ahead_count: int = 0
    update_available: bool = False
    recent_remote_commits: list[str] = Field(default_factory=list)
    error: str | None = None


class UpdateResult(BaseModel):
    ok: bool = True
    updated: bool = False
    rolled_back: bool = False
    previous_sha: str = ""
    current_sha: str = ""
    commits_pulled: int = 0
    ui_rebuilt: bool = False
    restarted_services: list[str] = Field(default_factory=list)
    steps: list[str] = Field(default_factory=list)
    error: str | None = None


def _meta_path() -> Path:
    return default_data_root() / "install_meta.json"


def read_install_meta() -> dict:
    p = _meta_path()
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_install_meta(meta: dict) -> None:
    p = _meta_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    with contextlib.suppress(OSError):
        bin_path = str(meta.get("bin_path") or "").strip()
        write_breadcrumb(
            {
                "data_root": str(default_data_root()),
                "install_dir": str(meta.get("install_dir") or ""),
                "bin_dir": str(Path(bin_path).parent) if bin_path else "",
                "storage_path": str(meta.get("storage_path") or ""),
                "mode": str(meta.get("mode") or "managed"),
                "branch": str(meta.get("branch") or "main"),
                "repo_url": str(meta.get("repo_url") or ""),
                "agent_only": bool(meta.get("agent_only", False)),
                "desktop_extra": bool(meta.get("desktop_extra", False)),
            }
        )


def resolve_app_dir(explicit: Path | None = None) -> Path:
    if explicit is not None:
        return explicit.resolve()
    meta = read_install_meta()
    raw = str(meta.get("install_dir") or "").strip()
    if raw:
        candidate = Path(raw).expanduser()
        if (candidate / "pyproject.toml").exists():
            return candidate.resolve()
    discovered = discover_install(explicit_data_root=default_data_root())
    return Path(discovered.install_dir)


def _run(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    timeout: float = 20.0,
    env: dict[str, str] | None = None,
) -> tuple[int, str, str]:
    try:
        proc = run_hidden(
            cmd,
            cwd=str(cwd) if cwd else None,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
    except FileNotFoundError:
        return 127, "", f"{cmd[0]}: command not found"
    except subprocess.TimeoutExpired:
        return 124, "", f"Timed out after {timeout:.0f}s: {' '.join(cmd)}"


def _find_node_bin() -> tuple[str | None, str | None, str]:
    """Return (node_bin, npm_bin, version_str), checking PATH and Splitch's managed Node."""
    managed_root = default_data_root() / "node"
    managed_bin = managed_root / "bin"
    is_win = sys.platform == "win32"
    path_npm = (shutil.which("npm.cmd") or shutil.which("npm")) if is_win else shutil.which("npm")
    candidates: list[tuple[str | None, str | None]] = [
        (shutil.which("node"), path_npm),
        (
            str(managed_bin / "node") if (managed_bin / "node").exists() else None,
            str(managed_bin / "npm") if (managed_bin / "npm").exists() else None,
        ),
    ]
    if is_win:
        candidates.append(
            (
                str(managed_root / "node.exe") if (managed_root / "node.exe").exists() else None,
                str(managed_root / "npm.cmd") if (managed_root / "npm.cmd").exists() else None,
            )
        )
    elif sys.platform == "darwin":
        for brew_dir in ("/opt/homebrew/bin", "/usr/local/bin"):
            bn = Path(brew_dir) / "node"
            bp = Path(brew_dir) / "npm"
            if bn.exists():
                candidates.append((str(bn), str(bp) if bp.exists() else None))
    for node_path, npm_path in candidates:
        if not node_path:
            continue
        code, out, _ = _run([node_path, "--version"], timeout=5.0)
        if code == 0 and out:
            return node_path, npm_path, out.lstrip("v")
    return None, None, ""


def _find_git_bin() -> str | None:
    """Resolve `git` on PATH, falling back to standard Windows Git install locations."""
    found = shutil.which("git")
    if found:
        return found
    if sys.platform == "win32":
        candidates = [
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git" / "cmd" / "git.exe",
            Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Git" / "cmd" / "git.exe",
        ]
        if local_app := os.environ.get("LOCALAPPDATA", "").strip():
            candidates.append(Path(local_app) / "Programs" / "Git" / "cmd" / "git.exe")
        for cand in candidates:
            if cand.is_file():
                return str(cand)
    return None


def _parse_major(ver: str) -> int:
    try:
        return int(ver.split(".", 1)[0])
    except ValueError:
        return 0


def _detect_accelerator(installed_engines: list[Any] | None = None) -> DoctorCheck:
    if sys.platform == "darwin" and platform.machine().lower() in ("arm64", "aarch64"):
        code, chip, _ = _run(["sysctl", "-n", "machdep.cpu.brand_string"], timeout=3.0)
        return DoctorCheck(
            name="accelerator",
            status="ok",
            summary=f"Apple Silicon ({chip or 'arm64'})",
            detail="Unified Memory telemetry via sysctl/vm_stat",
        )
    if shutil.which("nvidia-smi"):
        code, out, _ = _run(
            ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader"],
            timeout=4.0,
        )
        if code == 0 and out:
            first = out.splitlines()[0].strip()
            return DoctorCheck(
                name="accelerator",
                status="ok",
                summary=f"NVIDIA CUDA ({first})",
                detail="Live Gaming-Mode VRAM preemption supported via nvidia-smi pmon",
            )
    from backend.shared.gpu_probe import _find_rocm_bin, probe_linux_drm_sysfs

    amd_smi_path = _find_rocm_bin("amd-smi")
    rocm_smi_path = _find_rocm_bin("rocm-smi")
    if amd_smi_path or rocm_smi_path:
        tool_name = "amd-smi" if amd_smi_path else "rocm-smi"
        return DoctorCheck(
            name="accelerator",
            status="ok",
            summary="AMD ROCm GPU detected",
            detail=f"Telemetry supported via {tool_name} ({amd_smi_path or rocm_smi_path})",
        )
    for eng in installed_engines or ():
        backend = str(getattr(eng, "backend", "") or "").strip().lower()
        if backend == "vulkan":
            return DoctorCheck(
                name="accelerator",
                status="info",
                summary="Vulkan GPU / iGPU accelerator configured",
                detail="Detected via managed inference engine backend (vulkan)",
            )
        if backend == "sycl":
            return DoctorCheck(
                name="accelerator",
                status="info",
                summary="Intel SYCL GPU / iGPU accelerator configured",
                detail="Detected via managed inference engine backend (sycl)",
            )
    if sys.platform.startswith("linux"):
        drm_gpus = probe_linux_drm_sysfs()
        amd_drm = [g for g in drm_gpus if g.vendor == "amd"]
        if amd_drm:
            icd_dir = Path("/usr/share/vulkan/icd.d")
            has_radeon_icd = icd_dir.is_dir() and any(
                "radeon" in p.name.lower() for p in icd_dir.iterdir()
            )
            if shutil.which("pacman"):
                install_hint = "sudo pacman -S --needed vulkan-radeon rocm-smi-lib rocminfo"
            elif shutil.which("apt-get"):
                install_hint = "sudo apt install mesa-vulkan-drivers rocm-smi"
            elif shutil.which("dnf"):
                install_hint = "sudo dnf install mesa-vulkan-drivers rocm-smi"
            else:
                install_hint = "Install Mesa Radeon Vulkan ICD (vulkan-radeon) and amd-smi/rocm-smi"
            missing = ["amd-smi/rocm-smi"]
            if not has_radeon_icd:
                missing.append("Radeon Vulkan ICD")
            return DoctorCheck(
                name="accelerator",
                status="warn",
                summary=f"AMD GPU detected via DRM ({amd_drm[0].name}), missing {', '.join(missing)}",
                detail=f"Basic sysfs telemetry works; for full Vulkan/ROCm support run: {install_hint}",
            )
    return DoctorCheck(
        name="accelerator",
        status="info",
        summary="CPU-only host (no nvidia-smi / rocm-smi / Apple Silicon detected)",
        detail="Splitch runs in CPU or router-only mode without a discrete GPU",
    )


def _detect_gpu_summary() -> DoctorCheck:
    return _detect_accelerator()


def _probe_local_engines(installed_engines: list[Any] | None = None) -> DoctorCheck:
    from backend.shared.loopback import is_loopback_url_listening, listening_loopback_ports

    probes = [
        ("llama-server", "http://127.0.0.1:8081", "/models"),
        ("Ollama", "http://127.0.0.1:11434", "/api/tags"),
        ("LM Studio", "http://127.0.0.1:1234", "/v1/models"),
        ("vLLM", "http://127.0.0.1:8000", "/v1/models"),
    ]
    open_ports = listening_loopback_ports()
    found: list[str] = []
    for label, base, path in probes:
        if not is_loopback_url_listening(base, open_ports):
            continue
        try:
            r = httpx.get(f"{base}{path}", timeout=0.6)
            if r.status_code == 200:
                found.append(f"{label} ({base})")
        except httpx.HTTPError:
            continue
    if found:
        return DoctorCheck(
            name="local_engine",
            status="ok",
            summary=f"Reachable: {', '.join(found)}",
        )
    llm_installed = [
        e for e in (installed_engines or ()) if getattr(e, "engine", "") in ("llama.cpp", "ollama")
    ]
    if llm_installed:
        names = ", ".join(dict.fromkeys(str(getattr(e, "engine", "")) for e in llm_installed))
        return DoctorCheck(
            name="local_engine",
            status="info",
            summary=f"{names} installed (idle) — download & start a model in Models tab",
            fix="Download a GGUF model and start the engine from the Models tab or `splitch up`",
        )
    return DoctorCheck(
        name="local_engine",
        status="warn",
        summary="No local inference backend detected on default ports (8081/11434/1234/8000)",
        fix="Start llama-server, Ollama, LM Studio, or configure remote nodes in splitch.toml",
    )


def _probe_local_media_engines(installed_sd_path: str | None) -> DoctorCheck:
    from backend.shared.loopback import is_loopback_url_listening, listening_loopback_ports

    probes = [
        ("sd-server", "http://127.0.0.1:8082", "/v1/models"),
        ("ComfyUI", "http://127.0.0.1:8188", "/system_stats"),
    ]
    open_ports = listening_loopback_ports()
    found: list[str] = []
    for label, base, path in probes:
        if not is_loopback_url_listening(base, open_ports):
            continue
        try:
            r = httpx.get(f"{base}{path}", timeout=0.6)
            if r.status_code == 200:
                found.append(f"{label} ({base})")
        except httpx.HTTPError:
            continue
    if found:
        return DoctorCheck(
            name="media_engine",
            status="ok",
            summary=f"Reachable: {', '.join(found)}",
            detail=installed_sd_path,
        )
    if installed_sd_path:
        sd_cli_sibling = Path(installed_sd_path).parent / (
            "sd-cli.exe" if sys.platform == "win32" else "sd-cli"
        )
        vid_note = " + sd-cli video ready" if sd_cli_sibling.is_file() else ""
        return DoctorCheck(
            name="media_engine",
            status="info",
            summary=f"sd.cpp binary installed{vid_note} (start from Media Studio)",
            detail=installed_sd_path,
        )
    return DoctorCheck(
        name="media_engine",
        status="info",
        summary="Optional image/video engine not installed (sd-server / ComfyUI)",
        fix="Click 'Install sd-server' in Media Studio UI, or run `splitch engine install sd.cpp`",
    )


def _extract_slot_save_path_from_args(args: list[str]) -> str:
    for i, tok in enumerate(args):
        if tok == "--slot-save-path" and i + 1 < len(args):
            return args[i + 1]
        if tok.startswith("--slot-save-path="):
            return tok.split("=", 1)[1]
    return ""


def _read_active_llama_exec_args() -> tuple[str, str, Path | None, list[str]]:
    """Return (kind, unit_name, config_path, exec_args) for the configured llama-server service."""
    import plistlib
    import shlex

    if sys.platform.startswith("linux"):
        unit_dir = Path.home() / ".config" / "systemd" / "user"
        for unit in ("splitch-llama.service", "llama-server.service"):
            unit_file = unit_dir / unit
            if not unit_file.is_file():
                continue
            dropin = unit_dir / f"{unit}.d" / "99-splitch-runtime.conf"
            cfg_path = dropin if dropin.is_file() else unit_file
            with contextlib.suppress(OSError):
                raw = cfg_path.read_text(encoding="utf-8", errors="replace")
                joined = re.sub(r"\\\s*\n\s*", " ", raw)
                matches = re.findall(r"(?m)^ExecStart=(.+)$", joined)
                non_empty = [m.strip() for m in matches if m.strip()]
                if non_empty:
                    return "systemd", unit, cfg_path, shlex.split(non_empty[-1])
            return "systemd", unit, cfg_path, []
    elif sys.platform == "darwin":
        agents_dir = Path.home() / "Library" / "LaunchAgents"
        for label in ("com.splitch.llama", "ai.splitch.llama"):
            plist_file = agents_dir / f"{label}.plist"
            if not plist_file.is_file():
                continue
            with contextlib.suppress(OSError, plistlib.InvalidFileException, ValueError):
                data = plistlib.loads(plist_file.read_bytes())
                prog = [str(x) for x in (data.get("ProgramArguments") or [])]
                return "launchd", label, plist_file, prog
            return "launchd", label, plist_file, []
    return "none", "", None, []


def _check_engine_services() -> list[DoctorCheck]:
    """Inspect user systemd units or macOS LaunchAgents for Splitch services, KV path, and binary drift."""
    import tempfile

    checks: list[DoctorCheck] = []
    kind, llama_unit, cfg_path, exec_args = _read_active_llama_exec_args()

    if sys.platform.startswith("linux") and shutil.which("systemctl"):
        unit_dir = Path.home() / ".config" / "systemd" / "user"
        tracked = [u for u in ("splitch-llama.service", "splitch-agent.service", "splitch-router.service") if (unit_dir / u).is_file()]
        if tracked:
            bad: list[str] = []
            good: list[str] = []
            for u in tracked:
                rc, out, _ = _run(
                    ["systemctl", "--user", "show", "-p", "ActiveState,SubState,NRestarts", u],
                    timeout=4.0,
                )
                if rc != 0 or not out:
                    continue
                kv = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
                act = kv.get("ActiveState", "unknown")
                sub = kv.get("SubState", "")
                nrest = kv.get("NRestarts", "0")
                if act == "active" and sub == "running":
                    good.append(f"{u} (active)")
                else:
                    bad.append(f"{u} ({act}/{sub}, restarts={nrest})")
            if bad:
                checks.append(
                    DoctorCheck(
                        name="engine_service",
                        status="error",
                        summary=f"Service failure: {', '.join(bad)}",
                        detail=(", ".join(good) if good else None),
                        fix="Run `splitch doctor --fix` or inspect `journalctl --user -u splitch-llama -n 30`",
                    )
                )
            elif good:
                checks.append(
                    DoctorCheck(
                        name="engine_service",
                        status="ok",
                        summary=", ".join(good),
                    )
                )
    elif sys.platform == "darwin" and shutil.which("launchctl"):
        uid = os.getuid()
        agents_dir = Path.home() / "Library" / "LaunchAgents"
        labels = [
            lb
            for lb in (
                "com.splitch.llama",
                "ai.splitch.llama",
                "com.splitch.agent",
                "ai.splitch.agent",
                "com.splitch.router",
                "ai.splitch.router",
            )
            if (agents_dir / f"{lb}.plist").is_file()
        ]
        bad = []
        good = []
        for lb in labels:
            rc, out, _ = _run(["launchctl", "print", f"gui/{uid}/{lb}"], timeout=4.0)
            if rc != 0:
                bad.append(f"{lb} (not loaded)")
            elif "state = running" in out:
                good.append(f"{lb} (running)")
            else:
                bad.append(f"{lb} (not running)")
        if bad:
            checks.append(
                DoctorCheck(
                    name="engine_service",
                    status="warn",
                    summary=f"LaunchAgent issue: {', '.join(bad)}",
                    detail=(", ".join(good) if good else None),
                    fix=f"Reload with `launchctl kickstart -k gui/{uid}/<label>`",
                )
            )
        elif good:
            checks.append(
                DoctorCheck(name="engine_service", status="ok", summary=", ".join(good))
            )

        # Check com.splitch.llama.plist for LLAMA_CACHE parity
        llama_plist = agents_dir / "com.splitch.llama.plist"
        if llama_plist.is_file():
            with contextlib.suppress(OSError, ValueError):
                import plistlib

                pdata = plistlib.loads(llama_plist.read_bytes())
                penv = pdata.get("EnvironmentVariables") or {}
                if not penv.get("LLAMA_CACHE"):
                    checks.append(
                        DoctorCheck(
                            name="macos_llama_cache",
                            status="warn",
                            summary="com.splitch.llama.plist is missing LLAMA_CACHE",
                            detail=str(llama_plist),
                            fix="Add LLAMA_CACHE=<data_root>/cache to com.splitch.llama.plist to avoid external HF cache TCC blocks",
                        )
                    )

    if kind != "none" and cfg_path is not None and exec_args:
        slot_path = _extract_slot_save_path_from_args(exec_args)
        if slot_path:
            sp = Path(slot_path).expanduser()
            is_ephemeral = False
            tmp_roots = [Path("/tmp"), Path(tempfile.gettempdir())]
            with contextlib.suppress(OSError):
                sp_res = sp.resolve()
                for tr in tmp_roots:
                    if sp_res == tr.resolve() or sp_res.is_relative_to(tr.resolve()):
                        is_ephemeral = True
                        break
            if is_ephemeral or not sp.is_dir():
                reason = "points to ephemeral /tmp path" if is_ephemeral else "directory does not exist"
                checks.append(
                    DoctorCheck(
                        name="engine_config",
                        status="error",
                        summary=f"--slot-save-path {reason}: {slot_path}",
                        detail=str(cfg_path),
                        fix="Run `splitch doctor --fix` to restore persistent <storage_path>/.splitch_kv_cache",
                    )
                )
            else:
                checks.append(
                    DoctorCheck(
                        name="engine_config",
                        status="ok",
                        summary=f"KV cache dir ready ({slot_path})",
                        detail=str(cfg_path),
                    )
                )

        eng_meta = read_engine_meta()
        managed_shim = str(eng_meta.get("shim_path") or "").strip()
        managed_bin = str(eng_meta.get("binary_path") or "").strip()
        svc_bin = exec_args[0]
        if managed_shim and svc_bin not in (managed_shim, managed_bin):
            managed_tag = str(eng_meta.get("tag") or "managed")
            checks.append(
                DoctorCheck(
                    name="engine_binary_alignment",
                    status="warn",
                    summary=f"{llama_unit} uses {svc_bin} instead of managed {managed_shim} ({managed_tag})",
                    detail=str(cfg_path),
                    fix="Run `splitch doctor --fix` or point ExecStart to the managed shim",
                )
            )

        # macOS TCC Removable Volumes hang detector
        if sys.platform == "darwin" and kind == "launchd" and shutil.which("launchctl"):
            uid = os.getuid()
            rc_p, p_out, _ = _run(["launchctl", "print", f"gui/{uid}/{llama_unit}"], timeout=4.0)
            is_running = rc_p == 0 and "state = running" in p_out
            if is_running:
                models_arg = ""
                for idx, tok in enumerate(exec_args):
                    if tok == "--models-dir" and idx + 1 < len(exec_args):
                        models_arg = exec_args[idx + 1]
                        break
                    if tok.startswith("--models-dir="):
                        models_arg = tok.split("=", 1)[1]
                        break
                hf_cache = Path.home() / ".cache" / "huggingface"
                hf_under_volumes = False
                if hf_cache.exists() or hf_cache.is_symlink():
                    with contextlib.suppress(OSError):
                        hf_under_volumes = str(hf_cache.resolve()).startswith("/Volumes/")
                if models_arg.startswith("/Volumes/") or hf_under_volumes:
                    svc_port = 8081
                    for idx, tok in enumerate(exec_args):
                        if tok == "--port" and idx + 1 < len(exec_args):
                            with contextlib.suppress(ValueError):
                                svc_port = int(exec_args[idx + 1])
                            break
                        if tok.startswith("--port="):
                            with contextlib.suppress(ValueError):
                                svc_port = int(tok.split("=", 1)[1])
                            break
                    healthy_port = False
                    try:
                        r = httpx.get(f"http://127.0.0.1:{svc_port}/health", timeout=0.6)
                        healthy_port = r.status_code == 200
                    except httpx.HTTPError:
                        healthy_port = False
                    if not healthy_port:
                        checks.append(
                            DoctorCheck(
                                name="engine_tcc",
                                status="warn",
                                summary=(
                                    f"{llama_unit} is running but :{svc_port} is unreachable while accessing /Volumes/ "
                                    "(likely awaiting macOS TCC Removable Volumes permission)"
                                ),
                                detail=models_arg or str(hf_cache),
                                fix=(
                                    "Click Allow on the macOS prompt or grant access in "
                                    "System Settings -> Privacy & Security -> Files & Folders."
                                ),
                            )
                        )
    return checks


def run_doctor(
    app_dir: Path | None = None,
    *,
    check_engine_updates: bool = False,
) -> DoctorReport:
    resolved_app = resolve_app_dir(app_dir)
    meta = read_install_meta()
    data_root = default_data_root()
    checks: list[DoctorCheck] = []

    # 1. Python
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    py_ok = sys.version_info >= (3, 11)
    checks.append(
        DoctorCheck(
            name="python",
            status="ok" if py_ok else "error",
            summary=f"Python {py_ver}",
            detail=sys.executable,
            fix=None if py_ok else "Install Python 3.11+ or run install.sh to bootstrap via uv",
        )
    )

    # 2. uv
    uv_bin = shutil.which("uv")
    if uv_bin:
        _, uv_ver, _ = _run([uv_bin, "--version"], timeout=4.0)
        checks.append(DoctorCheck(name="uv", status="ok", summary=uv_ver or "uv installed", detail=uv_bin))
    else:
        checks.append(
            DoctorCheck(
                name="uv",
                status="warn",
                summary="uv not found on PATH",
                fix="Install uv: curl -LsSf https://astral.sh/uv/install.sh | sh",
            )
        )

    # 3. Git / Update capability
    git_bin = _find_git_bin()
    if git_bin and (resolved_app / ".git").exists():
        _, branch, _ = _run([git_bin, "rev-parse", "--abbrev-ref", "HEAD"], cwd=resolved_app)
        _, sha, _ = _run([git_bin, "rev-parse", "--short", "HEAD"], cwd=resolved_app)
        _, dirty_out, _ = _run([git_bin, "status", "--porcelain"], cwd=resolved_app)
        state = "dirty" if dirty_out else "clean"
        checks.append(
            DoctorCheck(
                name="git",
                status="ok" if not dirty_out else "info",
                summary=f"{branch}@{sha} ({state})",
                detail=str(resolved_app),
            )
        )
    else:
        checks.append(
            DoctorCheck(
                name="git",
                status="info",
                summary="Non-git source installation" if git_bin else "git not installed",
                detail=str(resolved_app),
                fix="Re-run install.sh to update non-git installations",
            )
        )

    # 4. Node.js & Dashboard bundle
    agent_only = bool(meta.get("agent_only", False))
    node_bin, npm_bin, node_ver = _find_node_bin()
    if agent_only:
        checks.append(
            DoctorCheck(
                name="nodejs",
                status="info",
                summary="Skipped (installed in agent-only mode)",
            )
        )
    elif node_bin and _parse_major(node_ver) >= 20 and npm_bin:
        checks.append(
            DoctorCheck(name="nodejs", status="ok", summary=f"Node.js v{node_ver}", detail=node_bin)
        )
    else:
        checks.append(
            DoctorCheck(
                name="nodejs",
                status="warn",
                summary=f"Node.js v{node_ver} (< 20)" if node_ver else "Node.js 20+ not found",
                fix="Run install.sh to bootstrap a standalone Node.js LTS runtime for dashboard builds",
            )
        )

    dist_index = resolved_app / "dashboard" / "dist" / "index.html"
    if dist_index.exists():
        checks.append(
            DoctorCheck(
                name="dashboard_dist",
                status="ok",
                summary="Built dashboard bundle present",
                detail=str(dist_index),
            )
        )
    elif agent_only:
        checks.append(
            DoctorCheck(
                name="dashboard_dist",
                status="info",
                summary="Not built (agent-only node)",
            )
        )
    else:
        checks.append(
            DoctorCheck(
                name="dashboard_dist",
                status="warn",
                summary="dashboard/dist/index.html missing",
                fix=f"Build UI: (cd {resolved_app / 'dashboard'} && npm install && npm run build)",
            )
        )

    # 5. Accelerator, Installed Engine Binary & Reachable Local Engine
    eng_status = get_engine_status(check_remote=check_engine_updates)
    checks.append(_detect_accelerator(eng_status.installed))
    checks.extend(_check_engine_services())
    if eng_status.installed:
        primary = eng_status.installed[0]
        parts = [f"{e.engine} ({e.build_tag or e.version or 'installed'})" for e in eng_status.installed]
        if eng_status.update_available and eng_status.latest_llama_tag:
            checks.append(
                DoctorCheck(
                    name="engine_binary",
                    status="warn",
                    summary=f"{', '.join(parts)} — update available ({eng_status.latest_llama_tag})",
                    detail=primary.path,
                    fix="Run: splitch engine update",
                )
            )
        else:
            tag_note = (
                f" • latest: {eng_status.latest_llama_tag}"
                if eng_status.latest_llama_tag
                else ""
            )
            checks.append(
                DoctorCheck(
                    name="engine_binary",
                    status="ok",
                    summary=f"{', '.join(parts)}{tag_note}",
                    detail=primary.path,
                )
            )
    else:
        checks.append(
            DoctorCheck(
                name="engine_binary",
                status="warn",
                summary=(
                    f"No local inference engine binary found (recommended backend: "
                    f"{eng_status.recommended_backend})"
                ),
                fix="Run: splitch engine install llama.cpp  (or `splitch doctor --fix`)",
            )
        )
    checks.append(_probe_local_engines(eng_status.installed))
    if eng_status.installed_backend:
        if eng_status.backend_mismatch:
            checks.append(
                DoctorCheck(
                    name="engine_backend",
                    status="warn",
                    summary=(
                        f"llama.cpp installed with '{eng_status.installed_backend}' backend, "
                        f"but host recommends '{eng_status.recommended_backend}'"
                    ),
                    fix=(
                        f"Run: splitch doctor --fix  or  splitch engine install llama.cpp "
                        f"--backend {eng_status.recommended_backend} --force"
                    ),
                )
            )
        else:
            checks.append(
                DoctorCheck(
                    name="engine_backend",
                    status="ok",
                    summary=f"llama.cpp using recommended '{eng_status.installed_backend}' backend",
                )
            )
    sd_inst = next((e for e in eng_status.installed if e.engine == "sd.cpp"), None)
    checks.append(_probe_local_media_engines(sd_inst.path if sd_inst else None))

    # 6. Data dir & SQLite WAL
    data_dir = Path(os.getenv("SPLITCH_DATA_DIR", str(data_root / "data")))
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        db_path = data_dir / "chats.db"
        if db_path.exists():
            with sqlite3.connect(db_path, timeout=2.0) as conn:
                conv_cnt = conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0]
            checks.append(
                DoctorCheck(
                    name="data_dir",
                    status="ok",
                    summary=f"Writable ({conv_cnt} conversations in SQLite)",
                    detail=str(data_dir),
                )
            )
        else:
            checks.append(
                DoctorCheck(
                    name="data_dir",
                    status="ok",
                    summary="Writable (fresh data directory)",
                    detail=str(data_dir),
                )
            )
    except (OSError, sqlite3.Error) as exc:
        checks.append(
            DoctorCheck(
                name="data_dir",
                status="error",
                summary=f"Data directory error: {exc}",
                detail=str(data_dir),
            )
        )

    # 7. Security & TLS posture summary
    api_key_set = bool(
        os.getenv("SPLITCH_API_KEY", "").strip() or os.getenv("SPLITCH_API_KEY_HASH", "").strip()
    )
    agent_tok_set = bool(
        os.getenv("SPLITCH_AGENT_TOKEN", "").strip()
        or os.getenv("SPLITCH_ROUTER_PUBLIC_KEY", "").strip()
        or os.getenv("SPLITCH_ROUTER_PRIVATE_KEY", "").strip()
        or (data_dir / "router_ed25519.pem").is_file()
    )
    tools_on = os.getenv("SPLITCH_ENABLE_TOOLS", "0").strip().lower() in ("1", "true", "yes")
    tls_configured = bool(
        os.getenv("SPLITCH_TLS_CERT", "").strip()
        or os.getenv("SPLITCH_LETSENCRYPT_DOMAIN", "").strip()
        or os.getenv("SPLITCH_TLS_SELF_SIGNED", "").strip().lower() in ("1", "true", "yes")
    )
    tls_label = "ON" if tls_configured else "off (HTTP / external proxy)"
    sec_status: CheckStatus = "warn" if (tools_on and not (api_key_set or agent_tok_set)) else "ok"
    checks.append(
        DoctorCheck(
            name="security",
            status=sec_status,
            summary=(
                f"API Key: {'ON' if api_key_set else 'off'} • "
                f"Agent Token: {'ON' if agent_tok_set else 'off'} • "
                f"TLS: {tls_label} • "
                f"Workspace Tools: {'ON' if tools_on else 'off'}"
            ),
            fix=(
                "Set SPLITCH_API_KEY & SPLITCH_AGENT_TOKEN before exposing a tools-enabled node beyond localhost"
                if sec_status == "warn"
                else None
            ),
        )
    )

    # 8. Desktop / Tray router TLS & reachability (if desktop.json exists)
    if (data_root / "desktop.json").is_file():
        with contextlib.suppress(ImportError, OSError, ValueError):
            import ssl

            import httpx

            from backend.desktop.shortcuts import (
                _check_router_healthy,
                _resolve_ca_bundle,
                load_desktop_config,
            )

            dcfg = load_desktop_config()
            rurl = dcfg.router_url.rstrip("/")
            if _check_router_healthy(rurl, timeout=1.5):
                checks.append(
                    DoctorCheck(
                        name="desktop_router",
                        status="ok",
                        summary=f"Desktop router reachable ({rurl})",
                    )
                )
            elif rurl.startswith("http://") and _check_router_healthy(
                "https://" + rurl.removeprefix("http://"), timeout=1.5
            ):
                https_url = "https://" + rurl.removeprefix("http://")
                checks.append(
                    DoctorCheck(
                        name="desktop_router",
                        status="warn",
                        summary=f"desktop.json uses http:// while router serves {https_url}",
                        fix="Run: splitch doctor --fix (auto-upgrades desktop.json to https://)",
                    )
                )
            else:
                tls_untrusted = False
                if rurl.startswith("https://"):
                    try:
                        ca_path = _resolve_ca_bundle()
                        verify_ctx: bool | ssl.SSLContext = True
                        if isinstance(ca_path, str) and ca_path:
                            with contextlib.suppress(OSError, ssl.SSLError):
                                verify_ctx = ssl.create_default_context(cafile=ca_path)
                        httpx.get(f"{rurl}/health", timeout=1.5, verify=verify_ctx)
                    except httpx.HTTPError as exc:
                        if "CERTIFICATE_VERIFY_FAILED" in str(exc) or isinstance(
                            getattr(exc, "__cause__", None), ssl.SSLCertVerificationError
                        ):
                            tls_untrusted = True
                checks.append(
                    DoctorCheck(
                        name="desktop_router",
                        status="warn",
                        summary=(
                            f"Desktop router TLS cert untrusted ({rurl})"
                            if tls_untrusted
                            else f"Desktop router unreachable ({rurl})"
                        ),
                        fix=(
                            f"Copy cluster-ca.pem to {data_root / 'certs' / 'cluster-ca.pem'} or set SPLITCH_CA_BUNDLE"
                            if tls_untrusted
                            else "Ensure the target router is running or update router_url via `splitch desktop install --url ...`"
                        ),
                    )
                )

    # 9. Version-synced declarative doctor repair registry checks
    from backend.shared.doctor_registry import DoctorContext, run_registry_checks

    reg_ctx = DoctorContext(
        app_dir=resolved_app,
        data_root=data_root,
        data_dir=data_dir,
        meta=dict(meta),
        install_mode=str(meta.get("mode") or "source"),
    )
    existing_by_name = {c.name: c for c in checks}
    for rchk in run_registry_checks(reg_ctx):
        prev = existing_by_name.get(rchk.name)
        if prev is not None and prev.status in ("warn", "error"):
            continue
        if prev is not None and rchk.status == "ok":
            continue
        checks.append(rchk)
        existing_by_name[rchk.name] = rchk

    overall_ok = all(c.status != "error" for c in checks)
    return DoctorReport(
        version=VERSION,
        platform=platform.system(),
        arch=platform.machine(),
        app_dir=str(resolved_app),
        data_root=str(data_root),
        install_mode=str(meta.get("mode") or "source"),
        ok=overall_ok,
        checks=checks,
    )


def _resolve_update_remote(resolved: Path, git_bin: str, meta: dict) -> tuple[str | None, str | None]:
    """Return (remote_name, error) wired to the GitHub repository (or configured upstream)."""
    override = os.getenv("SPLITCH_UPDATE_REMOTE", "").strip()
    if override:
        rc, _, _ = _run([git_bin, "remote", "get-url", override], cwd=resolved)
        if rc == 0:
            return override, None
        return None, f"Configured SPLITCH_UPDATE_REMOTE='{override}' does not exist"

    # If a dedicated 'github' remote exists (e.g., dual-remote dev workspace), prefer it
    rc_gh, gh_url, _ = _run([git_bin, "remote", "get-url", "github"], cwd=resolved)
    if rc_gh == 0 and gh_url:
        return "github", None

    rc_rem, origin_url, _ = _run([git_bin, "remote", "get-url", "origin"], cwd=resolved)
    if rc_rem != 0:
        target_url = str(meta.get("repo_url") or "").strip()
        if not target_url or target_url in LEGACY_PLACEHOLDER_REPO_URLS:
            target_url = DEFAULT_REPO_URL
        if not target_url.startswith("https://") or any(c.isspace() for c in target_url):
            return None, f"Refusing unsafe update repo_url '{target_url}' (must be https://)"
        rc_add, _, err_add = _run(
            [git_bin, "remote", "add", "--", "origin", target_url], cwd=resolved
        )
        if rc_add != 0:
            return None, f"No 'origin' git remote configured ({err_add})"
        return "origin", None

    if origin_url in LEGACY_PLACEHOLDER_REPO_URLS:
        _run([git_bin, "remote", "set-url", "origin", DEFAULT_REPO_URL], cwd=resolved)
        if meta and meta.get("repo_url") in LEGACY_PLACEHOLDER_REPO_URLS:
            meta["repo_url"] = DEFAULT_REPO_URL
            write_install_meta(meta)

    return "origin", None


def check_update(
    app_dir: Path | None = None,
    branch: str | None = None,
    fetch_remote: bool = True,
) -> UpdateStatus:
    resolved = resolve_app_dir(app_dir)
    meta = read_install_meta()
    git_bin = _find_git_bin()
    is_git = bool(git_bin and (resolved / ".git").exists())

    is_bundle = bool(getattr(sys, "frozen", False)) or str(meta.get("mode") or "") == "bundle"
    status = UpdateStatus(
        version=VERSION,
        app_dir=str(resolved),
        install_mode="bundle" if is_bundle else str(meta.get("mode") or "source"),
        is_git_repo=is_git,
    )
    if not is_git or not git_bin:
        if is_bundle:
            if fetch_remote:
                import httpx

                with contextlib.suppress(httpx.HTTPError, ValueError, OSError):
                    r = httpx.get(
                        "https://api.github.com/repos/RaveAgainstTheMachine/splitch/releases/latest",
                        headers={"Accept": "application/vnd.github+json", "User-Agent": "splitch-updater"},
                        timeout=6.0,
                    )
                    if r.status_code == 200:
                        tag = str(r.json().get("tag_name") or "").strip().lstrip("v")
                        if tag:
                            status.remote_version = tag
                            cur_t = tuple(int(p) for p in VERSION.split("-", 1)[0].split(".") if p.isdigit())
                            rem_t = tuple(int(p) for p in tag.split("-", 1)[0].split(".") if p.isdigit())
                            if rem_t > cur_t:
                                status.update_available = True
                                status.behind_count = 1
            return status
        status.error = "Not a git checkout; update by re-running install.sh or install.ps1"
        return status

    _, cur_branch, _ = _run([git_bin, "rev-parse", "--abbrev-ref", "HEAD"], cwd=resolved)
    target_branch = (branch or str(meta.get("branch") or "") or cur_branch or "main").strip()
    if target_branch == "HEAD":
        target_branch = "main"
    _, local_sha, _ = _run([git_bin, "rev-parse", "--short", "HEAD"], cwd=resolved)
    dirty_lines = _dirty_entries(resolved, git_bin)
    is_managed = str(meta.get("mode") or "") == "managed"
    if is_managed and dirty_lines and _only_benign_drift(resolved, git_bin, dirty_lines):
        # Ignore benign uv.lock / filemode-only drift when checking managed installs
        dirty_lines = []

    status.branch = target_branch
    status.local_sha = local_sha
    status.dirty = bool(dirty_lines)

    if (
        not target_branch
        or target_branch.startswith("-")
        or ".." in target_branch
        or any(c.isspace() for c in target_branch)
    ):
        status.error = f"Invalid git branch name: {target_branch!r}"
        return status

    remote_name, rem_err = _resolve_update_remote(resolved, git_bin, meta)
    if not remote_name:
        status.error = rem_err or "No 'origin' git remote configured"
        return status

    if fetch_remote:
        refspec = f"+refs/heads/{target_branch}:refs/remotes/{remote_name}/{target_branch}"
        rc_fetch, _, err_fetch = _run(
            [git_bin, "fetch", "--quiet", "--", remote_name, refspec],
            cwd=resolved,
            timeout=15.0,
        )
        if rc_fetch != 0:
            status.error = f"git fetch failed: {err_fetch}"
            return status

    ref = f"{remote_name}/{target_branch}"
    rc_rev, remote_sha, _ = _run([git_bin, "rev-parse", "--short", ref], cwd=resolved)
    if rc_rev != 0:
        status.error = f"Remote ref '{ref}' not found (run with fetch enabled)"
        return status

    status.remote_sha = remote_sha
    rc_cnt, cnt_out, _ = _run(
        [git_bin, "rev-list", "--left-right", "--count", f"HEAD...{ref}"],
        cwd=resolved,
    )
    if rc_cnt == 0 and cnt_out:
        parts = cnt_out.split()
        if len(parts) == 2:
            status.ahead_count = int(parts[0])
            status.behind_count = int(parts[1])
            status.update_available = status.behind_count > 0

    if status.behind_count > 0:
        rc_rv, rv_out, _ = _run([git_bin, "show", f"{ref}:backend/version.py"], cwd=resolved)
        if rc_rv == 0 and rv_out:
            m_rv = re.search(r'__version__\s*=\s*"([^"]+)"', rv_out)
            if m_rv:
                status.remote_version = m_rv.group(1).strip()
        _, log_out, _ = _run(
            [git_bin, "log", "--oneline", "-n", "10", f"HEAD..{ref}"],
            cwd=resolved,
        )
        if log_out:
            status.recent_remote_commits = log_out.splitlines()

    return status


def _should_include_desktop_extra(resolved: Path, meta: dict) -> bool:
    """Preserve `--extra desktop` (dbus-next/pystray/pillow) during uv sync on desktop hosts."""
    if os.getenv("SPLITCH_NO_DESKTOP", "").strip().lower() in ("1", "true", "yes"):
        return False
    if meta.get("desktop_extra"):
        return True
    if (default_data_root() / "desktop.json").is_file():
        return True
    try:
        from backend.desktop.shortcuts import desktop_shortcuts_installed

        if desktop_shortcuts_installed():
            return True
    except (ImportError, OSError):
        pass
    venv_dir = resolved / ".venv"
    if venv_dir.is_dir():
        for pkg in ("dbus_next", "pystray"):
            if any(venv_dir.glob(f"**/site-packages/{pkg}")):
                return True
    return False


def _dirty_entries(resolved: Path, git_bin: str) -> list[str]:
    """Return `git status --porcelain` lines without stripping leading status-column spaces.

    Fails closed by returning a sentinel entry when `git status` fails or times out.
    """
    try:
        proc = run_hidden(
            [git_bin, "status", "--porcelain"],
            cwd=str(resolved),
            capture_output=True,
            text=True,
            timeout=20.0,
            check=False,
        )
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired) as exc:
        return [f"?? <git-status-failed: {exc}>"]
    if proc.returncode != 0:
        err_msg = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()[:120]
        return [f"?? <git-status-failed: {err_msg}>"]
    return [line for line in proc.stdout.splitlines() if line.strip()]


def _only_benign_drift(resolved: Path, git_bin: str, entries: list[str]) -> bool:
    """Return True if all dirty files are uv.lock or pure filemode (chmod) diffs."""
    if not entries:
        return False
    for line in entries:
        path = line[3:].strip().strip('"')
        if path == "uv.lock":
            continue
        if line[:2].strip() != "M":
            return False
        rc, diff_out, _ = _run([git_bin, "diff", "--summary", "--", path], cwd=resolved)
        if rc != 0 or not diff_out:
            return False
        rc_num, num_out, _ = _run([git_bin, "diff", "--numstat", "--", path], cwd=resolved)
        if rc_num != 0 or any(not part.startswith("0\t0\t") for part in num_out.splitlines() if part.strip()):
            return False
    return True


def _restore_benign_drift(resolved: Path, git_bin: str, entries: list[str]) -> list[str]:
    """Restore uv.lock / filemode-only drift inside managed checkouts."""
    restored: list[str] = []
    for line in entries:
        path = line[3:].strip().strip('"')
        rc, _, _ = _run([git_bin, "checkout", "--", path], cwd=resolved, timeout=10.0)
        if rc == 0:
            restored.append(path)
    return restored


def _uv_sync_cmd(uv_bin: str, resolved: Path, meta: dict, *, frozen: bool = True) -> list[str]:
    cmd = [uv_bin, "sync"]
    if frozen and (resolved / "uv.lock").is_file():
        cmd.append("--frozen")
    if _should_include_desktop_extra(resolved, meta):
        cmd.extend(["--extra", "desktop"])
    return cmd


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
                    changes.append("Migrated splitch-llama.service.d/99-splitch-runtime.conf --host 0.0.0.0 -> 127.0.0.1")

    if sys.platform == "win32" and not os.getenv("PYTEST_CURRENT_TEST"):
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            rc_q, out_q, _ = _run(["schtasks", "/Query", "/TN", "SplitchLlama", "/XML"], timeout=6.0)
            if rc_q == 0 and "--host 0.0.0.0" in out_q:
                from backend.shared.engines import install_llama_service

                res_mig = install_llama_service(host="127.0.0.1", start_now=False)
                if res_mig.ok:
                    changes.append("Migrated SplitchLlama scheduled task --host 0.0.0.0 -> 127.0.0.1")

    return changes


_WIN_ALLOWED_TASKS: dict[str, str] = {
    "SplitchAgent": "*backend.cli agent*",
    "SplitchRouter": "*backend.cli router*",
    "SplitchLlama": "*llama-server*",
}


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


def _rollback_git(
    resolved: Path,
    git_bin: str,
    target_sha: str,
    *,
    sync_deps: bool = True,
    meta: dict | None = None,
) -> tuple[bool, list[str], str | None]:
    steps: list[str] = []
    rc_rst, _, err_rst = _run([git_bin, "reset", "--hard", target_sha], cwd=resolved, timeout=30.0)
    if rc_rst != 0:
        return False, steps, f"git reset --hard {target_sha} failed: {err_rst}"
    steps.append(f"Rolled back git checkout to {target_sha[:8]}")
    if sync_deps:
        uv_bin = shutil.which("uv")
        if uv_bin:
            rc_uv, _, _ = _run(
                _uv_sync_cmd(uv_bin, resolved, meta or read_install_meta()),
                cwd=resolved,
                timeout=180.0,
            )
            if rc_uv == 0:
                steps.append("Restored Python environment via uv sync")
    return True, steps, None


def _rebuild_dashboard_bundle(
    resolved: Path,
    *,
    step_ctx: Any,
    install_label: str = "Installing dashboard dependencies",
    build_label: str = "Building dashboard bundle",
    require_node_error: str | None = None,
) -> tuple[bool, str | None]:
    """Install dashboard deps with --ignore-scripts and build the Vite bundle."""
    node_bin, npm_bin, node_ver = _find_node_bin()
    if not node_bin or not npm_bin or _parse_major(node_ver) < 20:
        if require_node_error:
            return False, require_node_error
        return False, None
    env = os.environ.copy()
    env["PATH"] = f"{Path(node_bin).parent}{os.pathsep}{env.get('PATH', '')}"
    dash_dir = resolved / "dashboard"
    install_cmd = (
        [npm_bin, "ci", "--ignore-scripts", "--no-audit", "--no-fund"]
        if (dash_dir / "package-lock.json").exists()
        else [npm_bin, "install", "--ignore-scripts", "--no-audit", "--no-fund"]
    )
    with step_ctx(install_label):
        rc_i, _, err_i = _run(install_cmd, cwd=dash_dir, timeout=180.0, env=env)
    if rc_i != 0:
        return False, f"npm install failed: {err_i}"
    with step_ctx(build_label):
        rc_b, _, err_b = _run([npm_bin, "run", "build"], cwd=dash_dir, timeout=180.0, env=env)
    if rc_b != 0:
        return False, f"Dashboard build failed: {err_b}"
    return True, None


def verify_sha256_file(path: Path, expected_sha256: str) -> bool:
    """Return True iff `path`'s SHA-256 hex digest matches `expected_sha256` (case-insensitive)."""
    import hashlib

    exp = (expected_sha256 or "").strip().lower()
    if len(exp) != 64:
        return False
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(256 * 1024), b""):
            h.update(chunk)
    return h.hexdigest().lower() == exp


def parse_sha256sums(text: str, filename: str) -> str | None:
    """Extract the 64-hex SHA-256 digest for `filename` from a `SHA256SUMS` file."""
    target = filename.strip().lower()
    for line in (text or "").splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and parts[1].lstrip("*").strip().lower() == target:
            cand = parts[0].strip().lower()
            if len(cand) == 64 and all(c in "0123456789abcdef" for c in cand):
                return cand
    return None


def write_windows_update_helper(
    app_dir: Path,
    caller_pid: int,
    uv_cmd: list[str],
    *,
    helper_path: Path | None = None,
) -> Path:
    """Write a detached PowerShell helper that waits for `caller_pid`, runs `uv sync`, and restarts services.

    Prevents Windows `WinError 5`/`32` failures when updating `.venv` while running inside `.venv\\Scripts\\python.exe`.
    """
    logs_dir = default_data_root() / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    out_path = helper_path or (logs_dir / "update-helper.ps1")

    def _esc(s: str) -> str:
        return s.replace("'", "''")

    uv_args = ", ".join(f"'{_esc(a)}'" for a in uv_cmd[1:])
    py_exe = str(app_dir / ".venv" / "Scripts" / "python.exe")
    script = (
        f"$ErrorActionPreference = 'Continue'\r\n"
        f"try {{ Wait-Process -Id {int(caller_pid)} -Timeout 20 -ErrorAction SilentlyContinue }} catch {{}}\r\n"
        f"Start-Sleep -Milliseconds 500\r\n"
        f"Set-Location '{_esc(str(app_dir))}'\r\n"
        f"& '{_esc(uv_cmd[0])}' @({uv_args})\r\n"
        f"if (Test-Path '{_esc(py_exe)}') {{\r\n"
        f"  & '{_esc(py_exe)}' -c \"from backend.shared.updater import _restart_active_services; _restart_active_services()\"\r\n"
        f"}}\r\n"
    )
    out_path.write_text(script, encoding="utf-8")
    return out_path


def _has_other_venv_python_procs(app_dir: Path) -> bool:
    if sys.platform != "win32":
        return False
    try:
        import psutil
    except ImportError:
        return False
    venv_prefix = os.path.normcase(str((app_dir / ".venv").resolve()))
    me = os.getpid()
    for p in psutil.process_iter(["pid", "exe"]):
        try:
            if p.info.get("pid") == me:
                continue
            pexe = p.info.get("exe") or ""
            if pexe and os.path.normcase(pexe).startswith(venv_prefix):
                return True
        except (psutil.Error, OSError):
            continue
    return False


_SAFE_BUNDLE_TAG_RE = re.compile(r"^v\d+\.\d+\.\d+(?:[-+][A-Za-z0-9._-]+)?$")
_MAX_BUNDLE_ZIP_BYTES = 512 * 1024 * 1024
_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")


def _perform_bundle_update(
    resolved: Path,
    status: UpdateStatus,
    result: UpdateResult,
    *,
    release_zip_url: str | None = None,
    sha256sums_url: str | None = None,
) -> UpdateResult:
    """Download, SHA-256-verify, and stage a Windows PyInstaller bundle update (fail closed)."""
    import tempfile

    from backend.shared.archive import safe_extract_archive

    raw_tag = (status.remote_sha or "").strip()
    tag = raw_tag if raw_tag.startswith("v") else f"v{raw_tag}"
    if (
        not raw_tag
        or ".." in raw_tag
        or "/" in raw_tag
        or "\\" in raw_tag
        or not _SAFE_BUNDLE_TAG_RE.fullmatch(tag)
    ):
        result.ok = False
        result.error = f"Bundle update aborted: invalid release tag {raw_tag!r}"
        return result

    data_root_res = default_data_root().resolve()
    stage_dir = (data_root_res / f".bundle-stage-{tag}").resolve()
    if not stage_dir.is_relative_to(data_root_res):
        result.ok = False
        result.error = f"Bundle update aborted: stage directory escapes data root for tag {tag!r}"
        return result

    zip_name = f"splitch-{tag}-win-x64.zip"
    sums_name = "SHA256SUMS-win-x64.txt"
    base_url = f"https://github.com/RaveAgainstTheMachine/splitch/releases/download/{tag}"
    eff_zip_url = release_zip_url or f"{base_url}/{zip_name}"
    eff_sums_url = sha256sums_url or f"{base_url}/{sums_name}"

    with tempfile.TemporaryDirectory(prefix="splitch-bundle-upd-") as tmp_s:
        tmp_dir = Path(tmp_s)
        zip_path = tmp_dir / zip_name
        try:
            with httpx.Client(timeout=120.0, follow_redirects=True) as client:
                rs = client.get(eff_sums_url)
                rs.raise_for_status()
                expected = parse_sha256sums(rs.text, zip_name)
                if not expected:
                    result.ok = False
                    result.error = f"Bundle update aborted: {sums_name} missing digest for {zip_name}"
                    return result
                total_dl = 0
                with client.stream("GET", eff_zip_url) as rz:
                    rz.raise_for_status()
                    with zip_path.open("wb") as fh:
                        for chunk in rz.iter_bytes(chunk_size=256 * 1024):
                            total_dl += len(chunk)
                            if total_dl > _MAX_BUNDLE_ZIP_BYTES:
                                result.ok = False
                                result.error = (
                                    f"Bundle download exceeded {_MAX_BUNDLE_ZIP_BYTES} byte limit"
                                )
                                return result
                            fh.write(chunk)
        except (httpx.HTTPError, OSError) as exc:
            result.ok = False
            result.error = f"Bundle download failed: {exc}"
            return result

        if not verify_sha256_file(zip_path, expected):
            result.ok = False
            result.error = f"Bundle update aborted: SHA-256 mismatch for {zip_name}"
            return result

        shutil.rmtree(stage_dir, ignore_errors=True)
        stage_dir.mkdir(parents=True, exist_ok=True)
        try:
            safe_extract_archive(zip_path, stage_dir)
        except Exception as exc:  # noqa: BLE001 — fail closed on any archive error
            shutil.rmtree(stage_dir, ignore_errors=True)
            result.ok = False
            result.error = f"Bundle extraction failed: {exc}"
            return result

        result.ok = True
        result.updated = True
        result.current_sha = tag
        result.steps.append(f"Verified SHA-256 and staged bundle update {zip_name} -> {stage_dir}")
        return result


def _is_benign_uv_lock_error(err: str) -> bool:
    lo = (err or "").lower()
    return any(
        tok in lo
        for tok in ("access is denied", "winerror 5", "winerror 32", "being used by another process")
    )


def perform_update(
    *,
    app_dir: Path | None = None,
    branch: str | None = None,
    agent_only: bool = False,
    rebuild_ui: bool = False,
    restart_services: bool = True,
    force: bool = False,
    check_only: bool = False,
    sync_deps: bool = True,
    with_engine: bool = False,
    engine_backend: EngineBackend = "auto",
    engine_channel: EngineChannel | None = None,
    progress: TerminalProgress | None = None,
) -> UpdateResult:
    step_ctx = progress.step if progress is not None else null_step
    resolved = resolve_app_dir(app_dir)
    meta = read_install_meta()
    effective_agent_only = agent_only or bool(meta.get("agent_only", False))

    with step_ctx("Checking upstream git status"):
        status = check_update(app_dir=resolved, branch=branch, fetch_remote=True)
    result = UpdateResult(
        ok=True,
        previous_sha=status.local_sha,
        current_sha=status.local_sha,
    )
    if status.error:
        result.ok = False
        result.error = status.error
        return result

    if check_only:
        result.commits_pulled = status.behind_count
        result.steps.append(
            f"Up to date at {status.branch}@{status.local_sha}"
            if not status.update_available
            else f"{status.behind_count} update commit(s) available: {status.local_sha} -> {status.remote_sha}"
        )
        if with_engine or read_engine_meta():
            eff_ch = resolve_engine_channel(engine_channel)
            with step_ctx(f"Checking upstream engine releases ({eff_ch} channel)"):
                eng = get_engine_status(
                    check_remote=True, backend_override=engine_backend, channel=eff_ch
                )
            if eng.latest_llama_tag:
                if eng.update_available:
                    result.steps.append(
                        f"Engine update available: llama.cpp -> {eng.latest_llama_tag} "
                        f"({eng.matched_asset or eng.recommended_backend})"
                    )
                else:
                    result.steps.append(f"Engine up to date (llama.cpp {eng.latest_llama_tag})")
            for rt in detect_managed_runtimes():
                if rt.update_available:
                    result.steps.append(
                        f"Managed runtime update available: {rt.name} "
                        f"{rt.current_version or 'unknown'} -> {rt.latest_version}"
                    )
        return result

    if status.dirty and not force:
        result.ok = False
        result.error = (
            "Working tree has uncommitted changes. Commit/stash them first or re-run with --force."
        )
        return result

    if str(meta.get("mode") or "") == "bundle" and status.update_available:
        return _perform_bundle_update(resolved, status, result)

    git_bin = _find_git_bin() or "git"
    remote_name, _ = _resolve_update_remote(resolved, git_bin, meta)
    remote_name = remote_name or "origin"
    old_sha = status.local_sha
    _, prev_full_sha, _ = _run([git_bin, "rev-parse", "HEAD"], cwd=resolved)
    new_full_sha = prev_full_sha
    dashboard_changed = False
    pulled_new_commit = False

    def _fail_with_rollback(err_msg: str) -> UpdateResult:
        result.ok = False
        result.error = err_msg
        if pulled_new_commit and prev_full_sha:
            with step_ctx(f"Rolling back failed update to {old_sha}"):
                rb_ok, rb_steps, rb_err = _rollback_git(
                    resolved, git_bin, prev_full_sha, sync_deps=sync_deps
                )
            result.steps.extend(rb_steps)
            if rb_ok:
                result.rolled_back = True
                result.updated = False
                result.current_sha = old_sha
            elif rb_err:
                result.error = f"{err_msg} (rollback failed: {rb_err})"
        return result

    if status.update_available:
        if str(meta.get("mode") or "") == "managed":
            dirty_now = _dirty_entries(resolved, git_bin)
            if dirty_now and _only_benign_drift(resolved, git_bin, dirty_now):
                restored = _restore_benign_drift(resolved, git_bin, dirty_now)
                if restored:
                    result.steps.append(f"Restored benign managed drift: {', '.join(restored)}")
        target_ref = f"{remote_name}/{status.branch}"
        rc_rev, target_sha, err_rev = _run(
            [git_bin, "rev-parse", "--verify", f"{target_ref}^{{commit}}"],
            cwd=resolved,
        )
        if rc_rev != 0 or not target_sha:
            result.ok = False
            result.error = f"Could not resolve {target_ref}: {err_rev or 'commit not found'}"
            return result

        if os.getenv("SPLITCH_REQUIRE_SIGNED_UPDATES", "").strip().lower() in ("1", "true", "yes"):
            with step_ctx(f"Verifying commit signature on {target_sha[:12]}"):
                rc_sig, _, err_sig = _run(
                    [git_bin, "verify-commit", target_sha],
                    cwd=resolved,
                    timeout=10.0,
                )
            if rc_sig != 0:
                result.ok = False
                result.error = (
                    f"Signed update verification failed (SPLITCH_REQUIRE_SIGNED_UPDATES=1) "
                    f"for {target_ref} ({target_sha[:12]}): {err_sig or 'missing or untrusted signature'}"
                )
                return result

        rc_diff, diff_out, _ = _run(
            [git_bin, "diff", "--name-only", f"HEAD..{target_sha}"],
            cwd=resolved,
        )
        if rc_diff == 0 and any(line.startswith("dashboard/") for line in diff_out.splitlines()):
            dashboard_changed = True

        with step_ctx(f"Fast-forwarding {status.behind_count} commit(s) to {target_sha[:12]}"):
            rc_pull, _, err_pull = _run(
                [git_bin, "merge", "--ff-only", target_sha],
                cwd=resolved,
                timeout=30.0,
            )
        if rc_pull != 0:
            result.ok = False
            result.error = f"Fast-forward merge failed: {err_pull}"
            return result

        _, new_sha, _ = _run([git_bin, "rev-parse", "--short", "HEAD"], cwd=resolved)
        _, new_full_sha, _ = _run([git_bin, "rev-parse", "HEAD"], cwd=resolved)
        pulled_new_commit = bool(new_full_sha and new_full_sha != prev_full_sha)
        result.updated = True
        result.current_sha = new_sha
        result.commits_pulled = status.behind_count
        result.steps.append(
            f"Pulled {status.behind_count} commit(s) on {status.branch}: {old_sha} -> {new_sha}"
        )
    else:
        result.steps.append(f"Git already up to date at {status.branch}@{old_sha}")

    if with_engine:
        with step_ctx("Checking managed runtimes (uv, Node.js)"):
            rt_results = update_managed_runtimes(force=force)
        for rt_res in rt_results:
            if rt_res.install_path or not rt_res.ok:
                result.steps.extend(rt_res.steps)
            if not rt_res.ok:
                result.ok = False
                result.error = f"Managed runtime update failed ({rt_res.name}): {rt_res.error}"
                return result
            if rt_res.updated:
                result.updated = True

    if sync_deps and (result.updated or force):
        uv_bin = shutil.which("uv")
        if uv_bin:
            is_managed = str(meta.get("mode") or "") == "managed"
            uv_cmd = _uv_sync_cmd(uv_bin, resolved, meta, frozen=True)
            if "--extra" in uv_cmd:
                meta["desktop_extra"] = True
            with step_ctx(f"Syncing Python environment ({' '.join(uv_cmd[1:])})"):
                rc_uv, _, err_uv = _run(uv_cmd, cwd=resolved, timeout=180.0)
            if rc_uv != 0 and "--frozen" in uv_cmd:
                fb_cmd = _uv_sync_cmd(uv_bin, resolved, meta, frozen=False)
                with step_ctx(f"Retrying Python sync ({' '.join(fb_cmd[1:])})"):
                    rc_uv, _, err_uv = _run(fb_cmd, cwd=resolved, timeout=180.0)
                if rc_uv == 0 and is_managed:
                    _run([git_bin, "checkout", "--", "uv.lock"], cwd=resolved, timeout=10.0)
                uv_cmd = fb_cmd
            if rc_uv != 0:
                if sys.platform == "win32" and _is_benign_uv_lock_error(err_uv) and _has_other_venv_python_procs(resolved):
                    helper = write_windows_update_helper(resolved, os.getpid(), uv_cmd)
                    result.steps.append(
                        f"Staged detached Windows uv sync helper (files locked by live process): {helper}"
                    )
                    ps_bin = shutil.which("powershell") or shutil.which("pwsh")
                    if ps_bin:
                        with contextlib.suppress(OSError):
                            popen_hidden(
                                [ps_bin, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(helper)],
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                stdin=subprocess.DEVNULL,
                            )
                else:
                    return _fail_with_rollback(f"uv sync failed: {err_uv}")
            else:
                result.steps.append(f"Synchronized Python environment via uv {' '.join(uv_cmd[1:])}")
        else:
            result.steps.append("Skipped uv sync (uv not found on PATH)")

    dist_missing = not (resolved / "dashboard" / "dist" / "index.html").exists()
    should_build_ui = (
        not effective_agent_only
        and (resolved / "dashboard" / "package.json").exists()
        and (rebuild_ui or dashboard_changed or dist_missing)
    )
    if should_build_ui:
        ok_ui, err_ui = _rebuild_dashboard_bundle(
            resolved,
            step_ctx=step_ctx,
            require_node_error="Node.js 20+ required to rebuild dashboard (or pass --agent-only)",
        )
        if not ok_ui:
            return _fail_with_rollback(err_ui or "Dashboard build failed")
        result.ui_rebuilt = True
        result.steps.append("Rebuilt dashboard bundle (tsc -b && vite build)")

    if with_engine:
        eff_ch = resolve_engine_channel(engine_channel)
        eng_meta = read_engine_meta()
        prev_eng_backend = str(eng_meta.get("backend") or "").strip().lower()
        eng_target: EngineTarget = (
            "ollama" if str(eng_meta.get("engine") or "") == "ollama" else "llama.cpp"
        )
        eng_res = install_or_update_engine(
            eng_target,
            backend=engine_backend,
            channel=eff_ch,
            force=force,
            progress=progress,
        )
        result.steps.extend(eng_res.steps)
        if not eng_res.ok:
            result.ok = False
            result.error = f"Engine update failed: {eng_res.error}"
            return result
        if eng_res.action in ("install", "update"):
            result.updated = True
            if (
                prev_eng_backend
                and eng_res.backend
                and prev_eng_backend != eng_res.backend.lower()
            ):
                result.steps.append(
                    f"Upgraded {eng_target} backend: {prev_eng_backend} -> {eng_res.backend} ({eng_res.current_tag})"
                )
        if read_sd_engine_meta():
            sd_res = install_or_update_engine(
                "sd.cpp", backend=engine_backend, channel=eff_ch, force=force, progress=progress
            )
            result.steps.extend(sd_res.steps)
            if not sd_res.ok and sd_res.error:
                result.steps.append(f"sd.cpp update warning: {sd_res.error}")
            elif sd_res.ok and sd_res.action in ("install", "update"):
                result.updated = True
        if read_mlx_engine_meta():
            mlx_res = install_or_update_engine(
                "mlx-lm", backend=engine_backend, channel=eff_ch, force=force, progress=progress
            )
            result.steps.extend(mlx_res.steps)
            if not mlx_res.ok and mlx_res.error:
                result.steps.append(f"mlx-lm update warning: {mlx_res.error}")
            elif mlx_res.ok and mlx_res.action in ("install", "update"):
                result.updated = True
        from backend.shared.strata_manager import read_strata_engine_meta

        if read_strata_engine_meta():
            st_res = install_or_update_engine(
                "strata", backend=engine_backend, channel=eff_ch, force=force, progress=progress
            )
            result.steps.extend(st_res.steps)
            if not st_res.ok and st_res.error:
                result.steps.append(f"strata update warning: {st_res.error}")
            elif st_res.ok and st_res.action in ("install", "update"):
                result.updated = True

    if restart_services and (result.updated or result.ui_rebuilt):
        with step_ctx("Reconciling & restarting active services"):
            reconciled = reconcile_os_services()
            if reconciled:
                result.steps.extend(reconciled)
            restarted = _restart_active_services()
        result.restarted_services = restarted
        if restarted:
            result.steps.append(f"Restarted active services: {', '.join(restarted)}")

    if meta or pulled_new_commit:
        if pulled_new_commit and prev_full_sha:
            meta["previous_sha"] = old_sha
            meta["previous_full_sha"] = prev_full_sha
            meta["current_full_sha"] = new_full_sha
        meta["updated_at"] = time.time()
        write_install_meta(meta)

    return result


def perform_rollback(
    *,
    app_dir: Path | None = None,
    to_sha: str | None = None,
    agent_only: bool = False,
    rebuild_ui: bool = False,
    restart_services: bool = True,
    sync_deps: bool = True,
    force: bool = False,
    progress: TerminalProgress | None = None,
) -> UpdateResult:
    """Roll back Splitch to the previously recorded working git SHA (or an explicit `--to <sha>`)."""
    step_ctx = progress.step if progress is not None else null_step
    resolved = resolve_app_dir(app_dir)
    meta = read_install_meta()
    effective_agent_only = agent_only or bool(meta.get("agent_only", False))
    git_bin = _find_git_bin()
    if not git_bin or not (resolved / ".git").exists():
        return UpdateResult(
            ok=False,
            error="Not a git checkout; manual rollback requires a git installation.",
        )

    _, cur_short, _ = _run([git_bin, "rev-parse", "--short", "HEAD"], cwd=resolved)
    _, cur_full, _ = _run([git_bin, "rev-parse", "HEAD"], cwd=resolved)
    if not force:
        rc_st, porcelain, err_st = _run([git_bin, "status", "--porcelain"], cwd=resolved)
        if rc_st != 0 or bool(porcelain.strip()):
            return UpdateResult(
                ok=False,
                previous_sha=cur_short,
                current_sha=cur_short,
                error=(
                    f"git status check failed ({err_st}); pass --force to roll back anyway."
                    if rc_st != 0
                    else "Working tree has uncommitted changes. Commit/stash them first or re-run rollback with --force."
                ),
            )
    target = (
        (to_sha or "").strip()
        or str(meta.get("previous_full_sha") or "").strip()
        or str(meta.get("previous_sha") or "").strip()
    )
    if not target:
        return UpdateResult(
            ok=False,
            previous_sha=cur_short,
            current_sha=cur_short,
            error="No previous SHA recorded in install_meta.json; pass --to <commit-sha> explicitly.",
        )

    if not _HEX_SHA_RE.fullmatch(target):
        return UpdateResult(
            ok=False,
            previous_sha=cur_short,
            current_sha=cur_short,
            error=f"Invalid rollback SHA '{target}': expected 7-40 hex characters.",
        )

    rc_ver, target_full, err_ver = _run(
        [git_bin, "rev-parse", "--verify", "--end-of-options", f"{target}^{{commit}}"],
        cwd=resolved,
    )
    if rc_ver != 0 or not target_full:
        return UpdateResult(
            ok=False,
            previous_sha=cur_short,
            current_sha=cur_short,
            error=f"Invalid rollback target '{target}': {err_ver or 'commit not found'}",
        )

    if os.getenv("SPLITCH_REQUIRE_SIGNED_UPDATES", "").strip().lower() in ("1", "true", "yes"):
        with step_ctx(f"Verifying commit signature on {target_full[:12]}"):
            rc_sig, _, err_sig = _run(
                [git_bin, "verify-commit", target_full],
                cwd=resolved,
                timeout=10.0,
            )
        if rc_sig != 0:
            return UpdateResult(
                ok=False,
                previous_sha=cur_short,
                current_sha=cur_short,
                error=(
                    f"Signed rollback verification failed (SPLITCH_REQUIRE_SIGNED_UPDATES=1) "
                    f"for {target_full[:12]}: {err_sig or 'missing or untrusted signature'}"
                ),
            )

    dashboard_changed = False
    rc_diff, diff_out, _ = _run(
        [git_bin, "diff", "--name-only", f"HEAD..{target_full}"],
        cwd=resolved,
    )
    if rc_diff == 0 and any(line.startswith("dashboard/") for line in diff_out.splitlines()):
        dashboard_changed = True

    with step_ctx(f"Rolling back git checkout to {target_full[:8]}"):
        rb_ok, rb_steps, rb_err = _rollback_git(
            resolved, git_bin, target_full, sync_deps=sync_deps
        )
    if not rb_ok:
        return UpdateResult(
            ok=False,
            previous_sha=cur_short,
            current_sha=cur_short,
            steps=rb_steps,
            error=rb_err,
        )

    _, new_short, _ = _run([git_bin, "rev-parse", "--short", "HEAD"], cwd=resolved)
    result = UpdateResult(
        ok=True,
        updated=True,
        rolled_back=True,
        previous_sha=cur_short,
        current_sha=new_short,
        steps=rb_steps,
    )

    should_build_ui = (
        not effective_agent_only
        and (resolved / "dashboard" / "package.json").exists()
        and (rebuild_ui or dashboard_changed)
    )
    if should_build_ui:
        ok_ui, err_ui = _rebuild_dashboard_bundle(
            resolved,
            step_ctx=step_ctx,
            install_label="Installing dashboard dependencies for rolled-back revision",
            build_label="Rebuilding dashboard bundle for rolled-back revision",
        )
        if ok_ui:
            result.ui_rebuilt = True
            result.steps.append("Rebuilt dashboard bundle (tsc -b && vite build)")
        elif err_ui is not None:
            result.ok = False
            result.error = f"Rollback succeeded in git, but dashboard rebuild failed: {err_ui}"
            return result

    if restart_services:
        with step_ctx("Restarting active services"):
            restarted = _restart_active_services()
        result.restarted_services = restarted
        if restarted:
            result.steps.append(f"Restarted active services: {', '.join(restarted)}")

    meta["previous_sha"] = cur_short
    meta["previous_full_sha"] = cur_full
    meta["current_full_sha"] = target_full
    meta["updated_at"] = time.time()
    write_install_meta(meta)
    return result


def fix_doctor_issues(
    *,
    app_dir: Path | None = None,
    engine: EngineTarget = "llama.cpp",
    backend: EngineBackend = "auto",
    with_media: bool = False,
    progress: TerminalProgress | None = None,
) -> list[str]:
    """Attempt safe local remediation for missing engine binary or unbuilt dashboard."""
    step_ctx = progress.step if progress is not None else null_step
    resolved = resolve_app_dir(app_dir)
    with step_ctx("Inspecting environment"):
        report = run_doctor(app_dir=resolved, check_engine_updates=True)
    actions: list[str] = []

    by_name = {c.name: c for c in report.checks}

    dist_chk = by_name.get("dashboard_dist")
    if dist_chk and dist_chk.status == "warn" and (resolved / "dashboard" / "package.json").exists():
        ok_ui, err_ui = _rebuild_dashboard_bundle(
            resolved,
            step_ctx=step_ctx,
            require_node_error="Cannot rebuild dashboard: Node.js 20+ not found (re-run install.sh)",
        )
        if ok_ui:
            actions.append("Rebuilt missing dashboard bundle (dashboard/dist)")
        elif err_ui:
            actions.append(err_ui)

    eng_chk = by_name.get("engine_binary")
    if eng_chk and eng_chk.status == "warn":
        res = install_or_update_engine(engine, backend=backend, progress=progress)
        if res.ok:
            actions.extend(res.steps)
        else:
            actions.append(f"Engine install/update failed: {res.error}")

    if with_media or engine == "sd.cpp":
        sd_res = install_or_update_engine("sd.cpp", backend=backend, progress=progress)
        if sd_res.ok:
            actions.extend(sd_res.steps)
        else:
            actions.append(f"Media engine (sd.cpp) install failed: {sd_res.error}")

    # Run all declarative version-synced repair rules idempotently
    from backend.shared.doctor_registry import DoctorContext, run_registry_repairs

    data_root = default_data_root()
    data_dir = Path(os.getenv("SPLITCH_DATA_DIR", str(data_root / "data")))
    meta = read_install_meta()
    reg_ctx = DoctorContext(
        app_dir=resolved,
        data_root=data_root,
        data_dir=data_dir,
        meta=dict(meta),
        install_mode=str(meta.get("mode") or "source"),
        auto_apply_service_install=True,
    )
    reg_actions = run_registry_repairs(reg_ctx)
    actions.extend(reg_actions)

    # Restart failing engine service if not already restarted by a registry rule
    svc_chk = by_name.get("engine_service")
    already_restarted = any(
        a.startswith(("Restarted ", "Installed persistent llama-server")) for a in reg_actions
    )
    if svc_chk and svc_chk.status in ("error", "warn") and not already_restarted:
        kind, llama_unit, _cfg_path, _exec_args = _read_active_llama_exec_args()
        if kind == "systemd" and shutil.which("systemctl"):
            _run(["systemctl", "--user", "daemon-reload"], timeout=8.0)
            _run(["systemctl", "--user", "reset-failed", llama_unit], timeout=5.0)
            rc_r, _, _ = _run(["systemctl", "--user", "restart", llama_unit], timeout=12.0)
            if rc_r == 0:
                actions.append(f"Restarted {llama_unit}")
        elif kind == "launchd" and shutil.which("launchctl"):
            uid = os.getuid()
            rc_k, _, _ = _run(
                ["launchctl", "kickstart", "-k", f"gui/{uid}/{llama_unit}"],
                timeout=10.0,
            )
            if rc_k == 0:
                actions.append(f"Restarted LaunchAgent {llama_unit}")

    if not actions:
        actions.append("Nothing to fix — all auto-remediable checks are already healthy")
    return actions
