"""Independent verification tests for Batch 3 modularity splits (v0.40.3)."""

from __future__ import annotations

import ast
import asyncio
import json
import sqlite3
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from backend.agent import main as agent_main
from backend.agent import telemetry_poller
from backend.agent.engine_config_routes import build_engine_config_router
from backend.router import app as router_app_mod
from backend.router import chat_builtin_tools, chat_store, chat_stream_runner, chat_tool_schemas
from backend.router.chat_api import build_chat_router
from backend.router.chat_context import (
    adjust_reasoning_effort_on_error,
    requires_tool_approval,
)
from backend.router.chat_mcp import call_mcp_tool
from backend.router.chat_store import ChatStore
from backend.router.chat_stream_runner import (
    ToolExecOutcome,
    _execute_media_tool,
    _execute_workspace_agent_tool,
    _handle_remember_shortcut,
    execute_chat_tool_call,
)
from backend.router.config import RouterSettings, SplitchConfig
from backend.router.http_utils import extract_agent_error_detail, raise_for_agent_error
from backend.router.memory_store import MemoryStore
from backend.router.swarm import SwarmManager
from backend.router.telemetry import ClusterState
from backend.shared import models as models_pkg
from backend.shared.models import chat as chat_models
from backend.shared.models import media as media_models
from backend.shared.models import platform as platform_models
from backend.shared.models import strata as strata_models
from backend.shared.models import telemetry as telemetry_models
from backend.shared.models.chat import ConversationCreate, ConversationSummary


def _parse_sse(raw: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    for block in raw.strip().split("\n\n"):
        if not block.strip():
            continue
        ev_name = ""
        data_lines: list[str] = []
        for line in block.splitlines():
            if line.startswith("event:"):
                ev_name = line[len("event:") :].strip()
            elif line.startswith("data:"):
                data_lines.append(line[len("data:") :].strip())
        if ev_name and data_lines:
            events.append((ev_name, json.loads("\n".join(data_lines))))
    return events


def test_models_package_reexports_all_submodules() -> None:
    expected = [
        ("LoadedModel", telemetry_models),
        ("NodeTelemetry", telemetry_models),
        ("ChatSendRequest", chat_models),
        ("ConversationSummary", chat_models),
        ("MediaJob", media_models),
        ("MediaGenerateRequest", media_models),
        ("StrataFitAssessment", strata_models),
        ("NodeStrataStatus", strata_models),
        ("RuntimeSettings", platform_models),
        ("RuntimeSettingsPatch", platform_models),
    ]
    for symbol, submod in expected:
        assert hasattr(models_pkg, symbol), f"backend.shared.models missing {symbol}"
        assert hasattr(submod, symbol), f"{submod.__name__} missing {symbol}"
        assert getattr(models_pkg, symbol) is getattr(submod, symbol)


def test_engine_config_router_runtime_usage_and_clean_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    data_root = tmp_path / "data_root"
    storage_dir = tmp_path / "models"
    storage_dir.mkdir()

    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(data_root))
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.delenv("LLAMA_CACHE", raising=False)
    monkeypatch.setattr(Path, "home", lambda: fake_home)

    part_size_bytes = 12 * 1024 * 1024  # ~0.011 GiB -> rounds to 0.01 GiB
    part_file = storage_dir / "qwen3-coder.gguf.part"
    with part_file.open("wb") as fh:
        fh.truncate(part_size_bytes)

    poll_calls = 0

    def _schedule_poll() -> None:
        nonlocal poll_calls
        poll_calls += 1

    app = FastAPI()
    app.include_router(
        build_engine_config_router(
            get_storage_path=lambda: str(storage_dir),
            schedule_poll=_schedule_poll,
        )
    )

    with TestClient(app) as tc:
        cfg_resp = tc.get("/engine/runtime-config")
        assert cfg_resp.status_code == 200
        cfg_data = cfg_resp.json()
        assert cfg_data["apply_restart"] is False
        assert cfg_data["ctx_size"] > 0
        assert isinstance(cfg_data["supported"], bool)

        usage_before = tc.get("/files/storage/usage")
        assert usage_before.status_code == 200
        before_data = usage_before.json()
        assert before_data["storage_path"] == str(storage_dir)
        assert before_data["partial_count"] == 1
        assert before_data["partial_gb"] > 0

        clean_resp = tc.post("/files/storage/clean-cache")
        assert clean_resp.status_code == 200
        clean_data = clean_resp.json()
        assert clean_data["removed_files"] == 1
        assert clean_data["freed_gb"] > 0
        assert not part_file.exists()
        assert poll_calls == 1

        usage_after = tc.get("/files/storage/usage")
        assert usage_after.status_code == 200
        after_data = usage_after.json()
        assert after_data["partial_count"] == 0
        assert after_data["partial_gb"] == 0.0


