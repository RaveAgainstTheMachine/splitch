"""Independent verification tests for Batch 3 modularity splits (v0.40.3)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.agent.engine_config_routes import build_engine_config_router
from backend.router.chat_api import build_chat_router
from backend.router.config import SplitchConfig
from backend.router.memory_store import MemoryStore
from backend.router.telemetry import ClusterState
from backend.shared import models as models_pkg
from backend.shared.models import chat as chat_models
from backend.shared.models import media as media_models
from backend.shared.models import platform as platform_models
from backend.shared.models import strata as strata_models
from backend.shared.models import telemetry as telemetry_models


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
