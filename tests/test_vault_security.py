"""Independent zero-mock security verification tests for Splitch S2 (Obsidian Vault Security Hardening)."""

from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.router.chat_builtin_tools import ToolExecOutcome, execute_chat_tool_call
from backend.router.chat_context import (
    adjust_reasoning_effort_on_error,
    prepare_chat_turn,
    requires_tool_approval,
)
from backend.router.chat_mcp import call_mcp_tool
from backend.router.chat_store import ChatStore
from backend.router.config import SplitchConfig
from backend.router.memory_store import MemoryStore
from backend.router.swarm import SwarmManager
from backend.router.telemetry import ClusterState
from backend.router.vault_kb import (
    _safe_note_path,
    build_vault_kb_router,
    find_secret_violations,
    redact_secrets,
    vault_add_todo_sync,
    vault_read_sync,
    vault_search_sync,
    vault_write_sync,
)
from backend.shared.models import ChatMessageRecord, ConversationCreate, ConversationUpdate


def _secret_samples() -> list[tuple[str, str]]:
    """Construct synthetic secret fixtures dynamically so static repo leak scanners never false-positive."""
    pem_begin = "-----BEGIN " + "RSA PRIVATE KEY-----"
    pem_end = "-----END " + "RSA PRIVATE KEY-----"
    return [
        ("private_key", f"{pem_begin}\nMIIEowIBAAKCAQEAtestpayload\n{pem_end}"),
        ("openai_or_anthropic_key", "sk-" + "proj_" + "AbCdEfGhIjKlMnOpQrStUvWxYz123456"),
        ("openai_or_anthropic_key", "sk-" + "ant-api03-" + "AbCdEfGhIjKlMnOpQrStUvWx123456"),
        ("stripe_key", "sk_" + "live_" + "51AbCdEfGhIjKlMnOpQrSt"),
        ("stripe_key", "rk_" + "live_" + "51AbCdEfGhIjKlMnOpQrSt"),
        ("stripe_key", "pk_" + "live_" + "51AbCdEfGhIjKlMnOpQrSt"),
        ("splitch_api_key", "sp_" + "AbCdEfGhIjKlMnOpQrStUvWx12"),
        ("github_token", "ghp_" + "AbCdEfGhIjKlMnOpQrStUvWxYz1234567890"),
        ("github_token", "github_pat_" + "11ABCDEFG_0123456789abcdefABCDEF"),
        ("aws_access_key", "AKIA" + "IOSFODNN7EXAMPLE"),
        ("gcp_api_key", "AIza" + "SyDaGmWKa4JsXZ-HjGw7ISLn_3namBGt66Y"),
        ("slack_token", "xoxb-" + "123456789012" + "-" + "abcdefghijklmnopqr"),
        (
            "jwt_token",
            "eyJ" + "hbGciOiJIUzI1NiJ9" + ".eyJ" + "zdWIiOiIxMjM0NTY3ODkwIn0" + ".SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c",
        ),
        ("wireguard_key", "PrivateKey = " + "A" * 43 + "="),
        ("wireguard_key", "PresharedKey=" + "B" * 43 + "="),
        ("auth_header", "Bearer " + "AbCdEfGhIjKlMnOpQrSt1234"),
        ("auth_header", "Basic " + "dXNlcjpzdXBlcnNlY3JldA=="),
        ("url_credentials", "https://" + "deployuser:S3cr3tP4ss" + "@db.internal.local:5432/prod"),
        ("credential_assignment", "password=" + "SuperSecretPass123!"),
        ("credential_assignment", "secret=" + "TopSecretValue999"),
        ("credential_assignment", "api_key=" + "my_custom_key_value_123"),
        ("credential_assignment", "access_token=" + "tok_value_abcdef12345"),
        ("credential_assignment", "SPLITCH_API_KEY=" + "custom_splitch_val_1234"),
        ("credential_assignment", "SPLITCH_AGENT_TOKEN=" + "agent_tok_val_12345"),
    ]


# ── 1. Expanded Secret Scanner & Read-Side Redaction ──────────────────────────


def test_secret_scanner_detects_and_redacts_all_supported_patterns() -> None:
    for expected_label, sample in _secret_samples():
        violations = find_secret_violations(sample)
        assert expected_label in violations, f"Expected {expected_label} in {violations} for {sample!r}"
        redacted = redact_secrets(sample)
        assert "[REDACTED:" in redacted
        assert sample not in redacted


