"""Environment doctor probes for accelerators, local engines, media engines, and OS services."""

from __future__ import annotations

import contextlib
import os
import platform
import re
import shutil
import sys
from pathlib import Path
from typing import Any

import httpx

from backend.shared.engines import read_engine_meta
from backend.shared.updater.env import _run
from backend.shared.updater.models import DoctorCheck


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
        tracked = [
            u
            for u in ("splitch-llama.service", "splitch-agent.service", "splitch-router.service")
            if (unit_dir / u).is_file()
        ]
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
