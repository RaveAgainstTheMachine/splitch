"""
Cross-platform multi-GPU & heterogeneous GPU discovery and telemetry probing.

Supports homogeneous AND mixed-vendor combinations on a single host:
  - NVIDIA (1..N cards via `nvidia-smi` + per-GPU `pmon` PID attribution)
  - AMD (1..N cards via `rocm-smi --json` + Linux DRM sysfs fallback)
  - Intel (Arc / Data Center / iGPU via `xpu-smi` + Linux DRM sysfs fallback)
  - Apple Silicon (Unified memory via `sysctl`)
  - Any other GPU (Vulkan `vulkaninfo --summary` + Linux DRM sysfs + Windows CIM)

Deduplicates physical adapters across probes using normalized PCI bus IDs and
computes aggregate telemetry + optimal inference backend (auto-selecting Vulkan
for mixed-vendor multi-GPU hosts so llama-server spans all cards).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import psutil

from backend.shared.models import GpuDevice, GpuProcess, GpuVendor
from backend.shared.subproc import run_hidden, win_async_subprocess_kwargs

LLM_PROCESS_TOKENS = (
    "llama-server",
    "llama_server",
    "llama-cli",
    "ollama",
    "vllm",
    "lm-studio",
    "lmstudio",
    "koboldcpp",
    "exllama",
    "sd-server",
    "sd-cli",
    "strata-server",
    "strata_server",
    "jeveration",
    "jeveration_worker",
    "comfyui",
    "colibri",
)

PCI_VENDOR_MAP: dict[str, GpuVendor] = {
    "0x10de": "nvidia",
    "10de": "nvidia",
    "0x1002": "amd",
    "1002": "amd",
    "0x8086": "intel",
    "8086": "intel",
    "0x106b": "apple",
    "106b": "apple",
}


def normalize_bus_id(raw: str | None) -> str | None:
    """Normalize PCI bus IDs like `00000000:01:00.0` or `0000:01:00.0` -> `0000:01:00.0`."""
    if not raw:
        return None
    s = raw.strip().lower()
    m = re.search(r"([0-9a-f]{4,8}):([0-9a-f]{2}):([0-9a-f]{2})\.([0-9a-f])", s)
    if not m:
        return None
    domain = m.group(1)[-4:].zfill(4)
    return f"{domain}:{m.group(2)}:{m.group(3)}.{m.group(4)}"


def classify_vendor(raw_vendor: str | None, name: str = "") -> GpuVendor:
    v = (raw_vendor or "").strip().lower()
    if v in PCI_VENDOR_MAP:
        return PCI_VENDOR_MAP[v]
    combo = f"{v} {name}".lower()
    if "nvidia" in combo or "geforce" in combo or "quadro" in combo or "tesla" in combo or "rtx" in combo:
        return "nvidia"
    if "amd" in combo or "radeon" in combo or "instinct" in combo or "ati " in combo:
        return "amd"
    if (
        "intel" in combo
        or "arc " in combo
        or "arc(" in combo
        or "iris" in combo
        or "uhd graphics" in combo
        or "xe graphics" in combo
    ):
        return "intel"
    if "apple" in combo:
        return "apple"
    return "other"


async def _run_async(args: list[str], timeout: float = 3.0) -> tuple[int, str]:
    proc: asyncio.subprocess.Process | None = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            **win_async_subprocess_kwargs(),
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        return proc.returncode or 0, stdout.decode("utf-8", errors="replace").strip()
    except TimeoutError:
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError, OSError):
                proc.kill()
        return -1, ""
    except (FileNotFoundError, OSError):
        return -1, ""


def _run_sync(args: list[str], timeout: float = 3.0) -> tuple[int, str]:
    try:
        proc = run_hidden(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout.strip()
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return -1, ""


def parse_nvidia_pmon(
    output: str, *, managed_pids: set[int] | None = None
) -> list[GpuProcess]:
    """Parse `nvidia-smi pmon -c 1 -s m` with per-GPU index attribution."""
    processes: list[GpuProcess] = []
    for line in output.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = stripped.split(None, 5)
        if len(parts) < 6:
            continue
        gpu_s, pid_s, _ptype, fb_s, _ccpm, cmd = parts
        if pid_s == "-" or fb_s == "-":
            continue
        try:
            gpu_idx = int(gpu_s) if gpu_s.isdigit() else 0
            pid = int(pid_s)
            vram_mb = float(fb_s)
        except ValueError:
            continue
        cmd_lower = cmd.lower()
        is_llm = bool(managed_pids and pid in managed_pids) or any(
            tok in cmd_lower for tok in LLM_PROCESS_TOKENS
        )
        if not is_llm and "python" in cmd_lower and pid > 0:
            with contextlib.suppress(psutil.Error, OSError):
                full_cmd = " ".join(psutil.Process(pid).cmdline()).lower()
                is_llm = any(tok in full_cmd for tok in LLM_PROCESS_TOKENS)
        processes.append(
            GpuProcess(
                pid=pid,
                name=cmd.strip(),
                vram_mb=vram_mb,
                is_llm=is_llm,
                gpu_index=gpu_idx,
            )
        )
    return processes


def parse_nvidia_csv(
    csv_out: str, pmon_out: str = "", *, managed_pids: set[int] | None = None
) -> tuple[list[GpuDevice], list[GpuProcess]]:
    """Parse multi-line `nvidia-smi --query-gpu=...` CSV and attribute `pmon` processes per card."""
    procs = parse_nvidia_pmon(pmon_out, managed_pids=managed_pids) if pmon_out else []
    gpus: list[GpuDevice] = []

    for row_num, raw_line in enumerate(csv_out.splitlines()):
        line = raw_line.strip()
        if not line:
            continue
        cols = [c.strip() for c in line.split(",")]
        if len(cols) < 8:
            continue
        try:
            nv_idx = int(cols[0])
        except ValueError:
            nv_idx = row_num
        name = cols[1]
        bus_id = normalize_bus_id(cols[2])

        def _f(val: str) -> float:
            try:
                return float(val)
            except ValueError:
                return 0.0

        def _f_opt(val: str) -> float | None:
            try:
                return float(val)
            except ValueError:
                return None

        vram_total = _f(cols[3])
        vram_used = _f(cols[4])
        vram_free = _f(cols[5])
        if vram_free == 0.0 and vram_total > vram_used:
            vram_free = round(max(0.0, vram_total - vram_used), 1)
        util = _f(cols[6])
        temp = _f_opt(cols[7])

        card_procs = [p for p in procs if p.gpu_index == nv_idx]
        for p in card_procs:
            p.gpu_bus_id = bus_id
        non_llm = round(sum(p.vram_mb for p in card_procs if not p.is_llm), 1)

        gpus.append(
            GpuDevice(
                index=nv_idx,
                vendor="nvidia",
                name=name,
                bus_id=bus_id,
                vram_total_mb=round(vram_total, 1),
                vram_used_mb=round(vram_used, 1),
                vram_free_mb=round(vram_free, 1),
                util_percent=round(util, 1),
                temp_c=temp,
                non_llm_vram_mb=non_llm,
                is_unified=False,
                backend_hint="cuda",
            )
        )
    return gpus, procs


def _find_rocm_bin(name: str) -> str | None:
    """Locate `amd-smi` or `rocm-smi` on PATH or under standard `/opt/rocm/bin` install prefix."""
    hit = shutil.which(name)
    if hit:
        return hit
    try:
        return shutil.which(name, path="/opt/rocm/bin")
    except TypeError:
        return None


def parse_rocm_json(raw_json: str) -> list[GpuDevice]:
    """Parse ALL AMD ROCm cards from `rocm-smi ... --json` output (tolerates ROCm 10+ WARNING prefixes)."""
    if not raw_json:
        return []
    cleaned = raw_json.strip()
    brace_idx = cleaned.find("{")
    if brace_idx > 0:
        cleaned = cleaned[brace_idx:]
    try:
        data = json.loads(cleaned)
    except ValueError:
        return []
    if not isinstance(data, dict):
        return []

    gpus: list[GpuDevice] = []
    for card_key, card in sorted(data.items()):
        if not isinstance(card, dict):
            continue
        name = str(
            card.get("Card Series")
            or card.get("Card model")
            or card.get("Card Model")
            or f"AMD GPU ({card_key})"
        )
        sku = str(card.get("Card SKU") or "")
        bus_id = normalize_bus_id(
            str(card.get("PCI Bus") or card.get("Bus") or card.get("PCI ID") or "")
        )
        try:
            total_b = float(card.get("VRAM Total Memory (B)", 0) or 0)
            used_b = float(card.get("VRAM Total Used Memory (B)", 0) or 0)
        except (ValueError, TypeError):
            total_b, used_b = 0.0, 0.0
        total_mb = round(total_b / (1024 * 1024), 1)
        used_mb = round(used_b / (1024 * 1024), 1)
        free_mb = round(max(0.0, total_mb - used_mb), 1)
        try:
            util = float(card.get("GPU use (%)", 0.0) or 0.0)
        except (ValueError, TypeError):
            util = 0.0
        temp_raw = (
            card.get("Temperature (Sensor edge) (C)")
            or card.get("Temperature (Sensor junction) (C)")
        )
        try:
            temp = float(temp_raw) if temp_raw is not None else None
        except (ValueError, TypeError):
            temp = None
        is_unified = _is_amd_igpu(f"{name} {sku}".strip(), total_mb)

        gpus.append(
            GpuDevice(
                index=len(gpus),
                vendor="amd",
                name=name,
                bus_id=bus_id,
                vram_total_mb=total_mb,
                vram_used_mb=used_mb,
                vram_free_mb=free_mb,
                util_percent=round(util, 1),
                temp_c=temp,
                non_llm_vram_mb=0.0,
                is_unified=is_unified,
                backend_hint="rocm",
            )
        )
    return gpus


def parse_amd_smi_json(raw_json: str) -> list[GpuDevice]:
    """Parse AMD ROCm 6.x/7.x `amd-smi metric --json` / `amd-smi static --json` output."""
    if not raw_json:
        return []
    try:
        data = json.loads(raw_json)
    except ValueError:
        return []
    items = data.get("gpu_data") if isinstance(data, dict) else data
    if not isinstance(items, list):
        return []

    def _num(val: Any) -> float:
        if isinstance(val, (int, float)):
            return float(val)
        if isinstance(val, dict):
            return _num(val.get("value"))
        if isinstance(val, str):
            m = re.search(r"[-+]?\d+(?:\.\d+)?", val)
            return float(m.group(0)) if m else 0.0
        return 0.0

    gpus: list[GpuDevice] = []
    for entry in items:
        if not isinstance(entry, dict):
            continue
        asic = entry.get("asic") if isinstance(entry.get("asic"), dict) else {}
        bus_obj = entry.get("bus") if isinstance(entry.get("bus"), dict) else {}
        mem = entry.get("mem_usage") if isinstance(entry.get("mem_usage"), dict) else {}
        vram = entry.get("vram") if isinstance(entry.get("vram"), dict) else {}
        usage = entry.get("usage") if isinstance(entry.get("usage"), dict) else {}
        temp_obj = entry.get("temperature") if isinstance(entry.get("temperature"), dict) else {}

        name = str(
            asic.get("market_name")
            or entry.get("market_name")
            or entry.get("product_name")
            or f"AMD ROCm GPU {len(gpus)}"
        )
        bus_id = normalize_bus_id(
            str(bus_obj.get("bdf") or entry.get("bdf") or entry.get("bus_id") or "")
        )
        total_mb = _num(mem.get("total_vram")) or _num(vram.get("size"))
        used_mb = _num(mem.get("used_vram"))
        free_mb = _num(mem.get("free_vram")) or max(0.0, total_mb - used_mb)
        util = _num(usage.get("gfx_activity"))
        temp_raw = temp_obj.get("edge") or temp_obj.get("hotspot") or temp_obj.get("junction")
        temp_c = round(_num(temp_raw), 1) if temp_raw is not None else None
        is_unified = _is_amd_igpu(name, total_mb)
        if is_unified and total_mb <= 1024.0:
            total_mb, used_mb, free_mb = _shared_igpu_vram_budget_mb()

        gpus.append(
            GpuDevice(
                index=len(gpus),
                vendor="amd",
                name=name,
                bus_id=bus_id,
                vram_total_mb=round(total_mb, 1),
                vram_used_mb=round(used_mb, 1),
                vram_free_mb=round(max(0.0, free_mb), 1),
                util_percent=round(util, 1),
                temp_c=temp_c,
                non_llm_vram_mb=0.0,
                is_unified=is_unified,
                backend_hint="rocm",
            )
        )
    return gpus


def _is_amd_igpu(name: str, dedicated_vram_mb: float = 0.0) -> bool:
    """Return True if an AMD GPU name/VRAM signature indicates an integrated APU (shared RAM/GTT)."""
    low = (name or "").lower()
    if any(tok in low for tok in ("rx ", "radeon rx", "radeon pro", "instinct", "firepro", "w7", "w6")):
        return False
    if any(
        tok in low
        for tok in (
            "raphael",
            "granite ridge",
            "phoenix",
            "hawk point",
            "strix",
            "rembrandt",
            "cezanne",
            "renoir",
            "610m",
            "680m",
            "780m",
            "880m",
            "890m",
            "8060s",
            "vega 7",
            "vega 8",
            "vega",
            "apu",
        )
    ):
        return dedicated_vram_mb <= 4096.0
    if any(tok in low for tok in ("radeon(tm) graphics", "amd radeon graphics", "radeon graphics", "amd radeon")):
        return 0.0 <= dedicated_vram_mb <= 4096.0 if "graphics" in low else 0.0 < dedicated_vram_mb <= 1024.0
    return 0.0 <= dedicated_vram_mb <= 1024.0


def _is_intel_igpu(name: str, dedicated_vram_mb: float = 0.0) -> bool:
    """Return True if an Intel GPU name/VRAM signature indicates an integrated GPU (shared RAM)."""
    low = name.lower()
    if any(tok in low for tok in ("uhd", "iris", "hd graphics", "xe graphics")):
        return True
    # Discrete Intel Arc (A380/A750/A770/B580) has >= 4 GB dedicated VRAM; Core Ultra Arc iGPU does not
    if ("intel(r) graphics" in low or "arc(tm) graphics" in low) and dedicated_vram_mb < 2048.0:
        return True
    return dedicated_vram_mb == 0.0 and "arc" not in low


def _shared_igpu_vram_budget_mb() -> tuple[float, float, float]:
    """Return `(total_mb, used_mb, free_mb)` using WDDM/DRM 50% shared system RAM budget."""
    mem = psutil.virtual_memory()
    total_mb = round((mem.total / (1024 * 1024)) * 0.5, 1)
    avail_mb = round(mem.available / (1024 * 1024), 1)
    free_mb = round(min(avail_mb, total_mb), 1)
    used_mb = round(max(0.0, total_mb - free_mb), 1)
    return total_mb, used_mb, free_mb


def parse_xpu_smi_stats_json(raw_json: str) -> dict[str, float | None]:
    """Parse live util %, VRAM used MB, and GPU temp C from `xpu-smi stats -d <id> -j`."""
    if not raw_json:
        return {}
    try:
        data = json.loads(raw_json)
    except ValueError:
        return {}
    metrics = data.get("device_level") if isinstance(data, dict) else None
    if not isinstance(metrics, list):
        return {}
    out: dict[str, float | None] = {}
    for entry in metrics:
        if not isinstance(entry, dict):
            continue
        mtype = str(entry.get("metrics_type") or "").upper()
        val = entry.get("value")
        if not isinstance(val, (int, float)):
            continue
        if "GPU_UTILIZATION" in mtype:
            out["util_percent"] = round(float(val), 1)
        elif "GPU_MEMORY_USED" in mtype:
            # xpu-smi reports memory_used in MiB
            out["vram_used_mb"] = round(float(val), 1)
        elif "GPU_CORE_TEMPERATURE" in mtype or "GPU_TEMP" in mtype:
            out["temp_c"] = round(float(val), 1)
    return out


def _decode_reg_qword(raw: Any) -> int:
    """Decode Windows registry `HardwareInformation.qwMemorySize` (int/float or REG_BINARY byte list)."""
    if isinstance(raw, (int, float)) and raw > 0:
        return int(raw)
    if isinstance(raw, (list, tuple)) and raw and all(isinstance(b, int) and 0 <= b <= 255 for b in raw):
        return int.from_bytes(bytes(raw), byteorder="little", signed=False)
    return 0


def parse_windows_cim_json(raw_json: str, reg_vram_json: str = "") -> list[GpuDevice]:
    """
    Parse Windows `Win32_VideoController` JSON combined with optional 64-bit registry
    `HardwareInformation.qwMemorySize` JSON (which fixes WMI's 4 GB uint32 AdapterRAM cap)
    and WDDM 50% shared RAM budgeting for Intel and AMD integrated GPUs.
    """
    if not raw_json:
        return []
    try:
        parsed = json.loads(raw_json)
        items = parsed if isinstance(parsed, list) else [parsed]
    except ValueError:
        return []

    reg_vram_by_name: dict[str, float] = {}
    if reg_vram_json:
        try:
            reg_parsed = json.loads(reg_vram_json)
            reg_items = reg_parsed if isinstance(reg_parsed, list) else [reg_parsed]
            for rit in reg_items:
                if not isinstance(rit, dict):
                    continue
                rname = str(rit.get("DriverDesc") or "").strip().lower()
                qmem = _decode_reg_qword(rit.get("qwMemorySize"))
                if rname and qmem > 0:
                    mb = round(float(qmem) / (1024 * 1024), 1)
                    reg_vram_by_name[rname] = max(reg_vram_by_name.get(rname, 0.0), mb)
        except ValueError:
            pass

    gpus: list[GpuDevice] = []
    for item in items:
        if not isinstance(item, dict) or not item.get("Name"):
            continue
        name = str(item["Name"]).strip()
        if "microsoft basic" in name.lower() or "virtual" in name.lower():
            continue
        pnp = str(item.get("PNPDeviceID") or "")
        vend_m = re.search(r"VEN_([0-9A-Fa-f]{4})", pnp)
        vendor = classify_vendor(f"0x{vend_m.group(1)}" if vend_m else None, name)
        bus_id: str | None = None
        raw_loc = str(item.get("LocationInfo") or item.get("BusId") or "")
        if raw_loc:
            loc_m = re.search(
                r"bus\s+(\d+)\s*,\s*device\s+(\d+)\s*,\s*function\s+(\d+)",
                raw_loc,
                re.IGNORECASE,
            )
            if loc_m:
                bus_id = f"0000:{int(loc_m.group(1)):02x}:{int(loc_m.group(2)):02x}.{int(loc_m.group(3))}"
            else:
                bus_id = normalize_bus_id(raw_loc)
        ram_b = item.get("AdapterRAM") or 0
        wmi_mb = round(float(ram_b) / (1024 * 1024), 1) if isinstance(ram_b, (int, float)) and ram_b > 0 else 0.0
        vram_mb = max(wmi_mb, reg_vram_by_name.get(name.lower(), 0.0))
        vram_used = 0.0
        vram_free = vram_mb
        is_unified = False
        if (vendor == "intel" and _is_intel_igpu(name, vram_mb)) or (
            vendor == "amd" and _is_amd_igpu(name, vram_mb)
        ):
            is_unified = True
            vram_mb, vram_used, vram_free = _shared_igpu_vram_budget_mb()
        gpus.append(
            GpuDevice(
                index=len(gpus),
                vendor=vendor,
                name=name,
                bus_id=bus_id,
                vram_total_mb=vram_mb,
                vram_used_mb=vram_used,
                vram_free_mb=vram_free,
                is_unified=is_unified,
                backend_hint="cuda" if vendor == "nvidia" else "vulkan",
            )
        )
    return gpus


def parse_xpu_smi_json(raw_json: str) -> list[GpuDevice]:
    """Parse Intel Arc / Data Center GPUs from `xpu-smi discovery -j`."""
    if not raw_json:
        return []
    try:
        data = json.loads(raw_json)
    except ValueError:
        return []
    devices = data.get("device_list") if isinstance(data, dict) else None
    if not isinstance(devices, list):
        return []

    gpus: list[GpuDevice] = []
    for item in devices:
        if not isinstance(item, dict):
            continue
        name = str(item.get("device_name") or "Intel GPU").strip()
        bus_id = normalize_bus_id(str(item.get("pci_bdf_address") or ""))
        vram_mb = 0.0
        raw_mem = str(item.get("memory_physical_size_byte") or "")
        if raw_mem.isdigit():
            vram_mb = round(int(raw_mem) / (1024 * 1024), 1)
        gpus.append(
            GpuDevice(
                index=len(gpus),
                vendor="intel",
                name=name,
                bus_id=bus_id,
                vram_total_mb=vram_mb,
                vram_used_mb=0.0,
                vram_free_mb=vram_mb,
                util_percent=0.0,
                temp_c=None,
                non_llm_vram_mb=0.0,
                is_unified=False,
                backend_hint="vulkan",
            )
        )
    return gpus


def probe_linux_drm_sysfs(drm_root: Path | None = None) -> list[GpuDevice]:
    """
    Probe Linux `/sys/class/drm/card*/device` for AMD, Intel, NVIDIA, and generic PCI GPUs.
    Works without rocm-smi or xpu-smi installed; extracts PCI bus ID, VRAM, busy %, and temp.
    """
    root = drm_root or Path("/sys/class/drm")
    if not root.exists():
        return []

    gpus: list[GpuDevice] = []
    seen_bus: set[str] = set()
    for card_dir in sorted(root.glob("card[0-9]*")):
        if "-" in card_dir.name:  # skip connectors like card0-DP-1
            continue
        dev_dir = card_dir / "device"
        if not dev_dir.is_dir():
            continue

        def _read_txt(p: Path) -> str:
            try:
                return p.read_text(encoding="utf-8", errors="ignore").strip()
            except OSError:
                return ""

        vendor_hex = _read_txt(dev_dir / "vendor")
        device_hex = _read_txt(dev_dir / "device")
        uevent = _read_txt(dev_dir / "uevent")

        bus_id: str | None = None
        driver_name = ""
        for line in uevent.splitlines():
            if line.startswith("PCI_SLOT_NAME="):
                bus_id = normalize_bus_id(line.split("=", 1)[1])
            elif line.startswith("DRIVER="):
                driver_name = line.split("=", 1)[1].strip()

        if not vendor_hex and not bus_id:
            continue
        if bus_id and bus_id in seen_bus:
            continue
        if bus_id:
            seen_bus.add(bus_id)

        vendor = classify_vendor(vendor_hex, driver_name)

        # VRAM (amdgpu exposes mem_info_vram_total/used; intel xe/i915 may expose lmem_total_bytes)
        total_b_raw = _read_txt(dev_dir / "mem_info_vram_total") or _read_txt(
            dev_dir / "lmem_total_bytes"
        )
        used_b_raw = _read_txt(dev_dir / "mem_info_vram_used") or _read_txt(
            dev_dir / "lmem_avail_bytes"
        )
        total_mb = round(int(total_b_raw) / (1024 * 1024), 1) if total_b_raw.isdigit() else 0.0
        if (dev_dir / "mem_info_vram_used").exists() and used_b_raw.isdigit():
            used_mb = round(int(used_b_raw) / (1024 * 1024), 1)
        elif (dev_dir / "lmem_avail_bytes").exists() and used_b_raw.isdigit() and total_mb > 0:
            avail_mb = round(int(used_b_raw) / (1024 * 1024), 1)
            used_mb = round(max(0.0, total_mb - avail_mb), 1)
        else:
            used_mb = 0.0
        free_mb = round(max(0.0, total_mb - used_mb), 1)

        busy_raw = _read_txt(dev_dir / "gpu_busy_percent")
        util = float(busy_raw) if busy_raw.isdigit() else 0.0

        temp_c: float | None = None
        hwmon_root = dev_dir / "hwmon"
        if hwmon_root.is_dir():
            for hw in sorted(hwmon_root.glob("hwmon*")):
                t_raw = _read_txt(hw / "temp1_input")
                if t_raw.isdigit():
                    temp_c = round(int(t_raw) / 1000.0, 1)
                    break

        product_name = _read_txt(dev_dir / "product_name")
        if not product_name:
            v_label = {
                "nvidia": "NVIDIA",
                "amd": "AMD Radeon",
                "intel": "Intel GPU",
                "apple": "Apple",
                "other": "GPU",
            }[vendor]
            dev_suffix = f" ({device_hex})" if device_hex else ""
            product_name = f"{v_label}{dev_suffix}"

        backend_hint = {
            "nvidia": "cuda",
            "amd": "rocm" if Path("/dev/kfd").exists() else "vulkan",
            "intel": "vulkan",
            "apple": "metal",
            "other": "vulkan",
        }[vendor]

        is_unified = False
        if vendor == "intel" and total_mb == 0.0:
            is_unified = True
            total_mb, used_mb, free_mb = _shared_igpu_vram_budget_mb()
        elif vendor == "amd" and _is_amd_igpu(product_name, total_mb):
            is_unified = True
            gtt_total_raw = _read_txt(dev_dir / "mem_info_gtt_total")
            gtt_used_raw = _read_txt(dev_dir / "mem_info_gtt_used")
            if gtt_total_raw.isdigit() and int(gtt_total_raw) > 0:
                gtt_total_mb = round(int(gtt_total_raw) / (1024 * 1024), 1)
                gtt_used_mb = (
                    round(int(gtt_used_raw) / (1024 * 1024), 1) if gtt_used_raw.isdigit() else 0.0
                )
                if gtt_total_mb > total_mb:
                    total_mb = gtt_total_mb
                    used_mb = min(gtt_total_mb, gtt_used_mb)
                    free_mb = round(max(0.0, total_mb - used_mb), 1)
                else:
                    total_mb, used_mb, free_mb = _shared_igpu_vram_budget_mb()
            else:
                total_mb, used_mb, free_mb = _shared_igpu_vram_budget_mb()

        gpus.append(
            GpuDevice(
                index=len(gpus),
                vendor=vendor,
                name=product_name,
                bus_id=bus_id,
                vram_total_mb=total_mb,
                vram_used_mb=used_mb,
                vram_free_mb=free_mb,
                util_percent=round(util, 1),
                temp_c=temp_c,
                non_llm_vram_mb=0.0,
                is_unified=is_unified,
                backend_hint=backend_hint,
            )
        )
    return gpus


def parse_vulkaninfo_summary(output: str) -> list[GpuDevice]:
    """Parse physical GPUs from `vulkaninfo --summary` (skips software CPU devices like llvmpipe)."""
    if not output:
        return []

    blocks = re.split(r"(?m)^\s*GPU\d+:\s*$", output)
    gpus: list[GpuDevice] = []
    for block in blocks[1:]:
        name_m = re.search(r"deviceName\s*=\s*(.+)", block)
        type_m = re.search(r"deviceType\s*=\s*(\S+)", block)
        vend_m = re.search(r"vendorID\s*=\s*(0x[0-9a-fA-F]+)", block)
        if not name_m:
            continue
        name = name_m.group(1).strip()
        dev_type = type_m.group(1).strip() if type_m else ""
        if "CPU" in dev_type.upper() or "llvmpipe" in name.lower() or "swiftshader" in name.lower():
            continue
        vendor = classify_vendor(vend_m.group(1) if vend_m else None, name)
        gpus.append(
            GpuDevice(
                index=len(gpus),
                vendor=vendor,
                name=name,
                bus_id=None,
                vram_total_mb=0.0,
                vram_used_mb=0.0,
                vram_free_mb=0.0,
                util_percent=0.0,
                temp_c=None,
                non_llm_vram_mb=0.0,
                is_unified="INTEGRATED" in dev_type.upper(),
                backend_hint="vulkan",
            )
        )
    return gpus


def merge_gpu_lists(*probe_lists: list[GpuDevice]) -> list[GpuDevice]:
    """
    Merge GPU lists ordered from highest-fidelity vendor probes (nvidia-smi, rocm-smi, xpu-smi)
    to generic fallbacks (DRM sysfs, vulkaninfo), deduplicating by PCI bus ID or vendor+name.
    """
    merged: list[GpuDevice] = []
    by_bus: dict[str, GpuDevice] = {}

    for g_list in probe_lists:
        for dev in g_list:
            bus = normalize_bus_id(dev.bus_id)
            if bus and bus in by_bus:
                existing = by_bus[bus]
                # Enrich missing fields on existing higher-priority record
                if existing.vram_total_mb == 0.0 and dev.vram_total_mb > 0:
                    existing.vram_total_mb = dev.vram_total_mb
                    existing.vram_used_mb = dev.vram_used_mb
                    existing.vram_free_mb = dev.vram_free_mb
                if existing.temp_c is None and dev.temp_c is not None:
                    existing.temp_c = dev.temp_c
                if existing.util_percent == 0.0 and dev.util_percent > 0:
                    existing.util_percent = dev.util_percent
                if existing.name.endswith(")") and not dev.name.endswith(")") and len(dev.name) > len(existing.name):
                    existing.name = dev.name
                continue

            # When a fallback probe lacks PCI bus ID (e.g. vulkaninfo), match against existing same-vendor card
            if not bus:
                norm_name = re.sub(r"[^a-z0-9]+", "", dev.name.lower())
                dup = next(
                    (
                        m
                        for m in merged
                        if m.vendor == dev.vendor
                        and (
                            norm_name in re.sub(r"[^a-z0-9]+", "", m.name.lower())
                            or re.sub(r"[^a-z0-9]+", "", m.name.lower()) in norm_name
                            or (m.bus_id is not None and m.vram_total_mb > 0 and dev.vram_total_mb == 0)
                        )
                    ),
                    None,
                )
                if dup is not None:
                    if dup.name.startswith(("AMD Radeon (", "Intel GPU (", "NVIDIA (", "GPU (")):
                        dup.name = dev.name
                    continue

            copy = dev.model_copy(update={"bus_id": bus})
            merged.append(copy)
            if bus:
                by_bus[bus] = copy

    # Re-index sequentially 0..N-1 for stable display and yield_gpu_indices mapping
    for idx, dev in enumerate(merged):
        dev.index = idx
    return merged


def recommend_backend_from_gpus(
    gpus: list[GpuDevice],
    *,
    os_name: str | None = None,
    arch: str | None = None,
) -> str:
    """
    Pick optimal inference backend for single, homogeneous multi-GPU, or mixed-vendor multi-GPU hosts.
    Mixed-vendor hosts (e.g. NVIDIA + AMD or NVIDIA + Intel) auto-select `vulkan` so `llama-server`
    can unify VRAM across all vendors simultaneously.
    """
    sys_os = (os_name or platform.system()).lower()
    sys_arch = (arch or platform.machine()).lower()
    if sys_os.startswith("darwin") or sys_os == "macos":
        return "metal" if sys_arch in ("arm64", "aarch64") else "cpu"

    if not gpus:
        return "cpu"

    # Prefer discrete GPUs when deciding single vs mixed-vendor so hybrid laptops
    # (e.g. Intel/AMD iGPU + NVIDIA RTX dGPU) select `cuda` instead of `vulkan`.
    discrete = [g for g in gpus if not g.is_unified]
    meaningful = discrete or [g for g in gpus if g.vram_total_mb >= 2048.0] or gpus
    vendors = {g.vendor for g in meaningful}

    if len(vendors) > 1:
        # Mixed-vendor multi-GPU (NVIDIA+AMD, NVIDIA+Intel, AMD+Intel, etc.) -> unified Vulkan
        return "vulkan"

    sole = next(iter(vendors))
    if sole == "nvidia":
        return "cuda"
    if sole == "amd":
        if _find_rocm_bin("amd-smi") or _find_rocm_bin("rocm-smi") or Path("/dev/kfd").exists():
            return "rocm"
        return "vulkan"
    if sole == "apple":
        return "metal"
    return "vulkan"


def summarize_gpus(gpus: list[GpuDevice]) -> dict[str, Any]:
    """Compute backward-compatible aggregate telemetry fields from per-GPU devices."""
    if not gpus:
        return {
            "gpu_name": None,
            "vram_total_mb": 0.0,
            "vram_used_mb": 0.0,
            "vram_free_mb": 0.0,
            "gpu_util_percent": 0.0,
            "gpu_temp_c": None,
            "non_llm_vram_mb": 0.0,
            "gpu_count": 0,
            "gpu_vendors": [],
        }

    if len(gpus) == 1:
        g = gpus[0]
        label = g.name
    else:
        counts: dict[str, int] = {}
        for g in gpus:
            counts[g.name] = counts.get(g.name, 0) + 1
        parts = [f"{cnt}× {name}" if cnt > 1 else name for name, cnt in counts.items()]
        label = " + ".join(parts)

    # On hybrid hosts (discrete dGPU + integrated iGPU), report discrete VRAM capacity
    # instead of inflating VRAM totals with the iGPU's 50% shared system RAM budget.
    discrete = [g for g in gpus if not g.is_unified]
    vram_scope = discrete if discrete else gpus
    temps = [g.temp_c for g in gpus if g.temp_c is not None]
    vendors = sorted({g.vendor for g in gpus})
    return {
        "gpu_name": label,
        "vram_total_mb": round(sum(g.vram_total_mb for g in vram_scope), 1),
        "vram_used_mb": round(sum(g.vram_used_mb for g in vram_scope), 1),
        "vram_free_mb": round(sum(g.vram_free_mb for g in vram_scope), 1),
        "gpu_util_percent": round(max((g.util_percent for g in gpus), default=0.0), 1),
        "gpu_temp_c": max(temps) if temps else None,
        "non_llm_vram_mb": round(sum(g.non_llm_vram_mb for g in gpus), 1),
        "gpu_count": len(gpus),
        "gpu_vendors": vendors,
    }


def parse_mac_ioaccelerator_util(raw: str) -> float:
    """Extract Apple Silicon Metal `Device Utilization %` from `ioreg -r -c IOAccelerator -d 2`."""
    if not raw:
        return 0.0
    m = re.search(r'"Device Utilization %"\s*=\s*(\d+(?:\.\d+)?)', raw)
    if not m:
        return 0.0
    try:
        return round(min(100.0, max(0.0, float(m.group(1)))), 1)
    except ValueError:
        return 0.0


async def _collect_mac_gpu_async() -> list[GpuDevice]:
    sysctl_bin = "/usr/sbin/sysctl" if Path("/usr/sbin/sysctl").exists() else "sysctl"
    _, brand = await _run_async([sysctl_bin, "-n", "machdep.cpu.brand_string"])
    _, wired_cap = await _run_async([sysctl_bin, "-n", "iogpu.wired_limit_mb"])
    util_pct = 0.0
    ioreg_bin = "/usr/sbin/ioreg" if Path("/usr/sbin/ioreg").exists() else shutil.which("ioreg")
    if ioreg_bin:
        rc_io, io_out = await _run_async([ioreg_bin, "-r", "-c", "IOAccelerator", "-d", "2"])
        if rc_io == 0 and io_out:
            util_pct = parse_mac_ioaccelerator_util(io_out)
    mem = psutil.virtual_memory()
    total_mb = round(mem.total / (1024 * 1024), 1)
    avail_mb = round(mem.available / (1024 * 1024), 1)
    try:
        cap_mb = float(wired_cap) if wired_cap and float(wired_cap) > 0 else round(total_mb * 0.75, 1)
    except ValueError:
        cap_mb = round(total_mb * 0.75, 1)
    vram_free = round(min(avail_mb, cap_mb), 1)
    vram_used = round(max(0.0, cap_mb - vram_free), 1)
    return [
        GpuDevice(
            index=0,
            vendor="apple",
            name=brand or "Apple Silicon",
            bus_id=None,
            vram_total_mb=cap_mb,
            vram_used_mb=vram_used,
            vram_free_mb=vram_free,
            util_percent=util_pct,
            temp_c=None,
            non_llm_vram_mb=0.0,
            is_unified=True,
            backend_hint="metal",
        )
    ]


async def _collect_nvidia_async(
    *, managed_pids: set[int] | None = None
) -> tuple[list[GpuDevice], list[GpuProcess]]:
    if not shutil.which("nvidia-smi"):
        return [], []
    rc, csv_out = await _run_async(
        [
            "nvidia-smi",
            "--query-gpu=index,name,pci.bus_id,memory.total,memory.used,memory.free,utilization.gpu,temperature.gpu",
            "--format=csv,noheader,nounits",
        ]
    )
    if rc != 0 or not csv_out:
        return [], []
    rc_pmon, pmon_out = await _run_async(["nvidia-smi", "pmon", "-c", "1", "-s", "m"])
    return parse_nvidia_csv(
        csv_out, pmon_out if rc_pmon == 0 else "", managed_pids=managed_pids
    )


async def _collect_rocm_async() -> list[GpuDevice]:
    amd_smi_bin = _find_rocm_bin("amd-smi")
    if amd_smi_bin:
        rc, out = await _run_async(
            [amd_smi_bin, "metric", "--usage", "--mem-usage", "--temperature", "--json"]
        )
        if rc == 0:
            parsed = parse_amd_smi_json(out)
            if parsed:
                return parsed
    rocm_smi_bin = _find_rocm_bin("rocm-smi")
    if not rocm_smi_bin:
        return []
    rc, out = await _run_async(
        [
            rocm_smi_bin,
            "--showproductname",
            "--showbus",
            "--showmeminfo",
            "vram",
            "--showuse",
            "--showtemp",
            "--json",
        ]
    )
    return parse_rocm_json(out) if rc == 0 else []


async def _collect_intel_xpu_async() -> list[GpuDevice]:
    if not shutil.which("xpu-smi"):
        return []
    rc, out = await _run_async(["xpu-smi", "discovery", "-j"])
    return parse_xpu_smi_json(out) if rc == 0 else []


async def _poll_intel_xpu_stats_async(xpu_gpus: list[GpuDevice]) -> list[GpuDevice]:
    """Refresh live utilization, VRAM used, and temp for Intel Arc/DC GPUs via `xpu-smi stats`."""
    if not xpu_gpus or not shutil.which("xpu-smi"):
        return xpu_gpus
    updated: list[GpuDevice] = []
    for idx, g in enumerate(xpu_gpus):
        rc, out = await _run_async(["xpu-smi", "stats", "-d", str(idx), "-j"], timeout=2.5)
        stats = parse_xpu_smi_stats_json(out) if rc == 0 else {}
        if stats:
            used_mb = stats.get("vram_used_mb")
            eff_used = float(used_mb) if used_mb is not None else g.vram_used_mb
            eff_free = round(max(0.0, g.vram_total_mb - eff_used), 1) if g.vram_total_mb > 0 else g.vram_free_mb
            updated.append(
                g.model_copy(
                    update={
                        "util_percent": float(stats["util_percent"])
                        if stats.get("util_percent") is not None
                        else g.util_percent,
                        "vram_used_mb": eff_used,
                        "vram_free_mb": eff_free,
                        "temp_c": stats["temp_c"] if stats.get("temp_c") is not None else g.temp_c,
                    }
                )
            )
        else:
            updated.append(g)
    return updated


async def _collect_vulkan_async() -> list[GpuDevice]:
    if not shutil.which("vulkaninfo"):
        return []
    rc, out = await _run_async(["vulkaninfo", "--summary"], timeout=4.0)
    return parse_vulkaninfo_summary(out) if rc == 0 else []


_WIN_CIM_PS_SCRIPT = (
    "$vc = @(Get-CimInstance Win32_VideoController | ForEach-Object { "
    "$loc = ''; try { $p = Get-PnpDeviceProperty -InstanceId $_.PNPDeviceID -KeyName 'DEVPKEY_Device_LocationInfo' -ErrorAction SilentlyContinue; if ($p) { $loc = [string]$p.Data } } catch {}; "
    "@{ Name = $_.Name; AdapterRAM = $_.AdapterRAM; PNPDeviceID = $_.PNPDeviceID; LocationInfo = $loc } }); "
    "$reg = @(Get-ItemProperty -Path 'HKLM:\\SYSTEM\\CurrentControlSet\\Control\\Class\\{4d36e968-e325-11ce-bfc1-08002be10318}\\0*' "
    "-Name 'DriverDesc','HardwareInformation.qwMemorySize' -ErrorAction SilentlyContinue | "
    "ForEach-Object { @{ DriverDesc = $_.DriverDesc; qwMemorySize = $_.'HardwareInformation.qwMemorySize' } }); "
    "@{ vc = $vc; reg = $reg } | ConvertTo-Json -Depth 4 -Compress"
)


def parse_windows_pdh_samples(samples: list[dict[str, Any]]) -> dict[str, float]:
    """Aggregate Windows PDH GPU Engine/Memory counter samples into live telemetry.

    Accepts a list of `{path, value}` dicts from `\\GPU Engine(*)\\Utilization Percentage`
    and `\\GPU Adapter Memory(*)\\Dedicated Usage` / `Shared Usage`.
    """
    max_util = 0.0
    ded_bytes = 0.0
    shared_bytes = 0.0
    for item in samples:
        if not isinstance(item, dict):
            continue
        path = str(item.get("path") or "").lower()
        val = item.get("value")
        if not isinstance(val, (int, float)) or val < 0:
            continue
        if "gpu engine(" in path and "utilization percentage" in path:
            max_util = max(max_util, min(100.0, float(val)))
        elif "gpu adapter memory(" in path and "dedicated usage" in path:
            ded_bytes += float(val)
        elif "gpu adapter memory(" in path and "shared usage" in path:
            shared_bytes += float(val)
    return {
        "util_percent": round(max_util, 1),
        "dedicated_used_mb": round(ded_bytes / (1024 * 1024), 1),
        "shared_used_mb": round(shared_bytes / (1024 * 1024), 1),
    }


def _merge_windows_pdh_processes(
    nv_procs: list[GpuProcess],
    pdh_procs: list[GpuProcess],
) -> list[GpuProcess]:
    """Merge Win32 PDH per-process VRAM into `nvidia-smi pmon` rows on Windows WDDM.

    Windows WDDM `nvidia-smi pmon` emits `-` (`vram_mb=0.0`) for DirectX/Vulkan and CUDA
    processes. When PDH samples are available, backfill `vram_mb` by PID onto `nv_procs`
    and include any PDH processes (such as `llama-server.exe` or DX12 games) missing from
    `nv_procs`.
    """
    if not nv_procs:
        return list(pdh_procs)
    if not pdh_procs:
        return list(nv_procs)
    pdh_by_pid = {p.pid: p for p in pdh_procs}
    merged: list[GpuProcess] = []
    seen_pids: set[int] = set()
    for p in nv_procs:
        seen_pids.add(p.pid)
        pdh_match = pdh_by_pid.get(p.pid)
        if pdh_match is not None and p.vram_mb <= 0.0 and pdh_match.vram_mb > 0.0:
            merged.append(
                p.model_copy(
                    update={
                        "vram_mb": pdh_match.vram_mb,
                        "is_llm": p.is_llm or pdh_match.is_llm,
                    }
                )
            )
        else:
            merged.append(p)
    for p in pdh_procs:
        if p.pid not in seen_pids and p.vram_mb > 0.0:
            merged.append(p)
    return merged


def _default_pid_name_lookup(pid: int) -> str:
    try:
        proc = psutil.Process(pid)
        return str(proc.name() or f"pid-{pid}")
    except (psutil.Error, OSError):
        return f"pid-{pid}"


def parse_windows_pdh_process_memory(
    samples: list[dict[str, Any]],
    *,
    managed_pids: set[int] | None = None,
    pid_name_lookup: Any = None,
) -> tuple[list[GpuProcess], float]:
    """Parse Windows PDH `\\GPU Process Memory(*)` samples into `(gpu_processes, non_llm_vram_mb)`.

    Each item is `{"path": str, "instance": str, "value": float}` where `instance` looks like
    `pid_1234_luid_0x00000000_0x0000c123_phys_0`. Fixes Windows 11 WDDM `nvidia-smi pmon`
    reporting `-` for DirectX/Vulkan games and enables Gaming-Mode auto-yield across
    NVIDIA, AMD Adrenalin, and Intel UHD/Arc GPUs.
    """
    per_pid_luid: dict[tuple[int, str], dict[str, float]] = {}
    for item in samples:
        if not isinstance(item, dict):
            continue
        path = str(item.get("path") or "").lower()
        if "gpu process memory(" not in path:
            continue
        val = item.get("value")
        if not isinstance(val, (int, float)) or val <= 0:
            continue
        inst = str(item.get("instance") or "")
        m = re.search(r"pid_(\d+)(?:_luid_([^_]+_[^_]+))?", inst, re.IGNORECASE)
        if not m:
            continue
        pid = int(m.group(1))
        if pid <= 0:
            continue
        luid = (m.group(2) or "0").lower()
        bucket = per_pid_luid.setdefault((pid, luid), {"dedicated": 0.0, "local": 0.0})
        if "dedicated usage" in path:
            bucket["dedicated"] = max(bucket["dedicated"], float(val))
        elif "local usage" in path:
            bucket["local"] = max(bucket["local"], float(val))

    bytes_by_pid: dict[int, float] = {}
    for (pid, _luid), bucket in per_pid_luid.items():
        used_b = bucket["dedicated"] if bucket["dedicated"] > 0 else bucket["local"]
        if used_b > 0:
            bytes_by_pid[pid] = bytes_by_pid.get(pid, 0.0) + used_b

    lookup = pid_name_lookup or _default_pid_name_lookup
    managed = managed_pids or set()
    procs: list[GpuProcess] = []
    non_llm_mb = 0.0
    for pid, total_b in sorted(bytes_by_pid.items(), key=lambda kv: kv[1], reverse=True):
        vram_mb = round(total_b / (1024 * 1024), 1)
        if vram_mb <= 0.0:
            continue
        name = str(lookup(pid) or f"pid-{pid}")
        name_lo = name.lower()
        is_llm = (pid in managed) or any(tok in name_lo for tok in LLM_PROCESS_TOKENS)
        procs.append(GpuProcess(pid=pid, name=name, vram_mb=vram_mb, is_llm=is_llm, gpu_index=0))
        if not is_llm:
            non_llm_mb += vram_mb
    return procs, round(non_llm_mb, 1)


_WIN_PDH_CACHE: tuple[float, dict[str, float], list[dict[str, Any]]] | None = None
_WIN_PDH_CACHE_TTL_S = 2.0


def _collect_windows_pdh_raw_sync() -> tuple[dict[str, float], list[dict[str, Any]]]:
    """Query live Windows 11 WDDM GPU util, adapter memory & per-process memory via `pdh.dll`."""
    global _WIN_PDH_CACHE
    if sys.platform != "win32":
        return {}, []
    now = time.monotonic()
    if _WIN_PDH_CACHE is not None and (now - _WIN_PDH_CACHE[0]) < _WIN_PDH_CACHE_TTL_S:
        return dict(_WIN_PDH_CACHE[1]), list(_WIN_PDH_CACHE[2])
    try:
        import ctypes
        from ctypes import wintypes

        pdh = ctypes.WinDLL("pdh.dll")
        pdh.PdhOpenQueryW.restype = wintypes.DWORD
        pdh.PdhAddEnglishCounterW.restype = wintypes.DWORD
        pdh.PdhCollectQueryData.restype = wintypes.DWORD
        pdh.PdhGetFormattedCounterArrayW.restype = wintypes.DWORD
        pdh.PdhCloseQuery.restype = wintypes.DWORD
        h_query = wintypes.HANDLE()
        if pdh.PdhOpenQueryW(None, 0, ctypes.byref(h_query)) != 0:
            return {}, []
        try:
            counters = [
                r"\GPU Engine(*)\Utilization Percentage",
                r"\GPU Adapter Memory(*)\Dedicated Usage",
                r"\GPU Adapter Memory(*)\Shared Usage",
                r"\GPU Process Memory(*)\Dedicated Usage",
                r"\GPU Process Memory(*)\Local Usage",
            ]
            handles = []
            for path in counters:
                h_cnt = wintypes.HANDLE()
                if pdh.PdhAddEnglishCounterW(h_query, path, 0, ctypes.byref(h_cnt)) == 0:
                    handles.append((path, h_cnt))
            if not handles:
                return {}, []
            # First sample primes rate counters (Utilization Percentage); second reads delta.
            pdh.PdhCollectQueryData(h_query)
            time.sleep(0.05)
            if pdh.PdhCollectQueryData(h_query) != 0:
                return {}, []

            PDH_FMT_DOUBLE = 0x00000200
            PDH_MORE_DATA = 0x800007D2

            class _PDH_FMT_COUNTERVALUE(ctypes.Structure):
                _fields_ = [("CStatus", wintypes.DWORD), ("doubleValue", ctypes.c_double)]

            class _PDH_FMT_COUNTERVALUE_ITEM_W(ctypes.Structure):
                _fields_ = [("szName", wintypes.LPWSTR), ("FmtValue", _PDH_FMT_COUNTERVALUE)]

            samples: list[dict[str, Any]] = []
            proc_samples: list[dict[str, Any]] = []
            for path, h_cnt in handles:
                buf_size = wintypes.DWORD(0)
                item_count = wintypes.DWORD(0)
                res = pdh.PdhGetFormattedCounterArrayW(
                    h_cnt, PDH_FMT_DOUBLE, ctypes.byref(buf_size), ctypes.byref(item_count), None
                )
                if res != PDH_MORE_DATA or buf_size.value == 0:
                    continue
                buf = (ctypes.c_byte * buf_size.value)()
                res = pdh.PdhGetFormattedCounterArrayW(
                    h_cnt, PDH_FMT_DOUBLE, ctypes.byref(buf_size), ctypes.byref(item_count), buf
                )
                if res != 0:
                    continue
                items_arr = ctypes.cast(buf, ctypes.POINTER(_PDH_FMT_COUNTERVALUE_ITEM_W))
                is_proc = "gpu process memory(" in path.lower()
                for i in range(item_count.value):
                    it = items_arr[i]
                    if it.FmtValue.CStatus == 0:
                        entry = {
                            "path": path,
                            "instance": str(it.szName or ""),
                            "value": float(it.FmtValue.doubleValue),
                        }
                        if is_proc:
                            proc_samples.append(entry)
                        else:
                            samples.append(entry)
            parsed = parse_windows_pdh_samples(samples)
            _WIN_PDH_CACHE = (now, parsed, proc_samples)
            return parsed, proc_samples
        finally:
            pdh.PdhCloseQuery(h_query)
    except (OSError, AttributeError, ValueError, RuntimeError):
        return {}, []


def _collect_windows_pdh_stats_sync() -> dict[str, float]:
    """Query live Windows 11 WDDM GPU utilization & memory via `pdh.dll` (zero subprocesses)."""
    stats, _ = _collect_windows_pdh_raw_sync()
    return stats


def _apply_windows_pdh_stats(win_gpus: list[GpuDevice], pdh_stats: dict[str, float]) -> list[GpuDevice]:
    """Overlay live PDH utilization & memory onto Windows CIM GPUs."""
    if not win_gpus or not pdh_stats:
        return win_gpus
    util = float(pdh_stats.get("util_percent") or 0.0)
    ded_used = float(pdh_stats.get("dedicated_used_mb") or 0.0)
    shared_used = float(pdh_stats.get("shared_used_mb") or 0.0)
    out: list[GpuDevice] = []
    for g in win_gpus:
        if g.is_unified:
            used = max(g.vram_used_mb, round(ded_used + shared_used, 1)) if (ded_used or shared_used) else g.vram_used_mb
            used = min(used, g.vram_total_mb) if g.vram_total_mb > 0 else used
            free = round(max(0.0, g.vram_total_mb - used), 1)
            out.append(g.model_copy(update={"util_percent": util, "vram_used_mb": used, "vram_free_mb": free}))
        else:
            used = min(ded_used, g.vram_total_mb) if (ded_used > 0 and g.vram_total_mb > 0) else g.vram_used_mb
            free = round(max(0.0, g.vram_total_mb - used), 1) if g.vram_total_mb > 0 else g.vram_free_mb
            out.append(g.model_copy(update={"util_percent": util, "vram_used_mb": used, "vram_free_mb": free}))
    return out


def _parse_win_combined_json(out: str) -> list[GpuDevice]:
    if not out:
        return []
    try:
        blob = json.loads(out)
    except ValueError:
        return []
    if isinstance(blob, dict) and "vc" in blob:
        return parse_windows_cim_json(
            json.dumps(blob.get("vc") or []),
            json.dumps(blob.get("reg") or []),
        )
    return parse_windows_cim_json(out)


async def _collect_windows_cim_async() -> list[GpuDevice]:
    global _WIN_CIM_CACHE
    if sys.platform != "win32":
        return []
    now = time.monotonic()
    if _WIN_CIM_CACHE is not None and (now - _WIN_CIM_CACHE[0]) < _WIN_CIM_CACHE_TTL_S:
        return _refresh_windows_unified_vram(list(_WIN_CIM_CACHE[1]))
    ps_bin = shutil.which("powershell") or shutil.which("pwsh")
    if not ps_bin:
        return []
    rc, out = await _run_async(
        [ps_bin, "-NoProfile", "-WindowStyle", "Hidden", "-Command", _WIN_CIM_PS_SCRIPT],
        timeout=5.0,
    )
    parsed = _parse_win_combined_json(out) if rc == 0 else []
    if parsed:
        _WIN_CIM_CACHE = (now, list(parsed))
    return parsed


_WIN_CIM_CACHE: tuple[float, list[GpuDevice]] | None = None
_WIN_CIM_CACHE_TTL_S = 30.0


def _collect_windows_cim_sync() -> list[GpuDevice]:
    global _WIN_CIM_CACHE
    if sys.platform != "win32":
        return []
    now = time.monotonic()
    if _WIN_CIM_CACHE is not None and (now - _WIN_CIM_CACHE[0]) < _WIN_CIM_CACHE_TTL_S:
        return _refresh_windows_unified_vram(list(_WIN_CIM_CACHE[1]))
    ps_bin = shutil.which("powershell") or shutil.which("pwsh")
    if not ps_bin:
        return []
    rc, out = _run_sync(
        [ps_bin, "-NoProfile", "-Command", _WIN_CIM_PS_SCRIPT],
        timeout=5.0,
    )
    parsed = _parse_win_combined_json(out) if rc == 0 else []
    if parsed:
        _WIN_CIM_CACHE = (now, list(parsed))
    return parsed


def _refresh_windows_unified_vram(win_gpus: list[GpuDevice]) -> list[GpuDevice]:
    """Refresh live unified/shared VRAM free/used for Windows iGPUs without spawning subprocesses."""
    if not win_gpus:
        return win_gpus
    out: list[GpuDevice] = []
    for g in win_gpus:
        if g.is_unified:
            tot, used, free = _shared_igpu_vram_budget_mb()
            out.append(g.model_copy(update={"vram_total_mb": tot, "vram_used_mb": used, "vram_free_mb": free}))
        else:
            out.append(g)
    return out


# Static topology caches — never spawn expensive GPU-context probes (vulkaninfo, xpu-smi
# discovery, Windows CIM) on the 3s telemetry polling hot path.
_STATIC_XPU_CACHE: list[GpuDevice] | None = None
_STATIC_VULKAN_CACHE: list[GpuDevice] | None = None
_STATIC_WIN_CACHE: list[GpuDevice] | None = None


def reset_static_gpu_caches() -> None:
    global _STATIC_XPU_CACHE, _STATIC_VULKAN_CACHE, _STATIC_WIN_CACHE
    _STATIC_XPU_CACHE = None
    _STATIC_VULKAN_CACHE = None
    _STATIC_WIN_CACHE = None


def _needs_vulkan_name_enrichment(primary_gpus: list[GpuDevice]) -> bool:
    if not primary_gpus:
        return True
    return any(
        g.name.startswith(("AMD Radeon (", "Intel GPU (", "NVIDIA (", "GPU ("))
        for g in primary_gpus
    )


async def collect_all_gpus(
    *, managed_pids: set[int] | None = None
) -> tuple[list[GpuDevice], list[GpuProcess], str]:
    """
    Probe all GPU vendors in parallel on this host, deduplicate by PCI bus ID,
    and return `(gpus, gpu_processes, recommended_backend)`.

    Hot-path safe: only lightweight SMI + sysfs probes run every poll cycle;
    static fallback discovery (`vulkaninfo`, `xpu-smi discovery`, Windows CIM)
    runs at most once per process and `vulkaninfo` is skipped entirely when
    vendor SMI / DRM already identified all physical GPUs.
    """
    global _STATIC_XPU_CACHE, _STATIC_VULKAN_CACHE, _STATIC_WIN_CACHE

    if sys.platform == "darwin":
        mac_gpus = await _collect_mac_gpu_async()
        return mac_gpus, [], recommend_backend_from_gpus(mac_gpus)

    nv_task = (
        _collect_nvidia_async(managed_pids=managed_pids)
        if managed_pids
        else _collect_nvidia_async()
    )
    rocm_task = _collect_rocm_async()
    drm_task = (
        asyncio.to_thread(probe_linux_drm_sysfs)
        if sys.platform.startswith("linux")
        else asyncio.sleep(0, result=[])
    )
    (nv_gpus, nv_procs), rocm_gpus, drm_gpus = await asyncio.gather(
        nv_task, rocm_task, drm_task
    )

    if _STATIC_XPU_CACHE is None:
        _STATIC_XPU_CACHE = await _collect_intel_xpu_async()
    if _STATIC_WIN_CACHE is None:
        win_found = await _collect_windows_cim_async()
        if win_found:
            _STATIC_WIN_CACHE = win_found
    live_xpu = await _poll_intel_xpu_stats_async(_STATIC_XPU_CACHE) if _STATIC_XPU_CACHE else []
    live_win = _refresh_windows_unified_vram(_STATIC_WIN_CACHE) if _STATIC_WIN_CACHE else []
    pdh_procs: list[GpuProcess] = []
    pdh_non_llm_mb = 0.0
    if sys.platform == "win32" and (live_win or nv_gpus):
        need_pdh_stats = bool(live_win and not nv_gpus and not rocm_gpus)
        nv_missing_non_llm = bool(nv_gpus) and not any(g.non_llm_vram_mb > 0 for g in nv_gpus)
        if need_pdh_stats or nv_missing_non_llm:
            pdh_stats, pdh_raw_procs = await asyncio.to_thread(_collect_windows_pdh_raw_sync)
            if pdh_raw_procs:
                pdh_procs, pdh_non_llm_mb = await asyncio.to_thread(
                    parse_windows_pdh_process_memory,
                    pdh_raw_procs,
                    managed_pids=managed_pids,
                )
            if need_pdh_stats:
                live_win = _apply_windows_pdh_stats(live_win, pdh_stats)
                if pdh_non_llm_mb > 0 and live_win:
                    live_win[0] = live_win[0].model_copy(
                        update={"non_llm_vram_mb": pdh_non_llm_mb}
                    )
            elif nv_missing_non_llm and pdh_non_llm_mb > 0 and nv_gpus:
                nv_gpus[0] = nv_gpus[0].model_copy(
                    update={"non_llm_vram_mb": pdh_non_llm_mb}
                )

    base_merged = merge_gpu_lists(
        nv_gpus, rocm_gpus, live_xpu, drm_gpus, live_win
    )

    if _STATIC_VULKAN_CACHE is None:
        if _needs_vulkan_name_enrichment(base_merged):
            _STATIC_VULKAN_CACHE = await _collect_vulkan_async()
        else:
            _STATIC_VULKAN_CACHE = []

    merged = (
        merge_gpu_lists(base_merged, _STATIC_VULKAN_CACHE)
        if _STATIC_VULKAN_CACHE
        else base_merged
    )

    # Map NVIDIA pmon process gpu_index onto final merged indices using bus_id when present.
    # On Windows 11 WDDM, `nvidia-smi pmon` reports `-` (0.0 MiB) for per-process VRAM, so
    # backfill real Dedicated/Local VRAM from Win32 PDH (`\GPU Process Memory(*)`) by PID.
    final_procs = _merge_windows_pdh_processes(nv_procs, pdh_procs)
    bus_to_final = {g.bus_id: g.index for g in merged if g.bus_id}
    for proc in final_procs:
        if proc.gpu_bus_id and proc.gpu_bus_id in bus_to_final:
            proc.gpu_index = bus_to_final[proc.gpu_bus_id]

    rec_backend = recommend_backend_from_gpus(merged)
    return merged, final_procs, rec_backend


def detect_gpus_sync() -> tuple[list[GpuDevice], str | None]:
    """Synchronous multi-vendor GPU discovery used by CLI `splitch engine` and `splitch doctor`."""
    if sys.platform == "darwin":
        arch = platform.machine().lower()
        name = "Apple Silicon" if arch in ("arm64", "aarch64") else "macOS"
        if arch in ("arm64", "aarch64"):
            return [GpuDevice(index=0, vendor="apple", name=name, is_unified=True, backend_hint="metal")], None
        return [], None

    cuda_ver: str | None = None
    nv_gpus: list[GpuDevice] = []
    if shutil.which("nvidia-smi"):
        rc_info, out_info = _run_sync(["nvidia-smi"], timeout=5.0)
        if rc_info == 0 and out_info:
            m = re.search(r"CUDA(?:\s+\w+)?\s+Version:\s*(\d+\.\d+)", out_info, re.IGNORECASE)
            if m:
                cuda_ver = m.group(1)
        rc_csv, csv_out = _run_sync(
            [
                "nvidia-smi",
                "--query-gpu=index,name,pci.bus_id,memory.total,memory.used,memory.free,utilization.gpu,temperature.gpu",
                "--format=csv,noheader,nounits",
            ],
            timeout=5.0,
        )
        if rc_csv == 0 and csv_out:
            nv_gpus, _ = parse_nvidia_csv(csv_out)

    rocm_gpus: list[GpuDevice] = []
    if shutil.which("amd-smi"):
        rc_a, out_a = _run_sync(
            ["amd-smi", "metric", "--usage", "--mem-usage", "--temperature", "--json"],
            timeout=5.0,
        )
        if rc_a == 0:
            rocm_gpus = parse_amd_smi_json(out_a)
    if not rocm_gpus and shutil.which("rocm-smi"):
        rc_r, out_r = _run_sync(
            ["rocm-smi", "--showproductname", "--showbus", "--showmeminfo", "vram", "--showuse", "--showtemp", "--json"],
            timeout=5.0,
        )
        if rc_r == 0:
            rocm_gpus = parse_rocm_json(out_r)

    xpu_gpus: list[GpuDevice] = []
    if shutil.which("xpu-smi"):
        rc_x, out_x = _run_sync(["xpu-smi", "discovery", "-j"], timeout=5.0)
        if rc_x == 0:
            xpu_gpus = parse_xpu_smi_json(out_x)

    drm_gpus = probe_linux_drm_sysfs() if sys.platform.startswith("linux") else []
    win_gpus = _collect_windows_cim_sync() if sys.platform == "win32" else []
    base_merged = merge_gpu_lists(nv_gpus, rocm_gpus, xpu_gpus, drm_gpus, win_gpus)

    vk_gpus: list[GpuDevice] = []
    if _needs_vulkan_name_enrichment(base_merged) and shutil.which("vulkaninfo"):
        rc_v, out_v = _run_sync(["vulkaninfo", "--summary"], timeout=4.0)
        if rc_v == 0:
            vk_gpus = parse_vulkaninfo_summary(out_v)

    merged = merge_gpu_lists(base_merged, vk_gpus) if vk_gpus else base_merged
    # Honor explicit env override if set during tests or containers
    if not merged and os.getenv("SPLITCH_FORCE_GPU_VENDOR"):
        v = classify_vendor(os.getenv("SPLITCH_FORCE_GPU_VENDOR"))
        merged = [GpuDevice(index=0, vendor=v, name=f"{v.upper()} GPU")]
    return merged, cuda_ver
