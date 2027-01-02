"""Managed Apple Silicon MLX (`mlx-lm`) sidecar lifecycle and streaming proxy routes."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from backend.shared.engines import _managed_mlx_dir
from backend.shared.tasks import spawn_bg

logger = logging.getLogger("splitch.agent.mlx")

MLX_PROXY_ALLOWLIST = frozenset(
    {
        "health",
        "v1/models",
        "v1/chat/completions",
        "v1/completions",
        "models/load",
        "models/unload",
    }
)


class MlxModelActionRequest(BaseModel):
    model: str = ""


def resolve_mlx_python() -> Path | None:
    """Return the managed `mlx-lm` virtualenv Python interpreter if installed."""
    override = os.getenv("SPLITCH_MLX_PYTHON", "").strip()
    if override:
        p = Path(override).expanduser()
        return p if p.is_file() else None
    venv_dir = _managed_mlx_dir() / ".venv"
    for cand in (venv_dir / "bin" / "python", venv_dir / "Scripts" / "python.exe"):
        if cand.is_file():
            return cand
    return None


def _app_root() -> Path:
    return Path(__file__).resolve().parents[2]


async def _is_mlx_healthy(client: httpx.AsyncClient, mlx_url: str) -> bool:
    try:
        r = await client.get(f"{mlx_url}/health", timeout=0.8)
        return r.status_code == 200
    except (httpx.HTTPError, ValueError):
        return False


async def ensure_mlx_sidecar_running(m: Any, *, timeout_s: float = 20.0) -> bool:
    """Idempotently start the managed `mlx-lm` loopback sidecar and wait for `/health`."""
    st = m.state
    client = st.client or httpx.AsyncClient(timeout=httpx.Timeout(5.0, connect=2.0))
    owns_client = st.client is None
    try:
        if await _is_mlx_healthy(client, m.MLX_URL):
            return True

        mlx_python = await asyncio.to_thread(resolve_mlx_python)
        if mlx_python is None:
            return False

        lock: asyncio.Lock = st.mlx_start_lock
        async with lock:
            if await _is_mlx_healthy(client, m.MLX_URL):
                return True

            if st.mlx_proc is None or st.mlx_proc.returncode is not None:
                models_dir = Path(m.STORAGE_PATH) / "mlx"
                models_dir.mkdir(parents=True, exist_ok=True)
                env = os.environ.copy()
                root = str(_app_root())
                existing_py = env.get("PYTHONPATH", "")
                env["PYTHONPATH"] = f"{root}{os.pathsep}{existing_py}" if existing_py else root
                cmd = [
                    str(mlx_python),
                    "-m",
                    "backend.shared.mlx_server",
                    "--models-dir",
                    str(models_dir),
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(m.MLX_PORT),
                ]
                with contextlib.suppress(Exception):
                    from backend.agent.engine_config_routes import read_engine_runtime_config

                    ecfg = read_engine_runtime_config()
                    if ecfg.mlx_kv_bits in (4, 8):
                        cmd.extend(
                            [
                                "--kv-bits",
                                str(ecfg.mlx_kv_bits),
                                "--quantized-kv-start",
                                str(ecfg.mlx_quantized_kv_start),
                            ]
                        )
                logger.info("Starting managed mlx-lm sidecar: %s", " ".join(cmd))
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    env=env,
                    cwd=root,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                )
                st.mlx_proc = proc

                async def _drain_logs(p: asyncio.subprocess.Process) -> None:
                    if p.stdout is None:
                        return
                    try:
                        while True:
                            raw = await p.stdout.readline()
                            if not raw:
                                break
                            line = raw.decode("utf-8", errors="replace").rstrip()
                            if line:
                                st.mlx_log_tail.append(line)
                    except (OSError, asyncio.CancelledError):
                        return

                spawn_bg(_drain_logs(proc), name="mlx_log_drain")

            deadline = time.monotonic() + max(1.0, timeout_s)
            while time.monotonic() < deadline:
                if st.mlx_proc is not None and st.mlx_proc.returncode is not None:
                    logger.warning(
                        "mlx-lm sidecar exited prematurely (rc=%s)", st.mlx_proc.returncode
                    )
                    return False
                if await _is_mlx_healthy(client, m.MLX_URL):
                    return True
                await asyncio.sleep(0.25)
            return False
    finally:
        if owns_client:
            await client.aclose()


async def stop_mlx_sidecar(m: Any) -> bool:
    """Unload any active MLX model and terminate the managed sidecar cleanly."""
    st = m.state
    stopped = False
    client = st.client or httpx.AsyncClient(timeout=httpx.Timeout(3.0, connect=1.0))
    owns_client = st.client is None
    try:
        if await _is_mlx_healthy(client, m.MLX_URL):
            with contextlib.suppress(httpx.HTTPError):
                await client.post(f"{m.MLX_URL}/models/unload", json={}, timeout=5.0)
                stopped = True
    finally:
        if owns_client:
            await client.aclose()

    proc = st.mlx_proc
    if proc is not None and proc.returncode is None:
        proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=4.0)
        except (TimeoutError, ProcessLookupError):
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
        stopped = True
    st.mlx_proc = None
    return stopped


async def mlx_model_action(m: Any, action: str, model_id: str) -> dict[str, Any]:
    """Load or unload a model on the concurrent `mlx-lm` sidecar."""
    st = m.state
    if action == "load":
        ok = await ensure_mlx_sidecar_running(m)
        if not ok:
            detail = (
                "mlx-lm is not installed on this node (run 'splitch engine install mlx-lm')"
                if resolve_mlx_python() is None
                else "Failed to start local mlx-lm sidecar"
            )
            raise HTTPException(status_code=503, detail=detail)
    client = st.client or httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=3.0))
    owns_client = st.client is None
    try:
        t0 = time.perf_counter()
        resp = await client.post(
            f"{m.MLX_URL}/models/{action}",
            json={"model": model_id} if model_id else {},
            timeout=120.0 if action == "load" else 15.0,
        )
        if resp.status_code >= 400:
            raise HTTPException(status_code=resp.status_code, detail=resp.text[:500])
        out: dict[str, Any] = {"ok": True, "action": action, "model": model_id, "engine": "mlx-lm"}
        if action == "load" and model_id:
            load_ms = round(max(0.0, (time.perf_counter() - t0) * 1000.0), 1)
            load_kind = "warm" if model_id in st._seen_loaded_models else "cold"
            st._seen_loaded_models.add(model_id)
            st._model_load_stats[model_id] = (load_ms, load_kind)
            out["load_ms"] = load_ms
            out["load_kind"] = load_kind
        if hasattr(st, "schedule_poll"):
            st.schedule_poll()
        return out
    except HTTPException:
        raise
    except httpx.HTTPError as exc:
        if action == "unload":
            return {"ok": True, "action": "unload", "model": model_id, "engine": "mlx-lm"}
        raise HTTPException(status_code=502, detail=f"Local mlx-lm server unreachable: {exc}") from exc
    finally:
        if owns_client:
            await client.aclose()


def build_mlx_agent_router(main_getter: Callable[[], Any]) -> APIRouter:
    """Build `/mlx/*` sidecar lifecycle and streaming proxy routes for `splitch-agent`."""
    router = APIRouter()

    @router.post("/mlx/start")
    async def start_mlx_endpoint() -> dict[str, Any]:
        m = main_getter()
        if resolve_mlx_python() is None:
            raise HTTPException(
                status_code=400,
                detail="mlx-lm is not installed on this node (run 'splitch engine install mlx-lm')",
            )
        ok = await ensure_mlx_sidecar_running(m)
        if not ok:
            raise HTTPException(status_code=502, detail="Failed to start local mlx-lm sidecar")
        await m.state.poll_once()
        return {"ok": True, "healthy": True, "port": m.MLX_PORT, "platform": sys.platform}

    @router.post("/mlx/stop")
    async def stop_mlx_endpoint() -> dict[str, Any]:
        m = main_getter()
        stopped = await stop_mlx_sidecar(m)
        await m.state.poll_once()
        return {"ok": True, "stopped": stopped}

    @router.post("/mlx/load")
    async def load_mlx_endpoint(req: MlxModelActionRequest) -> dict[str, Any]:
        m = main_getter()
        if not req.model.strip():
            raise HTTPException(status_code=400, detail="Model identifier is required")
        return await mlx_model_action(m, "load", req.model.strip())

    @router.post("/mlx/unload")
    async def unload_mlx_endpoint(req: MlxModelActionRequest) -> dict[str, Any]:
        m = main_getter()
        return await mlx_model_action(m, "unload", req.model.strip())

    @router.api_route("/mlx/proxy/{path:path}", methods=["GET", "POST"], include_in_schema=False)
    async def proxy_local_mlx_engine(path: str, request: Request) -> Response:
        """Streaming SSE proxy from router to local loopback `mlx-lm` sidecar (auto-starts)."""
        m = main_getter()
        clean_path = path.lstrip("/")
        if clean_path not in MLX_PROXY_ALLOWLIST:
            raise HTTPException(status_code=403, detail=f"MLX proxy path not allowlisted: {clean_path}")

        ok = await ensure_mlx_sidecar_running(m)
        if not ok:
            raise HTTPException(
                status_code=503,
                detail="Local mlx-lm sidecar is unavailable or not installed",
            )

        target = f"{m.MLX_URL}/{clean_path}"
        if request.url.query:
            target = f"{target}?{request.url.query}"

        fwd_headers: dict[str, str] = {}
        for hname in ("content-type", "accept"):
            val = request.headers.get(hname)
            if val:
                fwd_headers[hname] = val

        body = await request.body()
        client = httpx.AsyncClient(timeout=httpx.Timeout(600.0, connect=5.0))
        try:
            req_obj = client.build_request(
                request.method,
                target,
                content=body or None,
                headers=fwd_headers,
            )
            upstream = await client.send(req_obj, stream=True)
        except httpx.HTTPError as exc:
            await client.aclose()
            raise HTTPException(status_code=502, detail=f"Local mlx-lm server unreachable: {exc}") from exc

        async def _stream():
            try:
                async for chunk in upstream.aiter_bytes():
                    if chunk:
                        yield chunk
            finally:
                await upstream.aclose()
                await client.aclose()

        ct = upstream.headers.get("content-type") or "application/json"
        return StreamingResponse(_stream(), status_code=upstream.status_code, media_type=ct)

    return router