def test_chat_router_remember_streams_sse_and_persists_wal(tmp_path: Path) -> None:
    data_dir = tmp_path / "chat_data"
    skills_dir = tmp_path / "skills"
    data_dir.mkdir()
    skills_dir.mkdir()

    cluster = ClusterState(SplitchConfig())
    app = FastAPI()
    app.include_router(build_chat_router(cluster, data_dir, skills_dir))

    with TestClient(app) as tc:
        conv_resp = tc.post(
            "/api/chat/conversations",
            json={"model": "auto", "workspace_subpath": "batch3_proj"},
        )
        assert conv_resp.status_code == 200
        conv_id = conv_resp.json()["id"]

        send_resp = tc.post(
            f"/api/chat/conversations/{conv_id}/send",
            json={"content": "/remember batch3 works"},
        )
        assert send_resp.status_code == 200
        events = _parse_sse(send_resp.text)
        assert [ev for ev, _ in events] == ["user_saved", "token", "done"]

        user_saved_ev, token_ev, done_ev = events[0][1], events[1][1], events[2][1]
        assert user_saved_ev["role"] == "user"
        assert user_saved_ev["content"] == "/remember batch3 works"
        assert "batch3 works" in token_ev["text"]
        assert "project:batch3_proj" in token_ev["text"]
        assert done_ev["message"]["role"] == "assistant"
        assert done_ev["message"]["meta"]["memory_shortcut"] is True
        assert "batch3 works" in done_ev["message"]["content"]

        msgs_resp = tc.get(f"/api/chat/conversations/{conv_id}/messages")
        assert msgs_resp.status_code == 200
        msgs = msgs_resp.json()
        assert len(msgs) == 2
        assert [m["role"] for m in msgs] == ["user", "assistant"]
        assert msgs[0]["content"] == "/remember batch3 works"
        assert "batch3 works" in msgs[1]["content"]

    db_path = data_dir / "chats.db"
    with sqlite3.connect(db_path) as conn:
        journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert str(journal_mode).lower() == "wal"

    mem_store = MemoryStore(db_path)
    memories = mem_store.list_core_memories(["project:batch3_proj"])
    assert len(memories) == 1
    assert memories[0].content == "batch3 works"
    assert memories[0].source_conv_id == conv_id


def test_agent_telemetry_poller_extraction_and_reexports(tmp_path: Path) -> None:
    assert agent_main._normalize_models is telemetry_poller._normalize_models
    assert agent_main._normalize_ollama_models is telemetry_poller._normalize_ollama_models
    assert agent_main._collect_storage is telemetry_poller._collect_storage

    models = agent_main._normalize_models(
        {
            "data": [
                {"id": "qwen3-30b", "status": {"value": "loaded"}},
                {"id": "llama-8b", "status": "loading"},
                {"id": "idle-model", "status": {"value": "unloaded"}},
                {"id": ""},
                "not-a-dict",
            ]
        }
    )
    assert [(m.id, m.status) for m in models] == [
        ("qwen3-30b", "loaded"),
        ("llama-8b", "loading"),
        ("idle-model", "unloaded"),
    ]

    ollama_models = agent_main._normalize_ollama_models(
        {"models": [{"name": "qwen2.5:7b"}, {"name": "nomic-embed-text"}, {}]},
        {"models": [{"name": "qwen2.5:7b"}]},
    )
    assert [(m.id, m.status) for m in ollama_models] == [
        ("qwen2.5:7b", "loaded"),
        ("nomic-embed-text", "unloaded"),
    ]

    mounted, total_gb, free_gb = agent_main._collect_storage(str(tmp_path))
    assert mounted is True
    assert total_gb > 0
    assert free_gb >= 0

    nested_missing = tmp_path / "missing_a" / "missing_b"
    mounted_nested, total_nested, free_nested = agent_main._collect_storage(str(nested_missing))
    assert mounted_nested is True
    assert total_nested > 0
    assert free_nested >= 0


