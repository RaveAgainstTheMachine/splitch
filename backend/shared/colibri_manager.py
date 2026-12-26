"""
Managed Colibri (`JustVugg/colibri`) OpenAI-compatible sidecar lifecycle & 4-tier fit estimator.

Security & reliability invariants:
  - Always binds strictly to loopback (`127.0.0.1`) behind Splitch router auth.
  - Pinned to a tagged release (`PINNED_COLIBRI_TAG`).
  - Redirects child process stdout/stderr to a log file (no open-pipe deadlocks).
  - Supports graceful stop on Gaming-Mode GPU yield.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel, Field

from backend.router.config import default_data_root
from backend.shared.model_recommender import FitTier, estimate_gguf_fit
from backend.shared.models import NodeStatus
from backend.shared.subproc import popen_hidden, run_hidden

PINNED_COLIBRI_REPO = "JustVugg/colibri"
PINNED_COLIBRI_TAG = "v0.1.0"
DEFAULT_COLIBRI_PORT = 8088


class ColibriNodeStatus(BaseModel):
    node_id: str
    installed: bool = False
    running: bool = False
    healthy: bool = False
    port: int = DEFAULT_COLIBRI_PORT
    endpoint_url: str = f"http://127.0.0.1:{DEFAULT_COLIBRI_PORT}/v1"
    pinned_version: str = PINNED_COLIBRI_TAG
    detected_version: str = ""
    version_verified: bool = False
    active_model: str = ""
    yield_on_gaming: bool = True
    error: str = ""


_COLIBRI_VER_RE = re.compile(r"\bv?\d+\.\d+\.\d+(?:[-+][A-Za-z0-9._-]+)?\b")


def probe_colibri_version(binary: Path, *, timeout_s: float = 3.0) -> str:
    """Run `<binary> --version` and return the extracted version token (or empty string)."""
    try:
        proc = run_hidden(
            [str(binary), "--version"],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if proc.returncode != 0:
        return ""
    combined = f"{proc.stdout or ''}\n{proc.stderr or ''}".strip()
    m = _COLIBRI_VER_RE.search(combined)
    return m.group(0) if m else ""


def versions_match(detected: str, pinned: str) -> bool:
    """Return True if `detected` and `pinned` represent the same version (ignoring leading `v`)."""
    d = (detected or "").strip().lower().lstrip("v")
    p = (pinned or "").strip().lower().lstrip("v")
    return bool(d and p and d == p)


class ColibriStartRequest(BaseModel):
    model: str = Field(min_length=1, max_length=256)
    port: int = Field(default=DEFAULT_COLIBRI_PORT, ge=1024, le=65535)


class ColibriFitReport(BaseModel):
    node_id: str
    params_b: float
    quant: str
    fit_tier: FitTier
    est_vram_gb: float
    vram_total_gb: float
    ram_total_gb: float
    is_unified: bool = False
    recommended_gpu_layers: int = 0
    note: str = ""


def colibri_port() -> int:
    raw = os.getenv("SPLITCH_COLIBRI_PORT", "").strip()
    if raw:
        with contextlib.suppress(ValueError):
            return max(1024, min(65535, int(raw)))
    return DEFAULT_COLIBRI_PORT


def find_colibri_binary() -> Path | None:
    """Locate managed or PATH-installed `colibri` binary."""
    env_bin = os.getenv("SPLITCH_COLIBRI_BIN", "").strip()
    if env_bin:
        p = Path(env_bin).expanduser()
        if p.is_file():
            return p
    exe_name = "colibri.exe" if sys.platform == "win32" else "colibri"
    managed = default_data_root() / "engines" / "colibri" / exe_name
    if managed.is_file():
        return managed
    which = shutil.which(exe_name)
    return Path(which) if which else None


def assess_colibri_fit(
    node: NodeStatus,
    *,
    params_b: float,
    quant: str = "Q4_K_M",
) -> ColibriFitReport:
    """4-tier hardware fit estimator for running a model under Colibri on `node`."""
    t = node.telemetry
    vram_mb = float(t.vram_total_mb or 0.0) if t else 0.0
    ram_mb = float(t.ram_total_mb or 0.0) if t else 0.0
    is_unified = bool(t and (any(g.is_unified for g in (t.gpus or ())) or t.recommended_backend == "metal"))
    tier, est_gb = estimate_gguf_fit(
        vram_mb=vram_mb,
        ram_mb=ram_mb,
        is_unified=is_unified,
        params_b=params_b,
        quant=quant,
    )
    if tier in ("full_gpu", "unified_memory"):
        gpu_layers = -1
        note = f"Fits fully in {round(vram_mb / 1024.0, 1)} GB {'unified memory' if is_unified else 'VRAM'}"
    elif tier == "partial_offload":
        ratio = max(0.1, min(0.85, (vram_mb * 0.85) / max(1.0, est_gb * 1024.0)))
        gpu_layers = max(1, round(ratio * 40))
        note = f"Hybrid VRAM+RAM offload (~{int(ratio * 100)}% GPU layers)"
    elif tier == "cpu_only":
        gpu_layers = 0
        note = "Runs on system RAM / CPU (VRAM insufficient for offload)"
    else:
        gpu_layers = 0
        note = f"Model ({est_gb} GB est.) exceeds available VRAM + RAM"

    return ColibriFitReport(
        node_id=node.node_id,
        params_b=params_b,
        quant=quant,
        fit_tier=tier,
        est_vram_gb=est_gb,
        vram_total_gb=round(vram_mb / 1024.0, 1),
        ram_total_gb=round(ram_mb / 1024.0, 1),
        is_unified=is_unified,
        recommended_gpu_layers=gpu_layers,
        note=note,
    )


class ColibriSidecarManager:
    """Manages a loopback-only Colibri OpenAI-compatible child process on a node."""

    def __init__(self) -> None:
        self._proc: subprocess.Popen[bytes] | None = None
        self._log_fh: Any = None
        self._port: int = colibri_port()
        self._active_model: str = ""
        self._last_error: str = ""
        self._ver_cache: dict[tuple[str, float], str] = {}

    def _get_cached_version(self, binary: Path) -> str:
        try:
            key = (str(binary.resolve()), binary.stat().st_mtime)
        except OSError:
            return ""
        if key not in self._ver_cache:
            if len(self._ver_cache) > 16:
                self._ver_cache.clear()
            self._ver_cache[key] = probe_colibri_version(binary)
        return self._ver_cache[key]

    def _is_running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    async def _probe_health(self, port: int) -> bool:
        for path in ("/health", "/v1/models"):
            try:
                async with httpx.AsyncClient(timeout=2.0) as client:
                    r = await client.get(f"http://127.0.0.1:{port}{path}")
                    if r.status_code == 200:
                        return True
            except httpx.HTTPError:
                continue
        return False

    async def status(self, node_id: str) -> ColibriNodeStatus:
        binary = find_colibri_binary()
        running = self._is_running()
        healthy = await self._probe_health(self._port) if running else False
        pinned = os.getenv("SPLITCH_COLIBRI_TAG", PINNED_COLIBRI_TAG)
        detected = await asyncio.to_thread(self._get_cached_version, binary) if binary is not None else ""
        return ColibriNodeStatus(
            node_id=node_id,
            installed=binary is not None,
            running=running,
            healthy=healthy,
            port=self._port,
            endpoint_url=f"http://127.0.0.1:{self._port}/v1",
            pinned_version=pinned,
            detected_version=detected,
            version_verified=versions_match(detected, pinned),
            active_model=self._active_model if running else "",
            yield_on_gaming=True,
            error=self._last_error,
        )

    async def start(
        self,
        node_id: str,
        *,
        model: str,
        port: int | None = None,
        startup_timeout_s: float = 12.0,
    ) -> ColibriNodeStatus:
        binary = find_colibri_binary()
        if binary is None:
            self._last_error = (
                f"Colibri binary not found (install {PINNED_COLIBRI_REPO} {PINNED_COLIBRI_TAG} "
                "or set SPLITCH_COLIBRI_BIN)"
            )
            return await self.status(node_id)

        pinned = os.getenv("SPLITCH_COLIBRI_TAG", PINNED_COLIBRI_TAG)
        allow_unverified = os.getenv("SPLITCH_COLIBRI_ALLOW_UNVERIFIED", "").strip() == "1"
        detected = await asyncio.to_thread(self._get_cached_version, binary)
        if not allow_unverified and not versions_match(detected, pinned):
            self._last_error = (
                f"Colibri version mismatch: detected '{detected or 'unknown'}', "
                f"expected '{pinned}' (set SPLITCH_COLIBRI_ALLOW_UNVERIFIED=1 to override)"
            )
            return await self.status(node_id)

        await self.stop(node_id)
        target_port = int(port or colibri_port())
        self._port = target_port
        self._active_model = model
        self._last_error = ""

        log_dir = default_data_root() / "logs"
        log_path = log_dir / "colibri.log"

        cmd = [
            str(binary),
            "serve",
            "--host",
            "127.0.0.1",
            "--port",
            str(target_port),
            "--model",
            model,
        ]

        def _spawn() -> tuple[subprocess.Popen[bytes], Any]:
            log_dir.mkdir(parents=True, exist_ok=True)
            fh = open(log_path, "wb")  # noqa: SIM115
            try:
                proc = popen_hidden(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=fh,
                    stderr=subprocess.STDOUT,
                )
                return proc, fh
            except OSError:
                with contextlib.suppress(OSError):
                    fh.close()
                raise

        try:
            self._proc, self._log_fh = await asyncio.to_thread(_spawn)
        except OSError as exc:
            self._last_error = f"Failed to spawn colibri: {exc}"
            self._log_fh = None
            return await self.status(node_id)

        def _read_excerpt() -> str:
            with contextlib.suppress(OSError):
                if self._log_fh is not None:
                    self._log_fh.flush()
                return log_path.read_text(encoding="utf-8", errors="replace")[-400:].strip()
            return ""

        deadline = time.monotonic() + max(1.0, startup_timeout_s)
        while time.monotonic() < deadline:
            rc = self._proc.poll()
            if rc is not None:
                excerpt = await asyncio.to_thread(_read_excerpt)
                self._last_error = f"Colibri exited early (code {rc})" + (
                    f": {excerpt}" if excerpt else ""
                )
                self._close_log()
                return await self.status(node_id)
            if await self._probe_health(target_port):
                return await self.status(node_id)
            await asyncio.sleep(0.2)

        self._last_error = f"Colibri startup timed out after {startup_timeout_s:.1f}s on 127.0.0.1:{target_port}"
        await self.stop(node_id)
        return await self.status(node_id)

    def _close_log(self) -> None:
        if self._log_fh is not None:
            with contextlib.suppress(OSError):
                self._log_fh.close()
            self._log_fh = None

    async def stop(self, node_id: str) -> ColibriNodeStatus:
        proc = self._proc
        self._proc = None
        if proc is not None and proc.poll() is None:
            with contextlib.suppress(OSError):
                proc.terminate()
            try:
                await asyncio.to_thread(proc.wait, 5.0)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(OSError):
                    proc.kill()
                with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                    await asyncio.to_thread(proc.wait, 2.0)
        self._close_log()
        self._active_model = ""
        return await self.status(node_id)
