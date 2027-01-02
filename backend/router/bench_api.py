"""
Router endpoints for Cluster Throughput & Long-Context KV Benchmarking (`/api/bench/*`).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, FastAPI, HTTPException
from fastapi.responses import StreamingResponse

from backend.router.telemetry import VERSION, ClusterState
from backend.shared.bench import (
    BenchReport,
    BenchRunRequest,
    StreamingASGITransport,
    append_bench_history,
    load_bench_history,
    run_benchmark_suite,
)
from backend.shared.bench_kv import run_kv_bench_stream
from backend.shared.models.telemetry import (
    KvBenchProfileSummary,
    KvBenchReport,
    KvBenchRequest,
)


def _format_sse(event: str, data: Any) -> bytes:
    payload = json.dumps(data, separators=(",", ":"))
    return f"event: {event}\ndata: {payload}\n\n".encode()


def build_bench_router(
    app_getter: Callable[[], FastAPI],
    cluster: ClusterState,
    data_dir: Path,
    *,
    api_key_getter: Callable[[], str],
    internal_auth_headers_getter: Callable[[], dict[str, str]],
) -> APIRouter:
    router = APIRouter()
    active_runs: dict[str, asyncio.Event] = {}
    node_locks: dict[str, str] = {}

    @router.get("/api/bench/history", response_model=list[BenchReport])
    async def get_bench_history() -> list[BenchReport]:
        return await asyncio.to_thread(load_bench_history, data_dir)

    @router.post("/api/bench/run", response_model=BenchReport)
    async def run_cluster_benchmark(req: BenchRunRequest) -> BenchReport:
        transport = StreamingASGITransport(app=app_getter())
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://splitch.internal",
            headers=internal_auth_headers_getter(),
            timeout=httpx.Timeout(90.0, connect=5.0),
        ) as client:
            report = await run_benchmark_suite(
                req,
                router_url="http://splitch.internal",
                api_key=api_key_getter(),
                client=client,
            )
        await asyncio.to_thread(append_bench_history, data_dir, report)
        return report

    @router.get("/api/bench/kv/history", response_model=list[KvBenchReport])
    async def get_kv_bench_history(limit: int = 25) -> list[KvBenchReport]:
        if cluster.trace_store is None:
            return []
        return await cluster.trace_store.list_kv_bench_runs(limit=limit)

    @router.get("/api/bench/kv/profiles", response_model=list[KvBenchProfileSummary])
    async def get_kv_bench_profiles(node_id: str | None = None) -> list[KvBenchProfileSummary]:
        if cluster.trace_store is None:
            return []
        return await cluster.trace_store.list_bench_profiles(node_id=node_id)

    @router.post("/api/bench/kv/cancel/{run_id}")
    async def cancel_kv_bench(run_id: str) -> dict[str, Any]:
        ev = active_runs.get(run_id)
        if ev is not None:
            ev.set()
            return {"ok": True, "run_id": run_id}
        return {"ok": False, "run_id": run_id}

    @router.post("/api/bench/kv/stream")
    async def stream_kv_benchmark(req: KvBenchRequest) -> StreamingResponse:
        node = cluster.nodes.get(req.node_id)
        if node is None:
            raise HTTPException(status_code=404, detail=f"Node '{req.node_id}' not found")
        if not node.online or node.telemetry is None:
            raise HTTPException(status_code=503, detail=f"Node '{req.node_id}' is offline")
        if req.node_id in node_locks:
            raise HTTPException(
                status_code=409,
                detail=f"A KV benchmark ({node_locks[req.node_id]}) is already running on '{req.node_id}'",
            )
        if req.allow_engine_reconfigure and node.in_flight > 0:
            raise HTTPException(
                status_code=409,
                detail=f"Cannot reconfigure engine on '{req.node_id}' while {node.in_flight} request(s) are active",
            )

        cancel_ev = asyncio.Event()

        def _node_info(nid: str) -> dict[str, Any]:
            n = cluster.nodes.get(nid)
            if n is None or n.telemetry is None:
                return {}
            t = n.telemetry
            gpu_name = t.gpus[0].name if t.gpus else (t.gpu_name or "")
            models_list = [m.id for m in (*t.models, *t.strata_models, *t.mlx_models) if m.id]
            return {
                "engine": t.engine or "llama-server",
                "engine_build": t.engine_build or "",
                "gpu_name": gpu_name,
                "context_length": int(t.context_length or 0),
                "vram_used_mb": float(t.vram_used_mb or 0.0),
                "gpu_util_pct": float(t.gpu_util_percent or 0.0),
                "models": models_list,
            }

        async def _sse_gen() -> AsyncIterator[bytes]:
            run_id_seen = ""
            node_locks[req.node_id] = "starting"
            orig_yield = node.yield_on_gaming
            node.yield_on_gaming = False
            node.yield_until_ts = 0.0
            transport = StreamingASGITransport(app=app_getter())
            try:
                async with httpx.AsyncClient(
                    transport=transport,
                    base_url="http://splitch.internal",
                    headers=internal_auth_headers_getter(),
                    timeout=httpx.Timeout(960.0, connect=5.0),
                ) as client:
                    async for ev in run_kv_bench_stream(
                        req,
                        router_url="http://splitch.internal",
                        client=client,
                        headers=internal_auth_headers_getter(),
                        node_info_getter=_node_info,
                        cancel_event=cancel_ev,
                        splitch_version=VERSION,
                    ):
                        ev_name = str(ev.get("event") or "message")
                        ev_data = ev.get("data")
                        if ev_name == "start" and isinstance(ev_data, dict):
                            run_id_seen = str(ev_data.get("run_id") or "")
                            if run_id_seen:
                                active_runs[run_id_seen] = cancel_ev
                                node_locks[req.node_id] = run_id_seen
                        elif (
                            ev_name == "done"
                            and isinstance(ev_data, dict)
                            and cluster.trace_store is not None
                        ):
                            report = KvBenchReport.model_validate(ev_data)
                            await cluster.trace_store.save_kv_bench_run(report)
                            for prof in report.profiles:
                                await cluster.trace_store.upsert_bench_profile(prof)
                        yield _format_sse(ev_name, ev_data)
            finally:
                node.yield_on_gaming = orig_yield
                node_locks.pop(req.node_id, None)
                if run_id_seen:
                    active_runs.pop(run_id_seen, None)

        return StreamingResponse(
            _sse_gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    return router
