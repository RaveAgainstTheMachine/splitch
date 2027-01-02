"""Engine runtime configuration & storage management routes for splitch-agent."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import plistlib
import re
import shlex
import shutil
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path

from fastapi import APIRouter, HTTPException

from backend.router.config import default_data_root
from backend.shared.models import (
    EngineRuntimeConfig,
    StorageCleanResponse,
    StorageUsageResponse,
)
from backend.shared.subproc import run_hidden


def engine_runtime_state_file() -> Path:
    return default_data_root() / "engine_runtime.json"


def resolve_llama_service_target() -> tuple[str, str, Path | None]:
    if sys.platform.startswith("linux"):
        systemd_dir = Path.home() / ".config" / "systemd" / "user"
        for unit in ("splitch-llama.service", "llama-server.service"):
            unit_file = systemd_dir / unit
            if unit_file.is_file():
                return "systemd", unit, systemd_dir / f"{unit}.d" / "99-splitch-runtime.conf"
    elif sys.platform == "darwin":
        agents_dir = Path.home() / "Library" / "LaunchAgents"
        for label in ("com.splitch.llama", "ai.splitch.llama"):
            plist_file = agents_dir / f"{label}.plist"
            if plist_file.is_file():
                return "launchd", label, plist_file
    elif sys.platform == "win32":
        data_root = default_data_root()
        managed_exe = data_root / "engines" / "llama.cpp" / "llama-server.exe"
        if managed_exe.is_file() or shutil.which("llama-server") or engine_runtime_state_file().is_file():
            return "managed_process", "llama-server.exe", engine_runtime_state_file()
    return "none", "", None


def read_engine_runtime_config() -> EngineRuntimeConfig:
    kind, name, target_path = resolve_llama_service_target()
    data: dict[str, object] = {}
    p = engine_runtime_state_file()
    if p.is_file():
        with contextlib.suppress(OSError, ValueError):
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                data = raw
    data["supported"] = kind != "none"
    data["unit_name"] = name
    data["override_path"] = str(target_path) if target_path else ""
    data["apply_restart"] = False
    return EngineRuntimeConfig.model_validate(data)


def strip_llama_managed_flags(args: list[str]) -> list[str]:
    """Strip flags managed by EngineRuntimeConfig so updated values replace cleanly."""
    valued = {
        "--ctx-size",
        "-c",
        "--cache-type-k",
        "-ctk",
        "--cache-type-v",
        "-ctv",
        "--flash-attn",
        "-fa",
        "--fit",
        "-fit",
        "--models-max",
        "--sleep-idle-seconds",
        "--parallel",
        "-np",
        "--slot-save-path",
        "--cache-ram",
        "-cram",
    }
    booleans = {
        "--kv-offload",
        "-kvo",
        "--no-kv-offload",
        "-nkvo",
    }
    out: list[str] = []
    i = 0
    while i < len(args):
        tok = args[i]
        flag_name = tok.split("=", 1)[0]
        if flag_name in booleans:
            i += 1
            continue
        if flag_name in valued:
            if "=" not in tok and i + 1 < len(args):
                i += 2
            else:
                i += 1
            continue
        out.append(tok)
        i += 1
    return out


def apply_engine_runtime_config(
    cfg: EngineRuntimeConfig, *, storage_path: str
) -> EngineRuntimeConfig:
    kind, name, target_path = resolve_llama_service_target()
    state_file = engine_runtime_state_file()
    saved = cfg.model_dump()
    saved["apply_restart"] = False
    saved["supported"] = kind != "none"
    saved["unit_name"] = name
    saved["override_path"] = str(target_path) if target_path else ""

    # llama.cpp requires Flash Attention whenever Value cache is quantized.
    eff_flash_attn = True if cfg.cache_type_v not in ("f16", "bf16", "f32") else cfg.flash_attn
    saved["flash_attn"] = eff_flash_attn

    managed_flags = [
        "--ctx-size",
        str(cfg.ctx_size),
        "--cache-type-k",
        cfg.cache_type_k,
        "--cache-type-v",
        cfg.cache_type_v,
        "--flash-attn",
        "on" if eff_flash_attn else "off",
        "--fit",
        "on" if cfg.fit_mode else "off",
        "--kv-offload" if cfg.kv_offload == "vram" else "--no-kv-offload",
        "--models-max",
        str(cfg.models_max),
        "--sleep-idle-seconds",
        str(cfg.sleep_idle_seconds),
        "--parallel",
        str(cfg.parallel),
        "--cache-ram",
        str(cfg.cache_ram_mib),
    ]
    raw_slot_path = cfg.slot_save_path.strip()
    if "\x00" in raw_slot_path:
        raise HTTPException(
            status_code=400, detail="Invalid KV cache save path: contains null byte"
        )
    if any(ch in raw_slot_path for ch in ("\n", "\r", "%")):
        raise HTTPException(
            status_code=400,
            detail="Invalid KV cache save path: contains forbidden control or specifier characters",
        )
    if raw_slot_path:
        kv_cand = Path(raw_slot_path).expanduser()
        try:
            resolved_kv = kv_cand.resolve()
        except OSError as exc:
            raise HTTPException(
                status_code=400, detail=f"Invalid KV cache save path '{kv_cand}': {exc}"
            ) from exc
        res_parts = {p.lower() for p in resolved_kv.parts}
        if res_parts & {".ssh", ".aws", ".gnupg"}:
            raise HTTPException(
                status_code=400,
                detail=f"Refusing sensitive KV cache save path '{kv_cand}'",
            )
        for forbidden_root in (Path("/etc"), Path("/proc"), Path("/sys"), Path("/dev")):
            with contextlib.suppress(OSError):
                fr = forbidden_root.resolve()
                if resolved_kv == fr or resolved_kv.is_relative_to(fr):
                    raise HTTPException(
                        status_code=400,
                        detail=f"Refusing system directory KV cache save path '{kv_cand}'",
                    )
    if cfg.kv_paging_enabled:
        if raw_slot_path:
            kv_dir = Path(raw_slot_path).expanduser()
            # Guard persistent KV configs from ephemeral /tmp paths that vanish on reboot.
            if not os.getenv("PYTEST_CURRENT_TEST"):
                tmp_roots = [Path("/tmp"), Path(tempfile.gettempdir())]
                with contextlib.suppress(OSError):
                    resolved_kv = kv_dir.resolve()
                    for tr in tmp_roots:
                        if resolved_kv == tr.resolve() or resolved_kv.is_relative_to(tr.resolve()):
                            raise HTTPException(
                                status_code=400,
                                detail=(
                                    f"Refusing ephemeral KV cache save path '{kv_dir}': "
                                    "choose a persistent directory that survives reboot."
                                ),
                            )
        else:
            env_override = os.getenv("SPLITCH_KV_CACHE_DIR", "").strip()
            kv_dir = (
                Path(env_override).expanduser()
                if env_override
                else Path(storage_path) / ".splitch_kv_cache"
            )
        try:
            kv_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise HTTPException(
                status_code=400,
                detail=f"Cannot create KV cache save path '{kv_dir}': {exc}",
            ) from exc
        managed_flags.extend(["--slot-save-path", str(kv_dir)])
        saved["slot_save_path"] = str(kv_dir)
    else:
        saved["slot_save_path"] = raw_slot_path

    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps(saved, indent=2) + "\n", encoding="utf-8")

    if kind == "systemd" and target_path is not None:
        unit_file = target_path.parent.parent / name
        base_exec: list[str] = []
        with contextlib.suppress(OSError):
            raw_unit = unit_file.read_text(encoding="utf-8")
            joined = re.sub(r"\\\s*\n\s*", " ", raw_unit)
            m = re.search(r"^ExecStart=(.+)$", joined, re.MULTILINE)
            if m:
                base_exec = shlex.split(m.group(1).strip())
        if not base_exec:
            llama_bin = shutil.which("llama-server") or "/usr/bin/llama-server"
            base_exec = [
                llama_bin,
                "--host",
                "127.0.0.1",
                "--port",
                "8081",
                "--models-dir",
                storage_path,
            ]
        final_args = strip_llama_managed_flags(base_exec) + managed_flags
        target_path.parent.mkdir(parents=True, exist_ok=True)
        escaped_cmd = " ".join(shlex.quote(a) for a in final_args)
        mkdir_line = ""
        if cfg.kv_paging_enabled:
            mkdir_bin = shutil.which("mkdir") or "/usr/bin/mkdir"
            mkdir_line = f"ExecStartPre={shlex.quote(mkdir_bin)} -p {shlex.quote(saved['slot_save_path'])}\n"
        target_path.write_text(
            f"[Service]\n{mkdir_line}ExecStart=\nExecStart={escaped_cmd}\n", encoding="utf-8"
        )
        if cfg.apply_restart and shutil.which("systemctl"):
            run_hidden(
                ["systemctl", "--user", "daemon-reload"],
                capture_output=True,
                timeout=8.0,
                check=False,
            )
            run_hidden(
                ["systemctl", "--user", "reset-failed", name],
                capture_output=True,
                timeout=6.0,
                check=False,
            )
            run_hidden(
                ["systemctl", "--user", "restart", name],
                capture_output=True,
                timeout=12.0,
                check=False,
            )
    elif kind == "launchd" and target_path is not None:
        with contextlib.suppress(OSError, plistlib.InvalidFileException, ValueError):
            plist_data = plistlib.loads(target_path.read_bytes())
            prog = list(plist_data.get("ProgramArguments") or [])
            if prog:
                plist_data["ProgramArguments"] = (
                    strip_llama_managed_flags([str(x) for x in prog]) + managed_flags
                )
                target_path.write_bytes(plistlib.dumps(plist_data))
                if cfg.apply_restart and shutil.which("launchctl"):
                    uid = os.getuid()
                    run_hidden(
                        ["launchctl", "kickstart", "-k", f"gui/{uid}/{name}"],
                        capture_output=True,
                        timeout=10.0,
                        check=False,
                    )
    elif kind == "managed_process" and cfg.apply_restart:
        from backend.agent.main import _restart_managed_llama_process_sync

        _restart_managed_llama_process_sync(override_flags=managed_flags)

    return EngineRuntimeConfig.model_validate(saved)


def storage_cache_dirs(storage_path: str) -> list[Path]:
    dirs: list[Path] = []
    llama_cache = os.getenv("LLAMA_CACHE", "").strip()
    if llama_cache:
        dirs.append(Path(llama_cache).expanduser())
    sib_cache = Path(storage_path).expanduser().parent / "cache"
    if sib_cache.is_dir():
        dirs.append(sib_cache)
    hf_hub = Path.home() / ".cache" / "huggingface" / "hub"
    if hf_hub.is_dir():
        dirs.append(hf_hub)
    seen: set[Path] = set()
    uniq: list[Path] = []
    for d in dirs:
        res = d.resolve()
        if res not in seen and res != Path(storage_path).expanduser().resolve():
            seen.add(res)
            uniq.append(d)
    return uniq


def scan_storage_usage(storage_path: str) -> StorageUsageResponse:
    root = Path(storage_path).expanduser()
    free_gb = 0.0
    if root.exists():
        with contextlib.suppress(OSError):
            free_gb = round(shutil.disk_usage(root).free / (1024**3), 2)

    models_bytes = 0
    partial_bytes = 0
    partial_count = 0
    if root.is_dir():
        for entry in root.rglob("*"):
            with contextlib.suppress(OSError):
                rel_parts = entry.relative_to(root).parts
                if any(p.endswith(".part") for p in rel_parts[:-1]):
                    continue
                if entry.name.endswith(".part"):
                    partial_count += 1
                    if entry.is_file():
                        partial_bytes += entry.stat().st_size
                    elif entry.is_dir():
                        partial_bytes += sum(
                            p.stat().st_size for p in entry.rglob("*") if p.is_file()
                        )
                elif entry.is_file() and entry.suffix.lower() in (
                    ".gguf",
                    ".strata",
                    ".safetensors",
                    ".ckpt",
                ):
                    models_bytes += entry.stat().st_size

    cache_bytes = 0
    cache_entries = 0
    for cdir in storage_cache_dirs(storage_path):
        if not cdir.is_dir():
            continue
        with contextlib.suppress(OSError):
            for entry in cdir.rglob("*"):
                if entry.is_file():
                    cache_entries += 1
                    cache_bytes += entry.stat().st_size

    return StorageUsageResponse(
        storage_path=str(root),
        free_gb=free_gb,
        models_gb=round(models_bytes / (1024**3), 2),
        partial_gb=round(partial_bytes / (1024**3), 2),
        cache_gb=round(cache_bytes / (1024**3), 2),
        partial_count=partial_count,
        cache_entries=cache_entries,
    )


def clean_storage_cache(storage_path: str) -> StorageCleanResponse:
    root = Path(storage_path).expanduser()
    removed = 0
    freed_bytes = 0
    if root.is_dir():
        for entry in list(root.rglob("*.part")):
            with contextlib.suppress(OSError):
                if entry.is_file():
                    sz = entry.stat().st_size
                    entry.unlink()
                    removed += 1
                    freed_bytes += sz
                elif entry.is_dir():
                    sz = sum(p.stat().st_size for p in entry.rglob("*") if p.is_file())
                    shutil.rmtree(entry)
                    removed += 1
                    freed_bytes += sz

    for cdir in storage_cache_dirs(storage_path):
        if not cdir.is_dir():
            continue
        for child in list(cdir.iterdir()):
            with contextlib.suppress(OSError):
                if child.is_file():
                    sz = child.stat().st_size
                    child.unlink()
                    removed += 1
                    freed_bytes += sz
                elif child.is_dir():
                    sz = sum(p.stat().st_size for p in child.rglob("*") if p.is_file())
                    shutil.rmtree(child)
                    removed += 1
                    freed_bytes += sz

    return StorageCleanResponse(
        removed_files=removed, freed_gb=round(freed_bytes / (1024**3), 2)
    )


def build_engine_config_router(
    *,
    get_storage_path: Callable[[], str],
    schedule_poll: Callable[[], None],
) -> APIRouter:
    router = APIRouter()

    @router.get("/engine/runtime-config", response_model=EngineRuntimeConfig)
    async def get_engine_runtime_config() -> EngineRuntimeConfig:
        return await asyncio.to_thread(read_engine_runtime_config)

    @router.post("/engine/runtime-config", response_model=EngineRuntimeConfig)
    async def set_engine_runtime_config(cfg: EngineRuntimeConfig) -> EngineRuntimeConfig:
        updated = await asyncio.to_thread(
            apply_engine_runtime_config, cfg, storage_path=get_storage_path()
        )
        if cfg.apply_restart:
            schedule_poll()
        return updated

    @router.get("/files/storage/usage", response_model=StorageUsageResponse)
    async def get_storage_usage() -> StorageUsageResponse:
        return await asyncio.to_thread(scan_storage_usage, get_storage_path())

    @router.post("/files/storage/clean-cache", response_model=StorageCleanResponse)
    async def clean_storage_cache_endpoint() -> StorageCleanResponse:
        res = await asyncio.to_thread(clean_storage_cache, get_storage_path())
        schedule_poll()
        return res

    return router