def _calls_named(node: ast.AST, fn_name: str) -> list[ast.Call]:
    return [
        n
        for n in ast.walk(node)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Name)
        and n.func.id == fn_name
    ]


def test_updater_should_build_ui_uses_ignore_scripts() -> None:
    import inspect
    import textwrap

    from backend.shared.updater import (
        _rebuild_dashboard_bundle,
        fix_doctor_issues,
        perform_rollback,
        perform_update,
    )

    def _fn_ast(fn: object) -> ast.FunctionDef:
        parsed = ast.parse(textwrap.dedent(inspect.getsource(fn)))
        node = parsed.body[0]
        assert isinstance(node, ast.FunctionDef)
        return node

    funcs = {
        "_rebuild_dashboard_bundle": _fn_ast(_rebuild_dashboard_bundle),
        "perform_update": _fn_ast(perform_update),
        "perform_rollback": _fn_ast(perform_rollback),
        "fix_doctor_issues": _fn_ast(fix_doctor_issues),
    }

    rebuild_fn = funcs["_rebuild_dashboard_bundle"]
    list_literals: list[list[str]] = []
    for node in ast.walk(rebuild_fn):
        if isinstance(node, ast.List):
            strs = [
                elt.value
                for elt in node.elts
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
            ]
            if strs:
                list_literals.append(strs)

    ci_cmds = [s for s in list_literals if "ci" in s]
    install_cmds = [s for s in list_literals if "install" in s]
    build_cmds = [s for s in list_literals if "run" in s and "build" in s]
    assert ci_cmds and all("--ignore-scripts" in cmd for cmd in ci_cmds)
    assert install_cmds and all("--ignore-scripts" in cmd for cmd in install_cmds)
    assert build_cmds

    for caller_name in ("perform_update", "perform_rollback", "fix_doctor_issues"):
        assert _calls_named(funcs[caller_name], "_rebuild_dashboard_bundle"), (
            f"{caller_name} must call _rebuild_dashboard_bundle"
        )

    for gated_caller in ("perform_update", "perform_rollback"):
        should_build_blocks = [
            node
            for node in ast.walk(funcs[gated_caller])
            if isinstance(node, ast.If)
            and isinstance(node.test, ast.Name)
            and node.test.id == "should_build_ui"
        ]
        assert len(should_build_blocks) == 1
        assert _calls_named(should_build_blocks[0], "_rebuild_dashboard_bundle")


def test_http_utils_extract_and_raise_for_agent_error() -> None:
    ok_resp = httpx.Response(status_code=200, json={"ok": True})
    raise_for_agent_error(ok_resp)

    border_ok_resp = httpx.Response(status_code=399, text="redirect-like")
    raise_for_agent_error(border_ok_resp)

    json_err_resp = httpx.Response(status_code=422, json={"detail": "Unsupported gguf quantization"})
    assert extract_agent_error_detail(json_err_resp) == "Unsupported gguf quantization"
    with pytest.raises(HTTPException) as exc_json:
        raise_for_agent_error(json_err_resp)
    assert exc_json.value.status_code == 422
    assert exc_json.value.detail == "Unsupported gguf quantization"

    long_plain = "gateway failure: " + ("x" * 350)
    plain_resp = httpx.Response(status_code=502, text=long_plain)
    assert extract_agent_error_detail(plain_resp, max_len=40) == long_plain[:40]
    with pytest.raises(HTTPException) as exc_plain:
        raise_for_agent_error(plain_resp, max_len=40)
    assert exc_plain.value.status_code == 502
    assert exc_plain.value.detail == long_plain[:40]

    no_detail_json = httpx.Response(status_code=500, json={"error": "boom"})
    assert extract_agent_error_detail(no_detail_json) == '{"error":"boom"}'
    with pytest.raises(HTTPException) as exc_no_detail:
        raise_for_agent_error(no_detail_json)
    assert exc_no_detail.value.status_code == 500
    assert exc_no_detail.value.detail == '{"error":"boom"}'


