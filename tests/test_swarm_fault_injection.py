"""Independent fault-injection tests for Swarm durability, recovery, lock eviction, and cancellation."""

from __future__ import annotations

import asyncio
from pathlib import Path

from backend.router.chat_store import ChatStore
from backend.router.config import SplitchConfig
from backend.router.swarm import SwarmManager
from backend.router.telemetry import ClusterState
from backend.shared.models import ConversationCreate


def _make_swarm_manager(tmp_path: Path) -> tuple[ChatStore, SwarmManager]:
    cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
    store = ChatStore(tmp_path / "swarm_faults.db")
    mgr = SwarmManager(
        cluster=cluster,
        store=store,
        pending_approvals={},
        approval_checker=lambda *a, **kw: False,
        adjust_reasoning_fn=lambda *a, **kw: None,
        mcp_caller=lambda *a, **kw: None,
    )
    return store, mgr


def test_recover_interrupted_swarms_marks_active_error_clears_locks_and_preserves_done(
    tmp_path: Path,
) -> None:
    store = ChatStore(tmp_path / "recover.db")
    conv_active = store.create_conversation(
        ConversationCreate(title="Active Swarm", model="pc-model", swarm_enabled=True)
    )
    conv_done = store.create_conversation(
        ConversationCreate(title="Done Swarm", model="pc-model", swarm_enabled=True)
    )

    active_run = store.create_swarm_run(conv_active.id)
    ag_running = store.create_swarm_agent(
        run_id=active_run.id,
        conversation_id=conv_active.id,
        role="CoderA",
        task="Edit a.py",
    )
    ag_blocked = store.create_swarm_agent(
        run_id=active_run.id,
        conversation_id=conv_active.id,
        role="CoderB",
        task="Edit b.py",
        depends_on=[ag_running.id],
    )
    ag_approval = store.create_swarm_agent(
        run_id=active_run.id,
        conversation_id=conv_active.id,
        role="CoderC",
        task="Edit c.py",
    )
    store.update_swarm_agent(
        ag_running.id, status="running", phase="running", active_tool="edit_file", held_locks=["a.py"]
    )
    store.update_swarm_agent(
        ag_blocked.id, status="blocked", phase="blocked", held_locks=["a.py"]
    )
    store.update_swarm_agent(
        ag_approval.id,
        status="waiting_approval",
        phase="approval",
        active_tool="run_command",
        held_locks=["a.py"],
    )

    done_run = store.create_swarm_run(conv_done.id)
    ag_done = store.create_swarm_agent(
        run_id=done_run.id,
        conversation_id=conv_done.id,
        role="Reviewer",
        task="Done task",
    )
    store.update_swarm_agent(ag_done.id, status="done", phase="done", result="LGTM")
    store.update_swarm_run_status(done_run.id, "done")

    runs_recovered, agents_recovered = store.recover_interrupted_swarms()
    assert runs_recovered == 1
    assert agents_recovered == 3

    active_runs = store.list_swarm_runs(conv_active.id)
    assert len(active_runs) == 1
    assert active_runs[0].status == "error"
    for ag in active_runs[0].agents:
        assert ag.status == "error"
        assert ag.phase == "interrupted"
        assert ag.active_tool is None
        assert ag.held_locks == []
        assert ag.error == "Router restarted while swarm was active"

    done_runs = store.list_swarm_runs(conv_done.id)
    assert len(done_runs) == 1
    assert done_runs[0].status == "done"
    assert len(done_runs[0].agents) == 1
    assert done_runs[0].agents[0].status == "done"
    assert done_runs[0].agents[0].phase == "done"
    assert done_runs[0].agents[0].result == "LGTM"


