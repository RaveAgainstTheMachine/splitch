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
from backend.version import __version__ as VERSION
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
    (repo_dir / "src" / "chat.py").write_text(f"def route():\n    return 'v{VERSION}'\n", encoding="utf-8")
    subprocess.run(["git", "add", "src/chat.py"], cwd=repo_dir, check=True)
    (repo_dir / "README.md").write_text("# Splitch Demo v0.53.0\n", encoding="utf-8")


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
                content="Audit @backend/router/policy.py and design same-GPU multi-agent slot admission so 2–4 panes can share one GPU cleanly.",
                created_at=now - 60,
            )
        )
        store.add_message(
            ChatMessageRecord(
                id="m2",
                conversation_id=c1.id,
                role="assistant",
                reasoning="Checking check_node_eligibility() and ClusterState.acquire_gpu_slot() to verify whether loaded models skip extra VRAM reservation.",
                content=(
                    "Inspected `backend/router/policy.py` and `telemetry.py`. Same-model co-location already shares parallel slots (`-np`) with zero extra weight VRAM:\n\n"
                    "```python\n"
                    "if not model_loaded and not model_reserved and vram_total > 0:\n"
                    "    effective_free = max(0.0, vram_free - pending_other)\n"
                    "    if effective_free < max(guards.min_vram_free_mb, est_vram_mb):\n"
                    "        return f\"{node.node_id}_vram_low\"\n"
                    "```\n\n"
                    "- **Same loaded model (1–4 panes):** routes to the same GPU immediately.\n"
                    "- **Different model:** co-locates if `effective_free` fits, otherwise spills to `gpu-1`."
                ),
                tool_calls=[
                    {
                        "id": "tc1",
                        "type": "function",
                        "function": {
                            "name": "read_file",
                            "arguments": "{\"path\": \"backend/router/policy.py\", \"start_line\": 135, \"end_line\": 195}",
                        },
                    },
                    {
                        "id": "tc2",
                        "type": "function",
                        "function": {
                            "name": "grep_search",
                            "arguments": "{\"query\": \"acquire_gpu_slot\"}",
                        },
                    },
                ],
                meta={"node": "dual-rig", "model": "Qwen3-32B-Q4_K_M", "tps": 52.4},
                created_at=now - 45,
            )
        )
        store.add_message(
            ChatMessageRecord(
                id="m2_t1",
                conversation_id=c1.id,
                role="tool",
                tool_call_id="tc1",
                tool_name="read_file",
                content="def check_node_eligibility(node, target_model, ...): # 60 lines read",
                meta={"ok": True},
                created_at=now - 44,
            )
        )
        store.add_message(
            ChatMessageRecord(
                id="m2_t2",
                conversation_id=c1.id,
                role="tool",
                tool_call_id="tc2",
                tool_name="grep_search",
                content="backend/router/telemetry.py:135: def acquire_gpu_slot(...)",
                meta={"ok": True},
                created_at=now - 43,
            )
        )
        store.add_message(
            ChatMessageRecord(
                id="m2b",
                conversation_id=c1.id,
                role="user",
                content="Draft `implementation_plan.md` with the rollout checklist and pause for approval.",
                created_at=now - 25,
            )
        )
        store.add_message(
            ChatMessageRecord(
                id="m2c",
                conversation_id=c1.id,
                role="assistant",
                content="Saved `implementation_plan.md` (`v1`) and updated the step checklist. Click **Approve & Execute** in the Artifacts drawer to switch to Build Mode.",
                meta={"node": "dual-rig", "model": "Qwen3-32B-Q4_K_M", "tps": 54.1},
                created_at=now - 10,
            )
        )
        store.add_message(
            ChatMessageRecord(
                id="m3",
                conversation_id=c2.id,
                role="user",
                content="Run an adversarial pass on `/mcp/execute`, `NonceReplayCache`, and CORS boundaries.",
                created_at=now - 35,
            )
        )
        store.add_message(
            ChatMessageRecord(
                id="m4",
                conversation_id=c2.id,
                role="assistant",
                content=(
                    "| Surface | Hardening Applied | Status |\n"
                    "| --- | --- | --- |\n"
                    "| `/mcp/execute` | Signs `env` + blocks `LD_*`, `PATH`, `NODE_OPTIONS` | **Verified** |\n"
                    "| `NonceReplayCache` | Checks key before capacity; evicts oldest only | **Verified** |\n"
                    "| UI Sessions | Random `token_urlsafe(32)` + sliding 24h TTL | **Verified** |\n"
                    "| CORS | Explicit router origin(s); `:5173` dev-only | **Verified** |\n\n"
                    "All 26 tests in `tests/test_security.py` pass with zero replay or env-injection gaps."
                ),
                meta={"node": "mac", "model": "DeepSeek-R1-Distill-14B"},
                created_at=now - 20,
            )
        )
        store.add_message(
            ChatMessageRecord(
                id="m5",
                conversation_id=c2.id,
                role="user",
                content="Confirmed — what about container zombie PIDs in `test_run_command_process_group_kill_and_output_cap`?",
                created_at=now - 12,
            )
        )
        store.add_message(
            ChatMessageRecord(
                id="m6",
                conversation_id=c2.id,
                role="assistant",
                content="Patched to inspect `/proc/<pid>/status` and treat `State: Z` as terminated when running in minimal containers without an init reaper.",
                meta={"node": "mac", "model": "DeepSeek-R1-Distill-14B"},
                created_at=now - 5,
            )
        )
        store.update_conversation_steps(
            c1.id,
            [
                AgentStepItem(title="Inspect policy.py & slot admission", status="done"),
                AgentStepItem(title="Verify security boundaries & nonces", status="done"),
                AgentStepItem(title="Draft implementation_plan.md", status="done"),
                AgentStepItem(title="Await user approval to execute", status="in_progress"),
            ],
        )
        art = store.upsert_artifact(
            conversation_id=c1.id,
            slug="implementation_plan.md",
            title="Security Hardening Plan",
            kind="plan",
            content="# Rollout Plan (`v0.53.0`)\n\n- Enforce non-empty nonces in HMAC & Ed25519 verifiers\n- Sign `env` in `/mcp/execute` + block `LD_*`/`PATH`/`NODE_OPTIONS`\n- Evict oldest entry in `NonceReplayCache`\n",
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
                    params = (
                        {"format": "webp", "quality": 92}
                        if filename.endswith(".webp")
                        else {"format": "png"}
                    )
                    res = await cdp("Page.captureScreenshot", params)
                    data = base64.b64decode(res["data"])
                    out = SHOTS_DIR / filename
                    out.write_bytes(data)
                    print(f"Saved {out} ({len(data)} bytes)")

                await cdp("Page.enable")
                await cdp("Emulation.setEmulatedMedia", {"features": [{"name": "prefers-color-scheme", "value": "dark"}]})
                await cdp("Emulation.setDeviceMetricsOverride", {"width": 1440, "height": 900, "deviceScaleFactor": 1, "mobile": False})
                await cdp("Page.navigate", {"url": f"http://127.0.0.1:{port}/"})
                await wait_until("Boolean(document.querySelector('button[aria-label=\"Chat layout\"]'))")
                await eval_js(
                    "Array.from(document.querySelectorAll('.chat-conv-item'))"
                    ".find(el => (el.textContent || '').includes('Architecture & Plan'))?.click()"
                )
                await wait_until("Boolean(document.querySelector('button[aria-label=\"Toggle Artifacts Pane\"]'))")

                await wait_until("Boolean(document.querySelector('.status-pill--ok'))")
                # 1. chat-preview.png: Spacious 2-Pane Split (Architect + Reviewer, rich markdown, LIVE)
                await eval_js("document.querySelector('button[aria-label=\"Chat layout\"]').click()")
                await wait_until("Boolean(document.querySelector('[aria-label=\"Chat layout menu\"]'))")
                await eval_js(
                    "Array.from(document.querySelectorAll('[aria-label=\"Chat layout menu\"] button'))"
                    ".find(b => (b.textContent || '').includes('Split')).click()"
                )
                await wait_until("Boolean(document.querySelector('.chat-multi-split .chat-pane-card'))")
                await asyncio.sleep(0.3)
                await snap("chat-preview.png")

                # 2. workspace-git.png: Single pane + Workspace Explorer -> Changes + Graph + ArtifactPane
                await eval_js("document.querySelector('button[aria-label=\"Chat layout\"]').click()")
                await wait_until("Boolean(document.querySelector('[aria-label=\"Chat layout menu\"]'))")
                await eval_js(
                    "Array.from(document.querySelectorAll('[aria-label=\"Chat layout menu\"] button'))"
                    ".find(b => (b.textContent || '').includes('Single')).click()"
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

                # 4. settings.png: Settings -> Connect Clients
                await eval_js(
                    "Array.from(document.querySelectorAll('.settings-nav__item'))"
                    ".find(b => (b.textContent || '').includes('Connect Clients'))?.click()"
                )
                await asyncio.sleep(0.25)
                await snap("settings.png")

                # 5. settings-routing.png: Settings -> Routing & Guards
                await eval_js(
                    "Array.from(document.querySelectorAll('.settings-nav__item'))"
                    ".find(b => (b.textContent || '').includes('Routing & Guards'))?.click()"
                )
                await asyncio.sleep(0.25)
                await snap("settings-routing.png")

                # 6. appearance.png: Settings -> Appearance
                await eval_js(
                    "Array.from(document.querySelectorAll('.settings-nav__item'))"
                    ".find(b => (b.textContent || '').includes('Appearance'))?.click()"
                )
                await asyncio.sleep(0.25)
                await snap("appearance.png")

                # Close Settings modal before capturing main rail tabs
                await eval_js("document.querySelector('dialog.settings-dialog .settings-modal__header button')?.click()")
                await wait_until("!document.querySelector('dialog.settings-dialog[open]')")

                async def select_rail_tab(label: str) -> None:
                    await eval_js(
                        "Array.from(document.querySelectorAll('[role=\"tab\"]'))"
                        f".find(b => (b.getAttribute('aria-label') || b.textContent || '').includes({label!r}))?.click()"
                    )

                # 7. overview.webp: Cluster Overview
                await select_rail_tab("Overview")
                await wait_until("Boolean(document.querySelector('.node-card'))")
                await asyncio.sleep(0.3)
                await snap("overview.webp")

                # 8. media-studio.png: Media Studio
                await select_rail_tab("Media Studio")
                await wait_until("Boolean(document.querySelector('.media-engine-manager, .media-studio'))")
                await asyncio.sleep(0.3)
                await snap("media-studio.png")

                # 9. models.png: Models & Aliases
                await select_rail_tab("Models & Aliases")
                await wait_until("Boolean(document.querySelector('.aliases-table, .models-tab'))")
                await asyncio.sleep(0.35)
                await snap("models.png")

                # 10. mcp-servers.png: MCP Servers
                await select_rail_tab("MCP Servers")
                await wait_until("Boolean(document.querySelector('.mcp-panel, .mcp-table, main'))")
                await asyncio.sleep(0.3)
                await snap("mcp-servers.png")

                # 11. skills.png: Skills Library
                await select_rail_tab("Skills Library")
                await wait_until("Boolean(document.querySelector('.skills-panel, .skills-table, main'))")
                await asyncio.sleep(0.3)
                await snap("skills.png")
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