def test_create_router_app_binds_expected_app_state() -> None:
    bound_app = router_app_mod.create_router_app()
    assert bound_app is router_app_mod.app
    for attr, expected in (
        ("config", router_app_mod.config),
        ("cluster", router_app_mod.cluster),
        ("join_tokens", router_app_mod.join_tokens),
        ("session_tokens", router_app_mod._SESSION_TOKENS),
        ("login_failures", router_app_mod._LOGIN_FAILURES),
    ):
        assert hasattr(bound_app.state, attr)
        assert getattr(bound_app.state, attr) is expected

    fresh_app = FastAPI()
    returned = router_app_mod.bind_router_state(fresh_app)
    assert returned is fresh_app
    assert fresh_app.state.config is router_app_mod.config
    assert fresh_app.state.cluster is router_app_mod.cluster
    assert fresh_app.state.join_tokens is router_app_mod.join_tokens
    assert fresh_app.state.session_tokens is router_app_mod._SESSION_TOKENS
    assert fresh_app.state.login_failures is router_app_mod._LOGIN_FAILURES


def test_execute_media_tool_without_service_returns_not_configured() -> None:
    for tool_name in ("generate_image", "generate_video"):
        ok, msg, media_url, media_kind = asyncio.run(
            _execute_media_tool(
                t_name=tool_name,
                parsed_args={"prompt": "a cat"},
                media_service=None,
            )
        )
        assert ok is False
        assert "not configured" in msg.lower()
        assert media_url is None
        assert media_kind is None


def test_chat_stream_runner_extracted_helpers_edge_cases(tmp_path: Path) -> None:
    db_path = tmp_path / "chats.db"
    store = ChatStore(db_path)
    mem_store = MemoryStore(db_path)
    conv = store.create_conversation(
        ConversationCreate(title="Helper Test", memory_mode="read_only")
    )

    packets_ro = asyncio.run(
        _handle_remember_shortcut(
            conv_id=conv.id,
            conv=conv,
            stripped_req="/remember should not write",
            store=store,
            mem_store=mem_store,
        )
    )
    events_ro = _parse_sse(b"".join(packets_ro).decode("utf-8"))
    assert [ev for ev, _ in events_ro] == ["token", "done"]
    assert "read_only" in events_ro[0][1]["text"]
    assert mem_store.list_core_memories(["global"]) == []

    conv_rw = store.create_conversation(
        ConversationCreate(title="RW Test", memory_mode="read_write")
    )
    packets_global = asyncio.run(
        _handle_remember_shortcut(
            conv_id=conv_rw.id,
            conv=conv_rw,
            stripped_req="/remember global always verify",
            store=store,
            mem_store=mem_store,
        )
    )
    events_global = _parse_sse(b"".join(packets_global).decode("utf-8"))
    assert [ev for ev, _ in events_global] == ["token", "done"]
    assert "`global`" in events_global[0][1]["text"]
    global_mems = mem_store.list_core_memories(["global"])
    assert len(global_mems) == 1
    assert global_mems[0].content == "always verify"

    cluster = ClusterState(SplitchConfig())
    offline_conv = ConversationSummary(
        id="conv_offline",
        title="Offline",
        exec_node="nonexistent-node",
        created_at=1.0,
        updated_at=1.0,
    )
    ok_ws, msg_ws, diff_ws, ver_ws, sbx_ws = asyncio.run(
        _execute_workspace_agent_tool(
            cluster=cluster,
            active_conv=offline_conv,
            conv=offline_conv,
            t_name="read_file",
            parsed_args={"path": "README.md"},
        )
    )
    assert ok_ws is False
    assert "offline" in msg_ws.lower()
    assert (diff_ws, ver_ws, sbx_ws) == (None, None, None)


