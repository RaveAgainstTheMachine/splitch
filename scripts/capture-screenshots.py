#!/usr/bin/env python3
"""Deterministic Headless Chromium screenshot generator for Splitch documentation."""

from __future__ import annotations

import asyncio
import base64
import os
import subprocess
import tempfile
import time
from pathlib import Path

import httpx
import uvicorn
import websockets

from fastapi import WebSocket, WebSocketDisconnect
from backend.agent.workspace_git import (
    get_git_commit_detail,
    get_git_graph,
    get_git_status,
    list_workspace_tree,
)
from backend.shared.models import AgentStepItem, ChatMessageRecord, ConversationCreate
from tests.test_ui_e2e import CHROMIUM_BIN, DIST_DIR, _build_test_spa_app, _free_port

REPO_ROOT = Path(__file__).resolve().parents[1]
SHOTS_DIR = REPO_ROOT / "docs" / "assets" / "screenshots"


def _seed_sample_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "dev@splitch.local"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Splitch Dev"], cwd=repo_dir, check=True)

    (repo_dir / "README.md").write_text("# Splitch Demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "docs: initial README"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "branch", "-M", "main"], cwd=repo_dir, check=True)

    subprocess.run(["git", "checkout", "-b", "feat/multi-pane"], cwd=repo_dir, check=True, capture_output=True)
    (repo_dir / "src").mkdir()
    (repo_dir / "src" / "chat.py").write_text("def route():\n    return True\n", encoding="utf-8")
    subprocess.run(["git", "add", "src/chat.py"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "feat: add multi-pane chat & same-GPU fit"], cwd=repo_dir, check=True, capture_output=True)

    subprocess.run(["git", "checkout", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "merge", "--no-ff", "feat/multi-pane", "-m", "merge: feat/multi-pane into main"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "checkout", "-b", "dev"], cwd=repo_dir, check=True, capture_output=True)
    (repo_dir / "src" / "security.py").write_text("NONCE_REQUIRED = True\n", encoding="utf-8")
    subprocess.run(["git", "add", "src/security.py"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "security: fail-closed nonces & MCP env signing"], cwd=repo_dir, check=True, capture_output=True)

    # Create 1 staged + 1 unstaged file for Source Control panel
    (repo_dir / "src" / "chat.py").write_text("def route():\n    return 'v0.37.4'\n", encoding="utf-8")
    subprocess.run(["git", "add", "src/chat.py"], cwd=repo_dir, check=True)
    (repo_dir / "README.md").write_text("# Splitch Demo v0.37.4\n", encoding="utf-8")


async def capture_all() -> None:
    if not CHROMIUM_BIN:
        raise RuntimeError("No Chromium/Chrome binary found on PATH")
    if not (DIST_DIR / "index.html").exists():
        raise RuntimeError("dashboard/dist/index.html missing; run npm run build first")

    SHOTS_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="splitch-shots-") as tmp_str:
        tmp_path = Path(tmp_str)
        repo_dir = tmp_path / "workspace"
        _seed_sample_git_repo(repo_dir)

        app, _ = _build_test_spa_app(tmp_path)
        app.state.cluster.nodes["dual-rig"].telemetry.tools_enabled = True
        app.state.cluster.nodes["dual-rig"].telemetry.workspace_root = str(repo_dir)

        @app.get("/api/nodes/{node_id}/workspace/tree")
        async def shot_ws_tree(node_id: str, subpath: str = "", dir_path: str = ""):
            _ = node_id
            return list_workspace_tree(str(repo_dir), subpath, dir_path)

        @app.get("/api/nodes/{node_id}/git/status")
        async def shot_git_status(node_id: str, subpath: str = ""):
            _ = node_id
            return get_git_status(str(repo_dir), subpath)

        @app.get("/api/nodes/{node_id}/git/graph")
        async def shot_git_graph(node_id: str, subpath: str = "", limit: int = 40):
            _ = node_id
            return get_git_graph(str(repo_dir), subpath, limit)

        @app.get("/api/nodes/{node_id}/git/commit")
        async def shot_git_commit(node_id: str, subpath: str = "", hash: str = ""):
            _ = node_id
            return get_git_commit_detail(str(repo_dir), subpath, hash)

        @app.websocket("/ws/status")
        async def shot_ws_status(websocket: WebSocket) -> None:
            await websocket.accept()
            await websocket.send_json(app.state.cluster.build_snapshot().model_dump(mode="json"))
            try:
                while True:
                    await websocket.receive_text()
            except WebSocketDisconnect:
                pass

        # Seed realistic conversations, messages, steps, and plan artifact
        store = app.state.chat_store
        c2 = store.create_conversation(
            ConversationCreate(
                title="Security Review",
                exec_node="dual-rig",
                tools_enabled=True,
                system_prompt="[Role: Reviewer] Perform adversarial review for correctness, security, concurrency hazards, edge cases, and missing tests.",
            )
        )
        c1 = store.create_conversation(
            ConversationCreate(
                title="Architecture & Plan",
                exec_node="dual-rig",
                tools_enabled=True,
                agent_mode="plan",
                system_prompt="[Role: Architect] Focus on system architecture, cross-boundary schemas, trade-offs, and concise implementation plans before edits.",
            )
        )
        now = time.time()
        store.add_message(
            ChatMessageRecord(
                id="m1",
                conversation_id=c1.id,
                role="user",
                content="Review @src/security.py and draft a rollout checklist in Plan Mode.",
                created_at=now - 20,
            )
        )
        store.add_message(
            ChatMessageRecord(
                id="m2",
                conversation_id=c1.id,
                role="assistant",
                content="Audited `src/security.py` read-only and drafted `implementation_plan.md` for approval:\n\n- Fail-closed approval nonces\n- Signed `/mcp/execute` `env` + loader denylist\n- Same-GPU slot admission across panes",
                meta={"node": "dual-rig", "model": "Qwen3-32B-Q4_K_M", "tps": 48.2},
                created_at=now - 10,
            )
        )
        store.add_message(
            ChatMessageRecord(
                id="m3",
                conversation_id=c2.id,
                role="user",
                content="Verify replay cache eviction & CORS boundaries.",
                created_at=now - 15,
            )
        )
        store.add_message(
            ChatMessageRecord(
                id="m4",
                conversation_id=c2.id,
                role="assistant",
                content="Verified `NonceReplayCache` evicts oldest entry only at 2048 cap and CORS restricts credentials to explicit router origins.",
                meta={"node": "mac", "model": "DeepSeek-R1-Distill-14B"},
                created_at=now - 5,
            )
        )
        store.update_conversation_steps(
            c1.id,
            [
                AgentStepItem(title="Audit security.py & mcp_stdio.py", status="done"),
                AgentStepItem(title="Draft rollout plan artifact", status="done"),
                AgentStepItem(title="Await user approval to execute", status="in_progress"),
            ],
        )
        art = store.upsert_artifact(
            conversation_id=c1.id,
            slug="implementation_plan.md",
            title="Security Hardening Plan",
            kind="plan",
            content="# Rollout Plan (`v0.37.4`)\n\n- Enforce non-empty nonces in HMAC & Ed25519 verifiers\n- Sign `env` in `/mcp/execute` + block `LD_*`/`PATH`/`NODE_OPTIONS`\n- Evict oldest entry in `NonceReplayCache`\n",
            summary="Plan ready for approval",
        )
        store.set_artifact_status(c1.id, art.id, "awaiting_approval")

        port = _free_port()
        cdp_port = _free_port()
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
        srv_task = asyncio.create_task(server.serve())

        async with httpx.AsyncClient(timeout=3.0) as client:
            for _ in range(40):
                try:
                    if (await client.get(f"http://127.0.0.1:{port}/api/status")).status_code == 200:
                        break
                except httpx.HTTPError:
                    await asyncio.sleep(0.1)

        chrome_env = dict(os.environ)
        chrome_env["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=/dev/null"
        chrome = await asyncio.create_subprocess_exec(
            str(CHROMIUM_BIN),
            "--headless=new",
            "--no-sandbox",
            "--disable-gpu",
            "--disable-dev-shm-usage",
            "--no-first-run",
            "--mute-audio",
            "--remote-allow-origins=*",
            f"--remote-debugging-port={cdp_port}",
            f"--user-data-dir={tmp_path / 'chrome'}",
            "--window-size=1440,900",
            "about:blank",
            env=chrome_env,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )

        try:
            ws_url = ""
            async with httpx.AsyncClient(timeout=3.0) as client:
                for _ in range(100):
                    try:
                        r = await client.get(f"http://127.0.0.1:{cdp_port}/json")
                        if r.status_code == 200:
                            page = next((t for t in r.json() if t.get("type") == "page"), None)
                            if page and page.get("webSocketDebuggerUrl"):
                                ws_url = str(page["webSocketDebuggerUrl"])
                                break
                    except httpx.HTTPError:
                        pass
                    await asyncio.sleep(0.15)

            async with websockets.connect(ws_url, max_size=16 * 1024 * 1024) as ws:
                msg_id = 0

                async def cdp(method: str, params: dict | None = None) -> dict:
                    nonlocal msg_id
                    msg_id += 1
                    cid = msg_id
                    import json

                    await ws.send(json.dumps({"id": cid, "method": method, "params": params or {}}))
                    while True:
                        raw = await ws.recv()
                        msg = json.loads(raw)
                        if msg.get("id") == cid:
                            return msg.get("result") or {}

                async def eval_js(expr: str):
                    res = await cdp(
                        "Runtime.evaluate",
                        {"expression": expr, "returnByValue": True, "awaitPromise": True},
                    )
                    return (res.get("result") or {}).get("value")

                async def wait_until(expr: str, timeout_s: float = 8.0):
                    deadline = time.monotonic() + timeout_s
                    while time.monotonic() < deadline:
                        if await eval_js(expr):
                            return
                        await asyncio.sleep(0.1)
                    raise AssertionError(f"Timed out waiting for: {expr}")

                async def snap(filename: str) -> None:
                    res = await cdp("Page.captureScreenshot", {"format": "png"})
                    data = base64.b64decode(res["data"])
                    out = SHOTS_DIR / filename
                    out.write_bytes(data)
                    print(f"Saved {out} ({len(data)} bytes)")

                await cdp("Page.enable")
                await cdp("Emulation.setDeviceMetricsOverride", {"width": 1440, "height": 900, "deviceScaleFactor": 1, "mobile": False})
                await cdp("Page.navigate", {"url": f"http://127.0.0.1:{port}/"})
                await wait_until("Boolean(document.querySelector('.chat-layout-group'))")
                await eval_js(
                    "Array.from(document.querySelectorAll('.chat-conv-item'))"
                    ".find(el => (el.textContent || '').includes('Architecture & Plan'))?.click()"
                )
                await wait_until("Boolean(document.querySelector('button[aria-label=\"Toggle Artifacts Pane\"]'))")

                await wait_until("Boolean(document.querySelector('.status-pill--ok'))")
                # 1. chat-preview.png: Spacious 2-Pane Split (Architect + Reviewer, rich markdown, LIVE)
                await eval_js(
                    "Array.from(document.querySelectorAll('.chat-layout-group button'))"
                    ".find(b => (b.textContent || '').trim() === 'Split').click()"
                )
                await wait_until("Boolean(document.querySelector('.chat-multi-split .chat-pane-card'))")
                await asyncio.sleep(0.3)
                await snap("chat-preview.png")

                # 2. workspace-git.png: Single pane + Workspace Explorer -> Changes + Graph + ArtifactPane
                await eval_js(
                    "Array.from(document.querySelectorAll('.chat-layout-group button'))"
                    ".find(b => (b.textContent || '').trim() === 'Single').click()"
                )
                await eval_js("document.querySelector('button[aria-label=\"Expand chat sidebar\"]')?.click()")
                await eval_js(
                    "Array.from(document.querySelectorAll('aside[aria-label=\"Workspace & Conversations\"] button[role=\"tab\"]'))"
                    ".find(b => (b.textContent || '').includes('Changes'))?.click()"
                )
                await eval_js("document.querySelector('button[aria-label=\"Toggle Artifacts Pane\"]')?.click()")
                await wait_until("Boolean(document.querySelector('.ws-panel'))")
                await wait_until("document.querySelectorAll('.ws-git-graph__row').length >= 3")
                await wait_until("Boolean(document.querySelector('.artifact-approval-bar'))")
                await asyncio.sleep(0.25)
                await snap("workspace-git.png")

                # 3. settings-agent.png: Settings -> Agent & Chat (Long-Term Memory)
                await eval_js("document.querySelector('.endpoint-pill--btn')?.click()")
                await wait_until("Boolean(document.querySelector('dialog.settings-dialog[open]'))")
                await eval_js(
                    "Array.from(document.querySelectorAll('.settings-nav__item'))"
                    ".find(b => (b.textContent || '').includes('Agent & Chat'))?.click()"
                )
                await wait_until(
                    "(document.querySelector('dialog.settings-dialog')?.textContent || '').includes('Memory Extract Model Alias')"
                )
                await asyncio.sleep(0.25)
                await snap("settings-agent.png")
        finally:
            chrome.terminate()
            try:
                await asyncio.wait_for(chrome.wait(), timeout=3.0)
            except TimeoutError:
                chrome.kill()
            server.should_exit = True
            await asyncio.gather(srv_task, return_exceptions=True)
            await app.state.cluster._proxy_client.aclose()


if __name__ == "__main__":
    asyncio.run(capture_all())
