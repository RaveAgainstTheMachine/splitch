"""Router HTTP API for Scheduled, Timed & Repeating Tasks (`/api/schedules/*`)."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException

from backend.router.schedule_runner import ScheduleRunner
from backend.router.schedule_store import ScheduleStore
from backend.router.telemetry import ClusterState
from backend.shared.cron_eval import compute_next_run_at
from backend.shared.models import (
    ScheduledTaskCreate,
    ScheduledTaskRecord,
    ScheduledTaskRunRecord,
    ScheduledTaskUpdate,
)


def build_schedule_router(
    store: ScheduleStore,
    runner: ScheduleRunner,
    cluster: ClusterState,
) -> APIRouter:
    router = APIRouter(prefix="/api/schedules", tags=["schedules"])

    @router.get("", response_model=list[ScheduledTaskRecord])
    async def list_schedules() -> list[ScheduledTaskRecord]:
        return await asyncio.to_thread(store.list_tasks)

    @router.post("", response_model=ScheduledTaskRecord)
    async def create_schedule(req: ScheduledTaskCreate) -> ScheduledTaskRecord:
        try:
            next_run = compute_next_run_at(
                req.trigger_kind,
                req.trigger_spec,
                timezone_name=req.timezone,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if req.trigger_kind == "once" and next_run is None:
            raise HTTPException(
                status_code=400,
                detail="`once` trigger timestamp must be in the future.",
            )
        return await asyncio.to_thread(
            store.create_task,
            req,
            next_run_at=next_run if req.enabled else None,
        )

    @router.patch("/{task_id}", response_model=ScheduledTaskRecord)
    async def update_schedule(task_id: str, req: ScheduledTaskUpdate) -> ScheduledTaskRecord:
        existing = await asyncio.to_thread(store.get_task, task_id)
        if existing is None:
            raise HTTPException(status_code=404, detail="Scheduled task not found")
        t_kind = req.trigger_kind if req.trigger_kind is not None else existing.trigger_kind
        t_spec = req.trigger_spec if req.trigger_spec is not None else existing.trigger_spec
        t_tz = req.timezone if req.timezone is not None else existing.timezone
        eff_enabled = req.enabled if req.enabled is not None else existing.enabled

        recalc_next = (
            req.trigger_kind is not None
            or req.trigger_spec is not None
            or req.timezone is not None
            or (req.enabled is True and not existing.enabled)
        )
        next_run_val: float | None = None
        if recalc_next:
            try:
                next_run_val = compute_next_run_at(t_kind, t_spec, timezone_name=t_tz)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            if eff_enabled and t_kind == "once" and next_run_val is None:
                raise HTTPException(
                    status_code=400,
                    detail="`once` trigger timestamp must be in the future.",
                )
            if not eff_enabled:
                next_run_val = None
        elif req.enabled is False:
            recalc_next = True
            next_run_val = None

        updated = await asyncio.to_thread(
            store.update_task,
            task_id,
            req,
            next_run_at=next_run_val,
            update_next_run=recalc_next,
        )
        if updated is None:
            raise HTTPException(status_code=404, detail="Scheduled task not found")
        return updated

    @router.delete("/{task_id}")
    async def delete_schedule(task_id: str) -> dict:
        deleted = await asyncio.to_thread(store.delete_task, task_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Scheduled task not found")
        return {"ok": True, "id": task_id}

    @router.post("/{task_id}/run-now", response_model=ScheduledTaskRunRecord)
    async def run_schedule_now(task_id: str) -> ScheduledTaskRunRecord:
        try:
            return await runner.trigger_now(task_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Scheduled task not found") from exc

    @router.get("/{task_id}/runs", response_model=list[ScheduledTaskRunRecord])
    async def list_schedule_runs(task_id: str, limit: int = 30) -> list[ScheduledTaskRunRecord]:
        existing = await asyncio.to_thread(store.get_task, task_id)
        if existing is None:
            raise HTTPException(status_code=404, detail="Scheduled task not found")
        return await asyncio.to_thread(store.list_runs, task_id, limit=limit)

    return router