def test_chat_store_wal_pragmas_and_conversations_list_index(tmp_path: Path) -> None:
    db_path = tmp_path / "chats.db"
    ChatStore(db_path)

    # Verify a fresh connection via _connect() has expected pragmas and index.
    store = ChatStore(db_path)
    conn = store._connect()
    try:
        journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        synchronous = conn.execute("PRAGMA synchronous").fetchone()[0]
        temp_store = conn.execute("PRAGMA temp_store").fetchone()[0]
        cache_size = conn.execute("PRAGMA cache_size").fetchone()[0]

        assert str(journal_mode).lower() == "wal"
        assert synchronous == 1
        assert temp_store == 2
        assert cache_size == -16000

        idx_row = conn.execute(
            "SELECT name, tbl_name FROM sqlite_master "
            "WHERE type = 'index' AND name = 'idx_conversations_list'"
        ).fetchone()
        assert idx_row is not None
        assert idx_row["name"] == "idx_conversations_list"
        assert idx_row["tbl_name"] == "conversations"

        idx_cols = [
            row["name"]
            for row in conn.execute("PRAGMA index_info('idx_conversations_list')").fetchall()
        ]
        assert idx_cols == ["deleted_at", "pinned", "updated_at"]
    finally:
        conn.close()


def test_cluster_state_agent_http_fallback_and_shared_pool(tmp_path: Path) -> None:
    cfg = SplitchConfig(router=RouterSettings(state_file=str(tmp_path / "state.json")))
    cluster = ClusterState(cfg, data_dir=tmp_path)

    async def _exercise() -> None:
        assert cluster._agent_client is None
        async with cluster.agent_http(timeout=5.0, headers={"X-Test": "fallback"}) as fallback:
            assert isinstance(fallback, httpx.AsyncClient)
            assert not fallback.is_closed
            assert fallback.headers.get("x-test") == "fallback"
        assert fallback.is_closed

        await cluster.start()
        shared_ref = None
        try:
            assert cluster._agent_client is not None
            async with cluster.agent_http() as shared:
                shared_ref = shared
                assert shared is cluster._agent_client
                assert not shared.is_closed
            assert not shared.is_closed
        finally:
            await cluster.stop()

        assert cluster._agent_client is None
        assert shared_ref is not None and shared_ref.is_closed

    asyncio.run(_exercise())


def test_chat_store_and_stream_runner_phase1_reexports() -> None:
    for symbol in (
        "APPROVAL_REQUIRED_TOOLS",
        "MEDIA_TOOLS_SCHEMA",
        "WORKSPACE_TOOLS_SCHEMA",
        "MCP_DISCOVERY_TOOLS_SCHEMA",
        "SKILL_DISCOVERY_TOOLS_SCHEMA",
        "SWARM_TOOLS_SCHEMA",
    ):
        assert hasattr(chat_store, symbol), f"chat_store missing {symbol}"
        assert hasattr(chat_tool_schemas, symbol), f"chat_tool_schemas missing {symbol}"
        assert getattr(chat_store, symbol) is getattr(chat_tool_schemas, symbol)

    for symbol in (
        "ToolExecOutcome",
        "execute_chat_tool_call",
        "_handle_remember_shortcut",
        "_execute_media_tool",
        "_execute_workspace_agent_tool",
    ):
        assert hasattr(chat_stream_runner, symbol), f"chat_stream_runner missing {symbol}"
        assert hasattr(chat_builtin_tools, symbol), f"chat_builtin_tools missing {symbol}"
        assert getattr(chat_stream_runner, symbol) is getattr(chat_builtin_tools, symbol)