def test_benign_markdown_not_falsely_blocked_or_redacted(tmp_path: Path) -> None:
    vault_dir = tmp_path / "vault"
    vault_dir.mkdir()

    benign_notes = [
        "# Project Plan\n\nUse local AI router for inference.\n",
        "DB credentials are stored via bw://homelab/db pointer.\n",
        "Docs link: https://example.com/docs/auth?tab=overview\n",
        "Policy note: rotate tokens quarterly; never store raw keys.\n",
        "See bearer of good news and basic overview of WireGuard peers.\n",
    ]
    for idx, content in enumerate(benign_notes):
        assert find_secret_violations(content) == []
        assert redact_secrets(content) == content
        res = vault_write_sync(vault_dir, f"notes/benign-{idx}.md", content)
        assert res["ok"] is True
        assert vault_read_sync(vault_dir, f"notes/benign-{idx}.md") == content

    todo_res = vault_add_todo_sync(vault_dir, "notes/benign-0.md", "Reference bw://homelab/db in runbook")
    assert todo_res["ok"] is True
    assert "- [ ] Reference bw://homelab/db in runbook" in vault_read_sync(vault_dir, "notes/benign-0.md")


def test_vault_write_and_todo_reject_all_secrets_and_read_search_redact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault_dir = tmp_path / "vault"
    vault_dir.mkdir()

    # Write & todo guards reject every secret type without writing to disk
    for idx, (_label, sample) in enumerate(_secret_samples()):
        note_rel = f"blocked/note-{idx}.md"
        with pytest.raises(ValueError, match="Secret-scrub guard"):
            vault_write_sync(vault_dir, note_rel, f"config:\n{sample}\n")
        assert not (vault_dir / note_rel).exists()

        with pytest.raises(ValueError, match="Secret-scrub guard"):
            vault_add_todo_sync(vault_dir, "blocked/todos.md", f"use {sample}")
        assert not (vault_dir / "blocked/todos.md").exists()

    # Pre-existing note containing raw secrets must be redacted on read, search_sync, and GET /api/vault/search
    raw_lines = [
        "# Existing Legacy Note",
        f"needle_pem\n{_secret_samples()[0][1]}",
    ]
    single_line_samples: list[str] = []
    for idx, (label, sample) in enumerate(_secret_samples()[1:], start=1):
        single_line_samples.append(sample)
        raw_lines.append(f"needle_item_{idx} ({label}): {sample}")

    legacy_path = vault_dir / "legacy.md"
    legacy_path.write_text("\n".join(raw_lines) + "\n", encoding="utf-8")

    read_out = vault_read_sync(vault_dir, "legacy.md")
    assert "[REDACTED:private_key]" in read_out
    assert "MIIEowIBAAKCAQEAtestpayload" not in read_out
    assert vault_search_sync(vault_dir, "MIIEowIBAAKCAQEAtestpayload") == []
    target_note = vault_dir / "real_note.md"
    target_note.write_text("INTERNAL_SYMLINK_NEEDLE\n", encoding="utf-8")
    if os.name == "posix":
        (vault_dir / "internal_link.md").symlink_to(target_note)
        hits_internal = vault_search_sync(vault_dir, "INTERNAL_SYMLINK_NEEDLE")
        assert [h["path"] for h in hits_internal] == ["real_note.md"]
    for sample in single_line_samples:
        assert sample not in read_out

    # vault_search_sync redacts snippets
    for idx, sample in enumerate(single_line_samples, start=1):
        hits = vault_search_sync(vault_dir, f"needle_item_{idx}")
        assert len(hits) == 1
        assert hits[0]["path"] == "legacy.md"
        assert "[REDACTED:" in hits[0]["snippet"]
        assert sample not in hits[0]["snippet"]

    # GET /api/vault/search redacts snippets too
    monkeypatch.setenv("SPLITCH_VAULT_PATH", str(vault_dir))
    app = FastAPI()
    app.include_router(build_vault_kb_router())
    client = TestClient(app)

    for idx, sample in enumerate(single_line_samples[:6], start=1):
        resp = client.get(f"/api/vault/search?q=needle_item_{idx}")
        assert resp.status_code == 200
        items = resp.json()
        assert len(items) == 1
        assert "[REDACTED:" in items[0]["snippet"]
        assert sample not in items[0]["snippet"]


# ── 2. Hidden Path & Symlink Hard-Block + Status Non-Disclosure ───────────────


