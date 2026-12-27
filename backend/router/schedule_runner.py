"""GPU & Gaming-Mode aware background scheduler runner for Splitch."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from backend.router.chat_store import ChatStore
from backend.router.chat_stream_runner import stream_chat_events
from backend.router.media_api import MediaService
from backend.router.memory_distiller import MemoryDistillScheduler
from backend.router.memory_store import MemoryStore
from backend.router.schedule_store import ScheduleStore
from backend.router.swarm import SwarmManager
from backend.router.telemetry import ClusterState
from backend.shared.cron_eval import compute_next_run_at
from backend.shared.models import (
    ChatMessageRecord,
    ChatSendRequest,
    ConversationCreate,
    ScheduledTaskRecord,
    ScheduledTaskRunRecord,
)

logger = logging.getLogger("splitch.scheduler")


def _parse_sse_chunk(raw: bytes) -> tuple[str, dict[str, Any]]:
    event_name = ""
    data_str = ""
    for line in raw.decode("utf-8", errors="replace").splitlines():
        if line.startswith("event:"):
            event_name = line[6:].strip()
        elif line.startswith("data:"):
            data_str = line[5:].strip()
    if not data_str:
        return event_name, {}
    try:
        parsed = json.loads(data_str)
        return event_name, parsed if isinstance(parsed, dict) else {}
    except ValueError:
        return event_name, {}


def _maybe_notify(title: str, body: str) -> None:
    with contextlib.suppress(Exception):
        from backend.desktop.shortcuts import send_desktop_notification

        send_desktop_notification(title, body[:240])


class ScheduleRunner:
    def __init__(
        self,
        cluster: ClusterState,
        chat_store: ChatStore,
        schedule_store: ScheduleStore,
        mem_store: MemoryStore,
        swarm_mgr: SwarmManager,
        distill_scheduler: MemoryDistillScheduler,
        media_service: MediaService | None,
        data_dir: Path,
        skills_dir: Path,
        scopes_file: Path,
        *,
        poll_interval_s: float = 10.0,
    ) -> None:
        self.cluster = cluster
        self.chat_store = chat_store
        self.schedule_store = schedule_store
        self.mem_store = mem_store
        self.swarm_mgr = swarm_mgr
        self.distill_scheduler = distill_scheduler
        self.media_service = media_service
        self.data_dir = data_dir
        self.skills_dir = skills_dir
        self.scopes_file = scopes_file
        self.poll_interval_s = max(0.5, float(poll_interval_s))
        self._task: asyncio.Task[None] | None = None
        self._stop_event: asyncio.Event | None = None
        self._last_defer_logged: dict[str, float] = {}

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(self._loop(), name="splitch_schedule_runner")

    async def stop(self) -> None:
        if self._stop_event is not None:
            self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        self._stop_event = None

    async def _loop(self) -> None:
        ev = self._stop_event
        if ev is None:
            return
        while not ev.is_set():
            try:
                await self.tick_once()
            except Exception as exc:  # noqa: BLE001
                logger.warning("Schedule tick error: %s", exc)
            try:
                await asyncio.wait_for(ev.wait(), timeout=self.poll_interval_s)
            except TimeoutError:
                continue

    def _eligible_nodes(self, task: ScheduledTaskRecord) -> list[Any]:
        pinned = task.exec_node.strip()
        if pinned:
            node = self.cluster.nodes.get(pinned)
            return [node] if (node is not None and node.online) else []
        return [n for n in self.cluster.nodes.values() if n.online]

    def _is_node_gaming_yielded(self, node: Any, now: float) -> bool:
        if float(getattr(node, "yield_until_ts", 0.0) or 0.0) > now:
            return True
        if str(getattr(node, "busy_reason", "") or "") == "gaming_yield":
            return True
        if bool(getattr(node, "yield_on_gaming", False)) and bool(
            getattr(getattr(self.cluster, "control", None), "gaming_mode", False)
        ):
            return True
        tel = getattr(node, "telemetry", None)
        if tel is None or not bool(getattr(node, "yield_on_gaming", False)):
            return False
        guards = getattr(getattr(self.cluster, "config", None), "guards", None)
        vram_thr = float(getattr(guards, "non_llm_vram_threshold_mb", 4096.0) or 4096.0)
        util_thr = float(getattr(guards, "max_external_gpu_util_percent", 90.0) or 90.0)
        non_llm = float(getattr(tel, "non_llm_vram_mb", 0.0) or 0.0)
        gpu_util = float(getattr(tel, "gpu_util_percent", 0.0) or 0.0)
        return non_llm >= vram_thr or gpu_util >= util_thr

    def _check_deferral(self, task: ScheduledTaskRecord, *, now_ts: float | None = None) -> str | None:
        now = float(time.time() if now_ts is None else now_ts)
        nodes = self._eligible_nodes(task)
        if not nodes:
            return None  # Let execution fail cleanly with "no eligible node"
        if task.defer_during_gaming:
            all_gaming = all(self._is_node_gaming_yielded(n, now) for n in nodes)
            if all_gaming:
                return "All eligible nodes are currently in Gaming Mode"
        if task.idle_gpu_only:
            def _node_busy(nid: str) -> bool:
                return any(
                    slot_nid == nid and cnt > 0
                    for (slot_nid, _mid), cnt in (self.cluster.active_model_slots or {}).items()
                )

            if all(_node_busy(n.node_id) for n in nodes):
                return "Eligible GPU node(s) currently busy with active inference"
        return None

    async def tick_once(self, now_ts: float | None = None) -> list[str]:
        now = float(time.time() if now_ts is None else now_ts)
        due_tasks = await asyncio.to_thread(self.schedule_store.list_due_tasks, now)
        run_ids: list[str] = []

        for task in due_tasks:
            # 1. Overlap guard
            if await asyncio.to_thread(self.schedule_store.has_active_run, task.id):
                skip_run = await asyncio.to_thread(
                    self.schedule_store.create_run,
                    task.id,
                    status="skipped_overlap",
                    started_at=now,
                )
                await asyncio.to_thread(
                    self.schedule_store.finish_run,
                    skip_run.id,
                    status="skipped_overlap",
                    summary="Skipped due to overlapping active run",
                    duration_ms=0.0,
                )
                run_ids.append(skip_run.id)
                continue

            # 2. Misfire check (skip stale missed ticks on wake-from-sleep)
            if (
                task.trigger_kind in ("interval", "cron")
                and task.misfire_policy == "skip"
                and task.next_run_at is not None
            ):
                grace_s = 120.0
                if task.trigger_kind == "interval":
                    with contextlib.suppress(ValueError):
                        grace_s = max(grace_s, float(int(task.trigger_spec)))
                if (now - task.next_run_at) > grace_s:
                    nxt = compute_next_run_at(
                        task.trigger_kind,
                        task.trigger_spec,
                        timezone_name=task.timezone,
                        after_ts=now,
                    )
                    await asyncio.to_thread(
                        self.schedule_store.update_task,
                        task.id,
                        _empty_update(),
                        next_run_at=nxt,
                        update_next_run=True,
                    )
                    continue

            # 3. Gaming-Mode / Idle-GPU deferral (rate-limited logging)
            defer_reason = self._check_deferral(task, now_ts=now)
            if defer_reason is not None:
                last_log = self._last_defer_logged.get(task.id, 0.0)
                if (now - last_log) >= 60.0:
                    self._last_defer_logged[task.id] = now
                    def_run = await asyncio.to_thread(
                        self.schedule_store.create_run,
                        task.id,
                        status="deferred_gaming",
                        started_at=now,
                    )
                    await asyncio.to_thread(
                        self.schedule_store.finish_run,
                        def_run.id,
                        status="deferred_gaming",
                        summary=defer_reason,
                        duration_ms=0.0,
                    )
                    run_ids.append(def_run.id)
                continue

            # 4. Execute unattended run (read-only / plan mode)
            self._last_defer_logged.pop(task.id, None)
            run_rec = await self._execute_task_run(task, started_at=now, advance_schedule=True)
            run_ids.append(run_rec.id)

        return run_ids

    async def trigger_now(self, task_id: str) -> ScheduledTaskRunRecord:
        task = await asyncio.to_thread(self.schedule_store.get_task, task_id)
        if task is None:
            raise KeyError(f"Scheduled task not found: {task_id}")
        return await self._execute_task_run(task, started_at=time.time(), advance_schedule=False)

    async def _execute_task_run(
        self,
        task: ScheduledTaskRecord,
        *,
        started_at: float,
        advance_schedule: bool,
    ) -> ScheduledTaskRunRecord:
        stamp = datetime.fromtimestamp(started_at, tz=UTC).strftime("%Y-%m-%d %H:%M")
        # Unattended security default: strictly read_only (`agent_mode="plan"`, `auto_approve=False`)
        conv = await asyncio.to_thread(
            self.chat_store.create_conversation,
            ConversationCreate(
                title=f"[Schedule] {task.name} — {stamp}"[:80],
                model=task.model_or_alias or "auto",
                exec_node=task.exec_node,
                workspace_subpath=task.workspace_subpath,
                tools_enabled=True,
                web_search_enabled=False,
                swarm_enabled=False,
                vault_enabled=task.vault_enabled,
                auto_approve=False,
                agent_mode="plan",
            ),
        )
        run_rec = await asyncio.to_thread(
            self.schedule_store.create_run,
            task.id,
            status="running",
            conversation_id=conv.id,
            started_at=started_at,
        )
        user_msg = ChatMessageRecord(
            id=uuid.uuid4().hex[:12],
            conversation_id=conv.id,
            role="user",
            content=task.prompt,
            created_at=started_at,
        )
        await asyncio.to_thread(self.chat_store.add_message, user_msg)

        t0 = time.perf_counter()
        resolved_node = ""
        resolved_model = ""
        tokens_acc: list[str] = []
        err_msg: str | None = None
        status = "succeeded"

        async def _consume() -> None:
            nonlocal resolved_node, resolved_model, err_msg, status
            # Empty pending_approvals map ensures any approval-gated call fails closed immediately
            empty_approvals: dict[str, asyncio.Future[bool]] = {}
            async for chunk in stream_chat_events(
                conv_id=conv.id,
                conv=conv,
                req=ChatSendRequest(content=task.prompt),
                user_msg=user_msg,
                cluster=self.cluster,
                store=self.chat_store,
                mem_store=self.mem_store,
                swarm_mgr=self.swarm_mgr,
                distill_scheduler=self.distill_scheduler,
                media_service=self.media_service,
                data_dir=self.data_dir,
                skills_dir=self.skills_dir,
                scopes_file=self.scopes_file,
                pending_approvals=empty_approvals,
            ):
                ev_name, payload = _parse_sse_chunk(chunk)
                if ev_name == "meta":
                    resolved_node = str(payload.get("node") or resolved_node)
                    resolved_model = str(payload.get("model") or resolved_model)
                elif ev_name == "token":
                    txt = payload.get("text")
                    if isinstance(txt, str):
                        tokens_acc.append(txt)
                elif ev_name == "error":
                    err_msg = str(payload.get("message") or "Scheduled run error")
                    status = "failed"
                elif ev_name == "approval_required":
                    err_msg = "Approval-gated tool blocked in unattended read-only schedule"
                    status = "failed"
                    aid = str(payload.get("approval_id") or "")
                    fut = empty_approvals.get(aid)
                    if fut is not None and not fut.done():
                        fut.set_result(False)

        try:
            await asyncio.wait_for(_consume(), timeout=max(5.0, float(task.timeout_s)))
        except TimeoutError:
            status = "timed_out"
            err_msg = f"Scheduled run timed out after {task.timeout_s:.0f}s"
        except Exception as exc:  # noqa: BLE001
            status = "failed"
            err_msg = str(exc)

        duration_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        summary = "".join(tokens_acc).strip()[:2000]
        finished = await asyncio.to_thread(
            self.schedule_store.finish_run,
            run_rec.id,
            status=status,  # type: ignore[arg-type]
            conversation_id=conv.id,
            node_id=resolved_node,
            model=resolved_model,
            error=err_msg,
            summary=summary,
            duration_ms=duration_ms,
        )

        if advance_schedule:
            next_count = task.run_count + 1
            hit_max = task.max_runs is not None and next_count >= task.max_runs
            disable = task.trigger_kind == "once" or hit_max
            next_at: float | None = None
            if not disable:
                with contextlib.suppress(ValueError):
                    next_at = compute_next_run_at(
                        task.trigger_kind,
                        task.trigger_spec,
                        timezone_name=task.timezone,
                        after_ts=started_at,
                    )
                if next_at is None:
                    disable = True
            await asyncio.to_thread(
                self.schedule_store.mark_task_executed,
                task.id,
                ran_at=started_at,
                next_run_at=next_at,
                disable=disable,
            )

        if status == "succeeded" and task.notify_on_complete:
            _maybe_notify(f"Schedule Done: {task.name}", summary or "Completed cleanly.")
        elif status in ("failed", "timed_out") and task.notify_on_failure:
            _maybe_notify(f"Schedule Failed: {task.name}", err_msg or status)

        return finished or run_rec


def _empty_update() -> Any:
    from backend.shared.models import ScheduledTaskUpdate

    return ScheduledTaskUpdate()
