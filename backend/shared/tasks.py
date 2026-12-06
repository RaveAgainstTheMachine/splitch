"""
Tracked background task supervision for FastAPI router and node agent lifespans.

Prevents silent garbage-collection of fire-and-forget `asyncio.Task` objects,
logs unhandled background exceptions, and cancels/drains tasks cleanly on shutdown.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Coroutine
from typing import Any

logger = logging.getLogger("splitch.tasks")


class TaskSupervisor:
    """Own strong references to background tasks and drain them on shutdown."""

    def __init__(self) -> None:
        self._tasks: set[asyncio.Task[Any]] = set()

    @property
    def active_count(self) -> int:
        return len(self._tasks)

    def spawn(self, coro: Coroutine[Any, Any, Any], *, name: str | None = None) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro, name=name)
        self._tasks.add(task)
        task.add_done_callback(self._on_done)
        return task

    def _on_done(self, task: asyncio.Task[Any]) -> None:
        self._tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.exception(
                "Unhandled exception in background task %s",
                task.get_name(),
                exc_info=exc,
            )

    async def shutdown(self, timeout: float = 5.0) -> None:
        pending = [t for t in self._tasks if not t.done()]
        if not pending:
            return
        for t in pending:
            t.cancel()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(
                asyncio.gather(*pending, return_exceptions=True),
                timeout=timeout,
            )


default_supervisor = TaskSupervisor()


def spawn_bg(coro: Coroutine[Any, Any, Any], *, name: str | None = None) -> asyncio.Task[Any]:
    """Schedule a supervised background task via the process-wide `default_supervisor`."""
    return default_supervisor.spawn(coro, name=name)