def test_hidden_paths_blocked_on_reads_writes_and_listing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault_dir = tmp_path / "vault-secret-name"
    vault_dir.mkdir()
    (vault_dir / "visible.md").write_text("# Visible\nHello\n", encoding="utf-8")

    for hidden_dir in (".obsidian", ".git", ".trash"):
        d = vault_dir / hidden_dir
        d.mkdir()
        (d / "secret.md").write_text("hidden content", encoding="utf-8")
    (vault_dir / ".env").write_text("SECRET=12345678", encoding="utf-8")
    (vault_dir / ".env.md").write_text("hidden dotfile note", encoding="utf-8")

    hidden_targets = [
        ".obsidian/workspace.json",
        ".obsidian/secret.md",
        ".git/config",
        ".git/secret.md",
        ".trash/secret.md",
        ".env",
        ".hidden.md",
        "sub/.hidden/note.md",
    ]
    for target in hidden_targets:
        with pytest.raises(ValueError, match="Hidden path access blocked"):
            _safe_note_path(vault_dir, target)
        with pytest.raises(ValueError, match="Hidden path access blocked"):
            vault_read_sync(vault_dir, target)
        with pytest.raises(ValueError, match="Hidden path access blocked"):
            vault_write_sync(vault_dir, target, "blocked")
        with pytest.raises(ValueError, match="Hidden path access blocked"):
            vault_add_todo_sync(vault_dir, target, "blocked todo")

    # Search and status must ignore hidden notes and never leak raw filesystem path
    assert vault_search_sync(vault_dir, "hidden") == []
    monkeypatch.setenv("SPLITCH_VAULT_PATH", str(vault_dir))
    app = FastAPI()
    app.include_router(build_vault_kb_router())
    client = TestClient(app)

    status_resp = client.get("/api/vault/status")
    assert status_resp.status_code == 200
    status_json = status_resp.json()
    assert status_json == {"enabled": True, "vault_name": "vault-secret-name", "note_count": 1}
    assert "path" not in status_json
    assert str(vault_dir) not in status_resp.text

    # Disabled status also never leaks path
    monkeypatch.delenv("SPLITCH_VAULT_PATH", raising=False)
    disabled_resp = client.get("/api/vault/status")
    assert disabled_resp.status_code == 200
    assert disabled_resp.json() == {"enabled": False, "vault_name": "", "note_count": 0}
    assert "path" not in disabled_resp.json()


def test_symlink_file_and_parent_dir_blocked_on_read_and_write(tmp_path: Path) -> None:
    if os.name != "posix":
        pytest.skip("POSIX symlink test")

    vault_dir = tmp_path / "vault"
    vault_dir.mkdir()
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()

    inside_real = vault_dir / "real.md"
    inside_real.write_text("# Inside Real\n", encoding="utf-8")
    outside_file = outside_dir / "outside.md"
    outside_file.write_text("# Outside Secret\n", encoding="utf-8")

    # File symlinks (pointing both outside and inside)
    (vault_dir / "link_out.md").symlink_to(outside_file)
    (vault_dir / "link_in.md").symlink_to(inside_real)

    # Parent directory symlinks (pointing both outside and inside)
    inside_sub = vault_dir / "real_sub"
    inside_sub.mkdir()
    (inside_sub / "child.md").write_text("# Child\n", encoding="utf-8")
    (vault_dir / "dir_link_out").symlink_to(outside_dir)
    (vault_dir / "dir_link_in").symlink_to(inside_sub)

    symlink_paths = [
        "link_out.md",
        "link_out",
        "link_in.md",
        "dir_link_out/outside.md",
        "dir_link_in/child.md",
        "dir_link_out/new_file.md",
    ]
    for sp in symlink_paths:
        with pytest.raises(ValueError, match="Symlink access blocked|Path traversal blocked"):
            _safe_note_path(vault_dir, sp)
        with pytest.raises(ValueError, match="Symlink access blocked|Path traversal blocked"):
            vault_read_sync(vault_dir, sp)
        with pytest.raises(ValueError, match="Symlink access blocked|Path traversal blocked"):
            vault_write_sync(vault_dir, sp, "overwrite attempt")
        with pytest.raises(ValueError, match="Symlink access blocked|Path traversal blocked"):
            vault_add_todo_sync(vault_dir, sp, "todo attempt")

    assert not (outside_dir / "new_file.md").exists()


# ── 3. Per-Conversation Opt-In, Schema Migration & Tainted Read Approval ──────


