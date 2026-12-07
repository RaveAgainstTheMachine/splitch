"""Tests for TaskSupervisor lifecycle, non-blocking async AST audit, and Dockerfile hardening."""

from __future__ import annotations

import ast
import asyncio
import logging
from pathlib import Path

import pytest

from backend.shared.tasks import TaskSupervisor


@pytest.mark.asyncio
async def test_task_supervisor_tracks_logs_and_drains_on_shutdown(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sup = TaskSupervisor()
    ran = False
    cancelled = False

    async def quick_ok() -> None:
        nonlocal ran
        await asyncio.sleep(0.01)
        ran = True

    async def quick_fail() -> None:
        await asyncio.sleep(0.01)
        raise RuntimeError("boom-bg")

    async def forever() -> None:
        nonlocal cancelled
        try:
            await asyncio.sleep(60.0)
        except asyncio.CancelledError:
            cancelled = True
            raise

    with caplog.at_level(logging.ERROR, logger="splitch.tasks"):
        t_ok = sup.spawn(quick_ok(), name="ok_task")
        t_fail = sup.spawn(quick_fail(), name="fail_task")
        sup.spawn(forever(), name="forever_task")
        assert sup.active_count == 3
        await t_ok
        with pytest.raises(RuntimeError, match="boom-bg"):
            await t_fail
        await asyncio.sleep(0)
        assert ran is True
        assert sup.active_count == 1
        assert any("fail_task" in r.message for r in caplog.records)

        await sup.shutdown(timeout=2.0)
        assert cancelled is True
        assert sup.active_count == 0


def test_no_direct_blocking_io_or_subprocess_in_async_def() -> None:
    """AST guard: no direct read_text/write_text/subprocess.run inside async def body."""
    blocking_methods = {"read_text", "write_text", "read_bytes", "write_bytes", "run", "Popen"}
    violations: list[str] = []

    def _scan_async_body(stmts: list[ast.stmt], file_path: Path, fn_name: str) -> None:
        for stmt in stmts:
            # Nested `def` / `async def` are separate scopes (e.g. `asyncio.to_thread(_write)`)
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(stmt):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                if isinstance(node, ast.Call):
                    fn = node.func
                    name = getattr(fn, "attr", getattr(fn, "id", ""))
                    if name in blocking_methods:
                        if name == "run" and getattr(getattr(fn, "value", None), "id", "") not in (
                            "subprocess",
                        ) and getattr(getattr(fn, "value", None), "attr", "") != "subprocess":
                            continue
                        violations.append(f"{file_path}:{node.lineno} ({fn_name}): {name}()")

    for p in sorted(Path("backend").rglob("*.py")):
        tree = ast.parse(p.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.AsyncFunctionDef):
                _scan_async_body(node.body, p, node.name)

    assert violations == [], f"Direct blocking calls in async def: {violations}"


def test_dockerfile_hardening_invariants() -> None:
    df = Path("Dockerfile").read_text(encoding="utf-8")
    assert "USER splitch" in df
    assert "HEALTHCHECK " in df
    assert "uv:latest" not in df
    assert "npm ci --ignore-scripts" in df


def test_no_untracked_bare_create_task() -> None:
    """AST guard: forbid bare expression-statement create_task() in router/agent."""
    violations: list[str] = []
    for sub in ("backend/router", "backend/agent"):
        for p in sorted(Path(sub).rglob("*.py")):
            tree = ast.parse(p.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
                    fn = node.value.func
                    if isinstance(fn, ast.Attribute) and fn.attr == "create_task":
                        violations.append(f"{p}:{node.lineno}: {ast.unparse(node.value)[:80]}")
    assert violations == [], f"Untracked bare create_task calls: {violations}"