def test_execute_chat_tool_call_denial_plan_mode_and_write_artifact(tmp_path: Path) -> None:
    db_path = tmp_path / "chats.db"
    data_dir = tmp_path / "data"
    skills_dir = tmp_path / "skills"
    data_dir.mkdir()
    skills_dir.mkdir()

    store = ChatStore(db_path)
    mem_store = MemoryStore(db_path)
    conv_build = store.create_conversation(
        ConversationCreate(title="Build Conv", agent_mode="build")
    )
    conv_plan = store.create_conversation(
        ConversationCreate(title="Plan Conv", agent_mode="plan")
    )

    cfg = SplitchConfig(router=RouterSettings(state_file=str(tmp_path / "state.json")))
    cluster = ClusterState(cfg, data_dir=tmp_path)
    pending_approvals: dict[str, asyncio.Future[bool]] = {}
    swarm_mgr = SwarmManager(
        cluster,
        store,
        pending_approvals,
        requires_tool_approval,
        adjust_reasoning_effort_on_error,
        call_mcp_tool,
    )

    async def _invoke(
        *,
        active_conv: ConversationSummary,
        t_name: str,
        parsed_args: dict[str, Any],
        approved: bool,
    ) -> tuple[ToolExecOutcome, list[tuple[str, dict[str, Any]]]]:
        outcome = ToolExecOutcome()
        chunks: list[bytes] = []
        async for pkt in execute_chat_tool_call(
            t_name=t_name,
            parsed_args=parsed_args,
            approved=approved,
            conv_id=active_conv.id,
            conv=active_conv,
            active_conv=active_conv,
            cluster=cluster,
            store=store,
            mem_store=mem_store,
            swarm_mgr=swarm_mgr,
            media_service=None,
            data_dir=data_dir,
            skills_dir=skills_dir,
            eff_skills=[],
            mcp_map={},
            mcp_tools_only=[],
            exec_node=None,
            drain_swarm=lambda _rid: [],
            outcome=outcome,
        ):
            chunks.append(pkt)
        events = _parse_sse(b"".join(chunks).decode("utf-8")) if chunks else []
        return outcome, events

    # (a) approved=False returns outcome.ok is False and "denied by user"
    denied_outcome, denied_events = asyncio.run(
        _invoke(
            active_conv=conv_build,
            t_name="read_file",
            parsed_args={"path": "README.md"},
            approved=False,
        )
    )
    assert denied_outcome.ok is False
    assert "denied by user" in denied_outcome.output.lower()
    assert denied_outcome.pause_after_round is False
    assert denied_events == []

    # (b) agent_mode="plan" + "write_file" returns outcome.ok is False and "Plan Mode"
    plan_outcome, plan_events = asyncio.run(
        _invoke(
            active_conv=conv_plan,
            t_name="write_file",
            parsed_args={"path": "foo.txt", "content": "bar"},
            approved=True,
        )
    )
    assert plan_outcome.ok is False
    assert "Plan Mode" in plan_outcome.output
    assert plan_outcome.pause_after_round is False
    assert plan_events == []

    # (c1) write_artifact without approval keeps draft status and pause_after_round=False
    draft_outcome, draft_events = asyncio.run(
        _invoke(
            active_conv=conv_plan,
            t_name="write_artifact",
            parsed_args={
                "slug": "notes.md",
                "title": "Design Notes",
                "kind": "report",
                "content": "# Design Notes\nInitial draft.",
                "summary": "Draft summary",
                "request_approval": False,
            },
            approved=True,
        )
    )
    assert draft_outcome.ok is True
    assert draft_outcome.pause_after_round is False
    assert [ev for ev, _ in draft_events] == ["artifact_updated"]
    assert draft_events[0][1]["status"] == "draft"

    # (c2) write_artifact with request_approval=True yields artifact_updated SSE,
    # persists artifact in ChatStore, sets outcome.ok is True and pause_after_round is True
    art_outcome, art_events = asyncio.run(
        _invoke(
            active_conv=conv_plan,
            t_name="write_artifact",
            parsed_args={
                "slug": "impl-plan.md",
                "title": "Implementation Plan",
                "kind": "plan",
                "content": "## Steps\n1. Verify Phase 1.",
                "summary": "Phase 1 plan",
                "request_approval": True,
            },
            approved=True,
        )
    )
    assert art_outcome.ok is True
    assert art_outcome.pause_after_round is True
    assert [ev for ev, _ in art_events] == ["artifact_updated"]
    ev_payload = art_events[0][1]
    assert ev_payload["slug"] == "impl-plan.md"
    assert ev_payload["title"] == "Implementation Plan"
    assert ev_payload["kind"] == "plan"
    assert ev_payload["status"] == "awaiting_approval"

    persisted_list = store.list_artifacts(conv_plan.id)
    assert any(a.id == ev_payload["id"] for a in persisted_list)
    persisted = store.get_artifact(conv_plan.id, ev_payload["id"])
    assert persisted is not None
    assert persisted.slug == "impl-plan.md"
    assert persisted.content == "## Steps\n1. Verify Phase 1."
    assert persisted.status == "awaiting_approval"
    assert persisted.current_version == 1

    # (c3) Empty write_artifact content is rejected cleanly
    empty_outcome, empty_events = asyncio.run(
        _invoke(
            active_conv=conv_plan,
            t_name="write_artifact",
            parsed_args={"slug": "empty.md", "content": "   "},
            approved=True,
        )
    )
    assert empty_outcome.ok is False
    assert "empty" in empty_outcome.output.lower()
    assert empty_events == []