def test_chat_store_vault_enabled_default_migration_update_and_fork(tmp_path: Path) -> None:
    # 1. Existing DB created without vault_enabled column migrates cleanly with default 0
    legacy_db = tmp_path / "legacy_chat.db"
    now = time.time()
    with sqlite3.connect(str(legacy_db)) as conn:
        conn.execute(
            """
            CREATE TABLE conversations (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                model TEXT NOT NULL DEFAULT 'auto',
                exec_node TEXT NOT NULL DEFAULT '',
                workspace_subpath TEXT NOT NULL DEFAULT '',
                tools_enabled INTEGER NOT NULL DEFAULT 1,
                web_search_enabled INTEGER NOT NULL DEFAULT 0,
                swarm_enabled INTEGER NOT NULL DEFAULT 0,
                auto_approve INTEGER NOT NULL DEFAULT 0,
                auto_compact INTEGER NOT NULL DEFAULT 1,
                pinned INTEGER NOT NULL DEFAULT 0,
                compacted_summary TEXT NOT NULL DEFAULT '',
                compacted_through_ts REAL NOT NULL DEFAULT 0.0,
                enabled_skills_json TEXT NOT NULL DEFAULT '[]',
                enabled_mcps_json TEXT NOT NULL DEFAULT '[]',
                system_prompt TEXT NOT NULL DEFAULT '',
                deleted_at REAL DEFAULT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
            """
        )
        conn.execute(
            "INSERT INTO conversations (id, title, created_at, updated_at) VALUES (?, ?, ?, ?)",
            ("legacy1", "Legacy Conv", now, now),
        )

    migrated_store = ChatStore(legacy_db)
    with sqlite3.connect(str(legacy_db)) as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(conversations)").fetchall()}
        assert "vault_enabled" in cols
        raw_val = conn.execute(
            "SELECT vault_enabled FROM conversations WHERE id = 'legacy1'"
        ).fetchone()[0]
        assert raw_val == 0
    legacy_conv = migrated_store.get_conversation("legacy1")
    assert legacy_conv is not None
    assert legacy_conv.vault_enabled is False

    # 2. Fresh DB create, update, and fork persistence
    store = ChatStore(tmp_path / "chat.db")
    c_default = store.create_conversation(ConversationCreate(title="Default Vault Off"))
    assert c_default.vault_enabled is False
    with sqlite3.connect(str(tmp_path / "chat.db")) as conn:
        db_flag = conn.execute(
            "SELECT vault_enabled FROM conversations WHERE id = ?", (c_default.id,)
        ).fetchone()[0]
        assert db_flag == 0

    c_on = store.create_conversation(ConversationCreate(title="Vault On", vault_enabled=True))
    assert c_on.vault_enabled is True

    # Add message & fork preserves vault_enabled=True
    msg = ChatMessageRecord(
        id="m1",
        conversation_id=c_on.id,
        role="user",
        content="hello",
        created_at=time.time(),
    )
    store.add_message(msg)
    fork_res = store.fork_conversation(c_on.id, "m1")
    assert fork_res is not None
    forked_conv, _ = fork_res
    assert forked_conv.vault_enabled is True

    # Update toggles vault_enabled off and persists
    updated = store.update_conversation(c_on.id, ConversationUpdate(vault_enabled=False))
    assert updated is not None
    assert updated.vault_enabled is False
    reloaded = store.get_conversation(c_on.id)
    assert reloaded is not None
    assert reloaded.vault_enabled is False

    # Fork of disabled conversation stays disabled
    fork_off = store.fork_conversation(c_on.id, "m1")
    assert fork_off is not None
    assert fork_off[0].vault_enabled is False