def test_acquire_file_lock_evicts_stale_lock_from_dead_or_terminal_agent(tmp_path: Path) -> None:
    store, mgr = _make_swarm_manager(tmp_path)
    conv = store.create_conversation(
        ConversationCreate(title="Lock Evict", model="pc-model", swarm_enabled=True)
    )
    run = store.create_swarm_run(conv.id)
    dead_agent = store.create_swarm_agent(
        run_id=run.id,
        conversation_id=conv.id,
        role="DeadAgent",
        task="Crashed",
        readonly=False,
    )
    crashed_task_agent = store.create_swarm_agent(
        run_id=run.id,
        conversation_id=conv.id,
        role="CrashedTaskAgent",
        task="Task exited without cleanup",
        readonly=False,
    )
    live_agent = store.create_swarm_agent(
        run_id=run.id,
        conversation_id=conv.id,
        role="LiveAgent",
        task="Acquire locks",
        readonly=False,
    )

    store.update_swarm_agent(dead_agent.id, status="error", phase="error", held_locks=["dead.py"])
    store.update_swarm_agent(
        crashed_task_agent.id, status="running", phase="running", held_locks=["crashed.py"]
    )
    mgr._file_locks[run.id] = {
        "dead.py": dead_agent.id,
        "crashed.py": crashed_task_agent.id,
    }

    async def _run() -> None:
        # Register a finished task for crashed_task_agent in _tasks to verify task_dead eviction
        async def _noop() -> None:
            return None

        finished_task = asyncio.create_task(_noop())
        await finished_task
        mgr._tasks[crashed_task_agent.id] = finished_task

        ok1, owner1 = await mgr.acquire_file_lock(run.id, live_agent.id, "dead.py")
        assert ok1 is True
        assert owner1 is None
        assert mgr._file_locks[run.id]["dead.py"] == live_agent.id

        ok2, owner2 = await mgr.acquire_file_lock(run.id, live_agent.id, "crashed.py")
        assert ok2 is True
        assert owner2 is None
        assert mgr._file_locks[run.id]["crashed.py"] == live_agent.id

        reloaded_dead = store.get_swarm_agent(dead_agent.id)
        reloaded_crashed = store.get_swarm_agent(crashed_task_agent.id)
        reloaded_live = store.get_swarm_agent(live_agent.id)
        assert reloaded_dead is not None and reloaded_dead.held_locks == []
        assert reloaded_crashed is not None and reloaded_crashed.held_locks == []
        assert reloaded_live is not None and reloaded_live.held_locks == ["crashed.py", "dead.py"]

    asyncio.run(_run())


def test_cancel_run_cancels_all_db_agents_clears_locks_and_wakes_events(tmp_path: Path) -> None:
    store, mgr = _make_swarm_manager(tmp_path)
    conv = store.create_conversation(
        ConversationCreate(title="Cancel Run", model="pc-model", swarm_enabled=True)
    )
    run = store.create_swarm_run(conv.id)
    ag_queued = store.create_swarm_agent(
        run_id=run.id, conversation_id=conv.id, role="Queued", task="Wait in queue"
    )
    ag_running = store.create_swarm_agent(
        run_id=run.id, conversation_id=conv.id, role="Running", task="Run work"
    )
    ag_blocked = store.create_swarm_agent(
        run_id=run.id,
        conversation_id=conv.id,
        role="Blocked",
        task="Wait on running",
        depends_on=[ag_running.id],
    )

    store.update_swarm_agent(
        ag_running.id, status="running", phase="running", active_tool="write_file", held_locks=["x.py"]
    )
    store.update_swarm_agent(ag_queued.id, status="queued", held_locks=["q.py"])
    store.update_swarm_agent(ag_blocked.id, status="blocked", held_locks=["b.py"])

    mgr._file_locks[run.id] = {
        "x.py": ag_running.id,
        "q.py": ag_queued.id,
        "b.py": ag_blocked.id,
    }

    async def _run() -> None:
        async def _hang() -> None:
            await asyncio.sleep(60)

        mgr._tasks[ag_running.id] = asyncio.create_task(_hang())
        ev_q = asyncio.Event()
        ev_r = asyncio.Event()
        ev_b = asyncio.Event()
        mgr._ready_events[ag_queued.id] = ev_q
        mgr._ready_events[ag_running.id] = ev_r
        mgr._ready_events[ag_blocked.id] = ev_b

        await mgr.cancel_run(run.id)

        assert run.id not in mgr._file_locks
        assert ev_q.is_set() is True
        assert ev_r.is_set() is True
        assert ev_b.is_set() is True

        runs = store.list_swarm_runs(conv.id)
        assert len(runs) == 1
        assert runs[0].status == "cancelled"
        agents = {a.id: a for a in runs[0].agents}
        for aid in (ag_queued.id, ag_running.id, ag_blocked.id):
            assert agents[aid].status == "cancelled"
            assert agents[aid].phase == "cancelled"
            assert agents[aid].active_tool is None
            assert agents[aid].held_locks == []

    asyncio.run(_run())