@pytest.mark.asyncio
async def test_prepare_chat_turn_and_execute_chat_tool_call_enforce_vault_opt_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault_dir = tmp_path / "vault"
    vault_dir.mkdir()
    vault_write_sync(vault_dir, "projects/splitch.md", "# Splitch\nVault secret plan.\n")
    monkeypatch.setenv("SPLITCH_VAULT_PATH", str(vault_dir))

    data_dir = tmp_path / "data"
    skills_dir = tmp_path / "skills"
    scopes_file = data_dir / "scopes.json"
    store = ChatStore(data_dir / "chat.db")
    mem_store = MemoryStore(data_dir / "memory.db")
    cluster = ClusterState(SplitchConfig(), data_dir=data_dir)
    swarm_mgr = SwarmManager(
        cluster=cluster,
        store=store,
        pending_approvals={},
        approval_checker=requires_tool_approval,
        adjust_reasoning_fn=adjust_reasoning_effort_on_error,
        mcp_caller=call_mcp_tool,
    )

    conv_off = store.create_conversation(ConversationCreate(title="Off", vault_enabled=False))
    conv_on = store.create_conversation(ConversationCreate(title="On", vault_enabled=True))

    # prepare_chat_turn excludes VAULT_TOOLS_SCHEMA when vault_enabled=False
    _, turn_off = await prepare_chat_turn(
        conv=conv_off,
        cluster=cluster,
        store=store,
        data_dir=data_dir,
        skills_dir=skills_dir,
        scopes_file=scopes_file,
        media_service=None,
        memory_store=mem_store,
        user_prompt="search vault",
    )
    tool_names_off = {t["function"]["name"] for t in turn_off.tools_payload}
    assert not any(name.startswith("vault_") for name in tool_names_off)

    # prepare_chat_turn includes VAULT_TOOLS_SCHEMA when vault_enabled=True
    _, turn_on = await prepare_chat_turn(
        conv=conv_on,
        cluster=cluster,
        store=store,
        data_dir=data_dir,
        skills_dir=skills_dir,
        scopes_file=scopes_file,
        media_service=None,
        memory_store=mem_store,
        user_prompt="search vault",
    )
    tool_names_on = {t["function"]["name"] for t in turn_on.tools_payload}
    assert {"vault_search", "vault_read", "vault_write", "vault_add_todo"} <= tool_names_on

    # execute_chat_tool_call refuses all vault_* tools when active_conv.vault_enabled=False
    for tool_name, args in (
        ("vault_search", {"query": "Splitch"}),
        ("vault_read", {"path": "projects/splitch.md"}),
        ("vault_write", {"path": "projects/new.md", "content": "hi"}),
        ("vault_add_todo", {"path": "projects/splitch.md", "item": "test"}),
    ):
        outcome = ToolExecOutcome()
        async for _frame in execute_chat_tool_call(
            t_name=tool_name,
            parsed_args=args,
            approved=True,
            conv_id=conv_off.id,
            conv=conv_off,
            active_conv=conv_off,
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
            drain_swarm=lambda _run_id: [],
            outcome=outcome,
        ):
            pass
        assert outcome.ok is False
        assert "disabled" in outcome.output.lower()

    # execute_chat_tool_call succeeds when active_conv.vault_enabled=True
    ok_outcome = ToolExecOutcome()
    async for _frame in execute_chat_tool_call(
        t_name="vault_read",
        parsed_args={"path": "projects/splitch.md"},
        approved=True,
        conv_id=conv_on.id,
        conv=conv_on,
        active_conv=conv_on,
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
        drain_swarm=lambda _run_id: [],
        outcome=ok_outcome,
    ):
        pass
    assert ok_outcome.ok is True
    assert "Vault secret plan." in ok_outcome.output


def test_requires_tool_approval_for_vault_read_search_when_tainted() -> None:
    cfg = SplitchConfig().router
    cfg.approval_policy = "ask"

    for tool_name, args in (
        ("vault_read", {"path": "notes/a.md"}),
        ("vault_search", {"query": "architecture"}),
    ):
        # Clean turn -> no approval needed
        assert (
            requires_tool_approval(
                tool_name,
                args,
                is_external_mcp=False,
                conv_auto_approve=False,
                router_cfg=cfg,
                has_local_file_reads=False,
                turn_tainted=False,
            )
            is False
        )
        # Tainted turn -> approval required
        assert (
            requires_tool_approval(
                tool_name,
                args,
                is_external_mcp=False,
                conv_auto_approve=False,
                router_cfg=cfg,
                has_local_file_reads=False,
                turn_tainted=True,
            )
            is True
        )
        # Local file reads -> approval required
        assert (
            requires_tool_approval(
                tool_name,
                args,
                is_external_mcp=False,
                conv_auto_approve=False,
                router_cfg=cfg,
                has_local_file_reads=True,
                turn_tainted=False,
            )
            is True
        )
        # conv_auto_approve overrides tainted read approval
        assert (
            requires_tool_approval(
                tool_name,
                args,
                is_external_mcp=False,
                conv_auto_approve=True,
                router_cfg=cfg,
                has_local_file_reads=True,
                turn_tainted=True,
            )
            is False
        )

    # policy="full_auto" overrides tainted read approval
    cfg_full = SplitchConfig().router
    cfg_full.approval_policy = "full_auto"
    for tool_name in ("vault_read", "vault_search"):
        assert (
            requires_tool_approval(
                tool_name,
                {},
                is_external_mcp=False,
                conv_auto_approve=False,
                router_cfg=cfg_full,
                has_local_file_reads=True,
                turn_tainted=True,
            )
            is False
        )

    # Write tools remain approval-gated under ask policy
    assert (
        requires_tool_approval(
            "vault_write",
            {"path": "a.md", "content": "x"},
            is_external_mcp=False,
            conv_auto_approve=False,
            router_cfg=cfg,
        )
        is True
    )
    assert (
        requires_tool_approval(
            "vault_add_todo",
            {"path": "a.md", "item": "x"},
            is_external_mcp=False,
            conv_auto_approve=False,
            router_cfg=cfg,
        )
        is True
    )
