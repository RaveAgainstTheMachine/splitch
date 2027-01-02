"""Real headless-Chromium UI end-to-end tests for ConfirmDialog, Trash, Bulk Delete & Pinning."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
import time
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
import uvicorn
import websockets
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from backend.router.chat_api import build_chat_router
from backend.router.config import SplitchConfig
from backend.router.mcp_api import build_mcp_router
from backend.router.models_api import build_models_router
from backend.router.provision_api import JoinTokenManager, build_provision_router
from backend.router.settings_api import build_settings_router
from backend.router.skills_api import build_skills_router
from backend.router.telemetry import ClusterState
from backend.shared.models import EngineRuntimeConfig, GpuDevice, NodeStatus, NodeTelemetry

REPO_ROOT = Path(__file__).resolve().parents[1]
DIST_DIR = REPO_ROOT / "dashboard" / "dist"
CHROMIUM_BIN = (
    shutil.which("chromium") or shutil.which("chromium-browser") or shutil.which("google-chrome")
)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _build_test_spa_app(tmp_path: Path) -> tuple[FastAPI, dict]:
    data_dir = tmp_path / "data"
    skills_dir = tmp_path / "skills"
    mcp_dir = tmp_path / "mcp"
    data_dir.mkdir(parents=True, exist_ok=True)
    skills_dir.mkdir(parents=True, exist_ok=True)
    mcp_dir.mkdir(parents=True, exist_ok=True)

    cluster = ClusterState(SplitchConfig(), data_dir=data_dir)
    cluster.nodes["dual-rig"] = NodeStatus(
        node_id="dual-rig",
        display_name="Dual GPU Rig",
        role="gpu",
        yield_on_gaming=True,
        yield_gpu_indices=[1],
        agent_url="http://127.0.0.1:8090",
        engine_url="http://127.0.0.1:8081",
        online=True,
        telemetry=NodeTelemetry(
            node_id="dual-rig",
            role="gpu",
            platform="linux",
            timestamp=time.time(),
            gpu_name="RTX 4090 + RX 7900 XTX",
            vram_total_mb=49140.0,
            vram_used_mb=18000.0,
            vram_free_mb=31140.0,
            gpus=[
                GpuDevice(
                    index=0,
                    vendor="nvidia",
                    name="NVIDIA GeForce RTX 4090",
                    vram_total_mb=24564.0,
                    vram_used_mb=8000.0,
                    vram_free_mb=16564.0,
                    util_percent=22.0,
                    temp_c=48.0,
                ),
                GpuDevice(
                    index=1,
                    vendor="amd",
                    name="AMD Radeon RX 7900 XTX",
                    vram_total_mb=24576.0,
                    vram_used_mb=10000.0,
                    vram_free_mb=14576.0,
                    util_percent=12.0,
                    temp_c=44.0,
                ),
            ],
            gpu_count=2,
            gpu_vendors=["amd", "nvidia"],
            recommended_backend="vulkan",
            models=[
                {"id": "qwen3-coder-27b", "status": "loaded"},
                {"id": "fast-9b", "status": "loaded"},
            ],
            engine="llama-server",
            engine_healthy=True,
        ),
    )
    app = FastAPI()
    jtm = JoinTokenManager()

    model_files: list[dict] = [
        {
            "filename": "Qwen3.8-Flash-Next-UD-Q3_K_XL-00001-of-00004.gguf",
            "path": "/tmp/models/Qwen3.8-Flash-Next-UD-Q3_K_XL-00001-of-00004.gguf",
            "size_gb": 22.5,
            "managed": True,
            "format": "gguf",
            "shard_count": 4,
            "shards_present": 2,
            "incomplete_shards": True,
            "shard_files": [
                "Qwen3.8-Flash-Next-UD-Q3_K_XL-00001-of-00004.gguf",
                "Qwen3.8-Flash-Next-UD-Q3_K_XL-00003-of-00004.gguf",
            ],
            "capabilities": ["moe"],
        },
        {
            "filename": "Qwen2.5-VL-7B-Q4_K_M.gguf",
            "path": "/tmp/models/Qwen2.5-VL-7B-Q4_K_M.gguf",
            "size_gb": 4.8,
            "managed": True,
            "format": "gguf",
            "shard_count": 1,
            "shards_present": 1,
            "incomplete_shards": False,
            "shard_files": ["Qwen2.5-VL-7B-Q4_K_M.gguf"],
            "capabilities": ["vision"],
        },
        {
            "filename": "mmproj-BF16.gguf",
            "path": "/tmp/models/Qwen2.5-VL-7B-Q4_K_M/mmproj-BF16.gguf",
            "size_gb": 0.9,
            "managed": True,
            "format": "gguf",
            "shard_count": 1,
            "shards_present": 1,
            "incomplete_shards": False,
            "shard_files": ["mmproj-BF16.gguf"],
            "capabilities": ["component"],
            "is_component": True,
            "model_kind": "component",
        },
    ]

    @app.get("/api/models/inventory")
    async def models_inventory():
        return [
            {
                "node_id": "dual-rig",
                "storage_path": "/tmp/models",
                "files": list(model_files),
                "downloads": [],
            }
        ]

    @app.post("/api/models/{node_id}/bulk-delete")
    async def models_bulk_delete(node_id: str, payload: dict):
        names = set(payload.get("filenames") or [])
        deleted = [f["filename"] for f in model_files if f["filename"] in names]
        model_files[:] = [f for f in model_files if f["filename"] not in names]
        return {"ok": True, "deleted": deleted, "errors": {}}

    @app.post("/api/security/audit")
    async def security_audit_post(payload: dict | None = None):
        from backend.router.security_audit import run_security_audit

        include_cve = bool(payload.get("include_cve", True)) if isinstance(payload, dict) else True
        return await run_security_audit(
            data_dir=data_dir,
            skills_dir=skills_dir,
            include_cve=include_cve,
            repo_root=tmp_path,
        )

    from backend.router.chat_store import ChatStore
    from backend.router.memory_api import build_memory_router
    from backend.router.memory_store import MemoryStore

    mem_store = MemoryStore(data_dir / "chats.db")
    app.state.mem_store = mem_store
    app.state.cluster = cluster
    cluster._proxy_client = httpx.AsyncClient()
    chat_router = build_chat_router(cluster, data_dir, skills_dir, memory_store=mem_store)
    app.state.chat_store = ChatStore(data_dir / "chats.db")
    app.state.swarm_mgr = chat_router.swarm_mgr  # type: ignore[attr-defined]
    app.include_router(chat_router)
    from backend.router.memory_distiller import MemoryDistillScheduler
    from backend.router.schedule_api import build_schedule_router
    from backend.router.schedule_runner import ScheduleRunner
    from backend.router.schedule_store import ScheduleStore

    sched_store = ScheduleStore(data_dir / "chats.db")
    sched_runner = ScheduleRunner(
        cluster=cluster,
        chat_store=app.state.chat_store,
        schedule_store=sched_store,
        mem_store=mem_store,
        swarm_mgr=chat_router.swarm_mgr,  # type: ignore[attr-defined]
        distill_scheduler=MemoryDistillScheduler(),
        media_service=None,
        data_dir=data_dir,
        skills_dir=skills_dir,
        scopes_file=data_dir / "workspace_scopes.json",
    )
    app.state.schedule_store = sched_store
    app.include_router(build_schedule_router(sched_store, sched_runner, cluster))
    app.include_router(build_memory_router(data_dir, store=mem_store, cluster=cluster))
    app.include_router(build_models_router(cluster, data_dir))
    app.include_router(build_skills_router(cluster, skills_dir))
    app.include_router(build_mcp_router(cluster, data_dir, mcp_dir))
    app.include_router(build_settings_router(cluster, data_dir, api_key_getter=lambda: ""))
    app.include_router(build_provision_router(cluster, jtm, api_key_getter=lambda: ""))
    from backend.router.bench_api import build_bench_router

    app.include_router(
        build_bench_router(
            app_getter=lambda: app,
            cluster=cluster,
            data_dir=data_dir,
            api_key_getter=lambda: "",
            internal_auth_headers_getter=dict,
        )
    )

    @app.get("/api/auth/status")
    async def auth_status():
        return {
            "auth_required": False,
            "authenticated": True,
            "key_source": "auto_generated",
            "can_rotate": True,
            "agent_public_key": cluster.router_public_key_compact,
        }

    @app.post("/api/auth/rotate-key")
    async def auth_rotate_key():
        from backend.router.auth import rotate_router_api_key

        raw_key, _ = rotate_router_api_key(data_dir)
        return {"api_key": raw_key, "rotated_at": time.time(), "revoked_sessions": 0}

    @app.post("/api/auth/rotate-agent-keys")
    async def auth_rotate_agent_keys():
        from backend.shared.secrets import generate_ed25519_keypair

        _, pub = generate_ed25519_keypair(
            data_dir / "router_ed25519.pem", data_dir / "router_ed25519.pub", force=True
        )
        cluster.router_public_key_compact = pub
        return {"public_key": pub, "rotated_at": time.time()}

    @app.get("/v1/models")
    async def list_v1_models():
        return {"object": "list", "data": [{"id": "auto", "object": "model"}]}

    @app.get("/api/status")
    async def status():
        return cluster.build_snapshot()

    @app.websocket("/ws/swarm/{run_id}")
    async def ws_swarm(websocket: WebSocket, run_id: str) -> None:
        await websocket.accept()
        sm = app.state.swarm_mgr
        sm.register_ws(run_id, websocket)
        try:
            await websocket.send_json(await sm.build_ws_snapshot(run_id))
            while True:
                await websocket.receive_text()
        except WebSocketDisconnect:
            pass
        finally:
            sm.unregister_ws(run_id, websocket)

    wt_state: dict[str, bool] = {"merged": False}

    @app.get("/workspace/worktree/diff")
    async def mock_wt_diff(subpath: str = "", agent_id: str = ""):
        return {
            "ok": True,
            "agent_id": agent_id,
            "worktree_subpath": f".splitch-worktrees/{agent_id}",
            "branch": f"splitch/swarm-e2e-{agent_id}",
            "files": [] if wt_state["merged"] else [{"path": "app.py", "status": "M", "additions": 2, "deletions": 1}],
            "diff": "" if wt_state["merged"] else "+print('e2e')",
        }

    @app.post("/workspace/worktree/merge")
    async def mock_wt_merge(req: dict):
        wt_state["merged"] = True
        return {"ok": True, "agent_id": req.get("agent_id", ""), "detail": "Merged"}

    @app.delete("/workspace/worktree/{agent_id}")
    async def mock_wt_delete(agent_id: str, subpath: str = ""):
        wt_state["merged"] = True
        return {"ok": True, "agent_id": agent_id, "detail": "Removed"}

    media_state: dict = {
        "jev_running": True,
        "jev_healthy": False,
        "engine_queries": [],
    }

    @app.get("/api/system/engine")
    async def system_engine(check_remote: bool = False, channel: str | None = None):
        media_state["engine_queries"].append(
            {"check_remote": check_remote, "channel": channel}
        )
        eff_ch = "latest" if channel == "latest" else "tested"
        return {
            "platform": "Linux",
            "arch": "x86_64",
            "recommended_backend": "vulkan",
            "cuda_version": None,
            "gpu_vendors": ["amd", "nvidia"],
            "detected_gpus": [],
            "installed": [],
            "managed_meta": {},
            "latest_llama_tag": "b13581",
            "matched_asset": None,
            "matched_cudart_asset": None,
            "channel": eff_ch,
            "update_available": False,
            "runtime_update_available": False,
            "components": [],
            "error": None,
        }

    @app.get("/api/media/backends")
    async def media_backends():
        return [
            {
                "node_id": "dual-rig",
                "display_name": "Dual GPU Rig",
                "role": "gpu",
                "online": True,
                "media_engine": "none",
                "media_healthy": False,
                "media_url": "",
                "media_models": [],
                "sd_installed": False,
            }
        ]

    @app.get("/api/media/jobs")
    async def media_jobs():
        return []

    @app.get("/api/media/nodes/{node_id}/engine")
    async def media_node_engine(node_id: str):
        return {
            "node_id": node_id,
            "media_engine": "none",
            "media_healthy": False,
            "media_url": "",
            "sd_installed": False,
            "sd_binary_path": "",
            "sd_version": "",
            "sd_backend": "",
            "sd_managed_running": False,
            "sd_running_model": "",
            "sd_error": None,
            "install_in_progress": False,
            "install_step": "",
            "local_media_models": [],
            "active_downloads": [],
        }

    @app.get("/api/media/jeveration/status")
    async def media_jeveration_status():
        return [
            {
                "node_id": "dual-rig",
                "installed": True,
                "weights_ready": True,
                "cuda_available": True,
                "running": media_state["jev_running"],
                "healthy": media_state["jev_healthy"],
                "port": 8084,
                "vram_mb": 12000.0 if media_state["jev_healthy"] else 0.0,
                "install_in_progress": False,
                "install_step": "",
                "weights_downloading": False,
                "active_downloads": [],
                "error": None,
            }
        ]

    default_kv_dir = tmp_path / "models" / ".splitch_kv_cache"
    default_kv_dir.mkdir(parents=True, exist_ok=True)
    e2e_engine_cfg: dict[str, EngineRuntimeConfig] = {
        "dual-rig": EngineRuntimeConfig(
            supported=False,
            kv_paging_enabled=True,
            slot_save_path="",
        )
    }

    @app.get("/api/nodes/{node_id}/engine-config")
    async def get_node_engine_config(node_id: str):
        return e2e_engine_cfg.get(node_id, EngineRuntimeConfig(supported=False))

    @app.post("/api/nodes/{node_id}/engine-config")
    async def post_node_engine_config(node_id: str, cfg: EngineRuntimeConfig):
        raw_path = cfg.slot_save_path.strip()
        if "\x00" in raw_path:
            from fastapi import HTTPException

            raise HTTPException(status_code=400, detail="Invalid KV cache save path: contains null byte")
        target = Path(raw_path).expanduser() if raw_path else default_kv_dir
        target.mkdir(parents=True, exist_ok=True)
        updated = cfg.model_copy(update={"slot_save_path": str(target), "apply_restart": False, "supported": False})
        e2e_engine_cfg[node_id] = updated
        return updated

    @app.get("/api/nodes/{node_id}/storage/usage")
    async def get_node_storage_usage(node_id: str):
        return {
            "storage_path": str(tmp_path / "models"),
            "free_gb": 100.0,
            "models_gb": 12.0,
            "partial_gb": 0.0,
            "cache_gb": 0.0,
            "partial_count": 0,
            "cache_entries": 0,
        }

    @app.get("/api/kv/status")
    async def get_kv_status():
        cfg = e2e_engine_cfg["dual-rig"]
        active_dir = cfg.slot_save_path.strip() or str(default_kv_dir)
        return [
            {
                "node_id": "dual-rig",
                "enabled": True,
                "cache_dir": active_dir,
                "budget_bytes": 16 * 1024**3,
                "total_bytes": 0,
                "total_files": 0,
                "hits": 0,
                "saves": 0,
                "restores": 0,
                "last_save_ms": None,
                "last_restore_ms": None,
                "entries": [],
            }
        ]

    assets = DIST_DIR / "assets"
    if assets.exists():
        app.mount("/assets", StaticFiles(directory=str(assets)), name="assets")

    @app.get("/")
    async def index():
        return FileResponse(str(DIST_DIR / "index.html"))

    return app, media_state


@asynccontextmanager
async def _chromium_session(tmp_path: Path):
    port = _free_port()
    cdp_port = _free_port()
    app, media_state = _build_test_spa_app(tmp_path)

    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    srv_task = asyncio.create_task(server.serve())

    async with httpx.AsyncClient(
        timeout=5.0,
        limits=httpx.Limits(max_keepalive_connections=0),
    ) as client:
        for _ in range(40):
            try:
                r = await client.get(f"http://127.0.0.1:{port}/api/status")
                if r.status_code == 200:
                    break
            except httpx.HTTPError:
                await asyncio.sleep(0.1)

        for title in ("Alpha Chat", "Beta Chat", "Gamma Chat"):
            res = await client.post(
                f"http://127.0.0.1:{port}/api/chat/conversations",
                json={"title": title},
            )
            res.raise_for_status()
            await asyncio.sleep(0.02)

        chrome_profile = tmp_path / "chrome"
        chrome_log = tmp_path / "chrome.err.log"
        chrome_log_fh = chrome_log.open("wb")
        chrome_env = dict(os.environ)
        chrome_env["DBUS_SESSION_BUS_ADDRESS"] = "unix:path=/dev/null"
        chrome = await asyncio.create_subprocess_exec(
            str(CHROMIUM_BIN),
            "--headless=new",
            "--no-sandbox",
            "--disable-gpu",
            "--disable-dev-shm-usage",
            "--disable-background-networking",
            "--disable-sync",
            "--disable-default-apps",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-extensions",
            "--mute-audio",
            "--remote-allow-origins=*",
            f"--remote-debugging-port={cdp_port}",
            f"--user-data-dir={chrome_profile}",
            "--window-size=1280,900",
            "about:blank",
            env=chrome_env,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=chrome_log_fh,
        )

        try:
            ws_url = ""
            cdp_deadline = time.monotonic() + 45.0
            while time.monotonic() < cdp_deadline:
                if chrome.returncode is not None:
                    break
                try:
                    r = await client.get(f"http://127.0.0.1:{cdp_port}/json")
                    if r.status_code == 200:
                        targets = r.json()
                        page = next((t for t in targets if t.get("type") == "page"), None)
                        if page and page.get("webSocketDebuggerUrl"):
                            ws_url = str(page["webSocketDebuggerUrl"])
                            break
                        r_new = await client.put(f"http://127.0.0.1:{cdp_port}/json/new?about:blank")
                        if r_new.status_code == 200:
                            created = r_new.json()
                            if isinstance(created, dict) and created.get("webSocketDebuggerUrl"):
                                ws_url = str(created["webSocketDebuggerUrl"])
                                break
                except (httpx.HTTPError, ValueError):
                    pass
                await asyncio.sleep(0.2)
            if not ws_url:
                err_tail = chrome_log.read_text(encoding="utf-8", errors="replace")[-600:]
                raise AssertionError(
                    f"Chromium CDP failed to start (rc={chrome.returncode}): {err_tail}"
                )

            async with websockets.connect(ws_url, max_size=16 * 1024 * 1024) as ws:
                msg_id = 0

                async def cdp(method: str, params: dict | None = None) -> dict:
                    nonlocal msg_id
                    msg_id += 1
                    cid = msg_id
                    await ws.send(json.dumps({"id": cid, "method": method, "params": params or {}}))
                    while True:
                        data = json.loads(await ws.recv())
                        if data.get("id") == cid:
                            if "error" in data:
                                raise RuntimeError(f"CDP {method}: {data['error']}")
                            return data.get("result", {})

                async def eval_js(expr: str):
                    res = await cdp(
                        "Runtime.evaluate",
                        {"expression": expr, "returnByValue": True, "awaitPromise": True},
                    )
                    return res.get("result", {}).get("value")

                async def wait_until(expr: str, timeout_s: float = 5.0):
                    deadline = time.monotonic() + timeout_s
                    while time.monotonic() < deadline:
                        val = await eval_js(expr)
                        if val:
                            return val
                        await asyncio.sleep(0.1)
                    raise AssertionError(f"Timed out waiting for: {expr}")

                await cdp("Page.enable")
                await cdp("Page.navigate", {"url": f"http://127.0.0.1:{port}/"})
                await wait_until("document.querySelectorAll('.chat-conv-item').length === 3")
                yield port, client, cdp, eval_js, wait_until, app, media_state
        finally:
            chrome.terminate()
            try:
                await asyncio.wait_for(chrome.wait(), timeout=3.0)
            except TimeoutError:
                chrome.kill()
            chrome_log_fh.close()
            server.should_exit = True
            await asyncio.gather(srv_task, return_exceptions=True)
            await app.state.cluster._proxy_client.aclose()


@pytest.mark.skipif(
    not CHROMIUM_BIN or not (DIST_DIR / "index.html").exists(),
    reason="Headless Chromium or built dashboard/dist not present",
)
async def test_ui_confirm_delete_trash_bulk_and_pin_e2e(tmp_path: Path) -> None:
    async with _chromium_session(tmp_path) as (_port, _client, cdp, eval_js, wait_until, _app, _media_state):
        if True:
            if True:

                # 0. Clicking Cancel in ConfirmDialog must NOT delete
                await eval_js(
                    "document.querySelector('button[aria-label=\"Move Gamma Chat to trash\"]').click()"
                )
                await wait_until("Boolean(document.querySelector('dialog.confirm-dialog[open]'))")
                await eval_js(
                    "document.querySelector('dialog.confirm-dialog button[value=\"cancel\"]').click()"
                )
                await wait_until("!document.querySelector('dialog.confirm-dialog[open]')")
                await asyncio.sleep(0.15)
                assert await eval_js("document.querySelectorAll('.chat-conv-item').length") == 3

                # 1. Single delete via ConfirmDialog -> moves Gamma Chat to Trash (1)
                await eval_js(
                    "document.querySelector('button[aria-label=\"Move Gamma Chat to trash\"]').click()"
                )
                await wait_until("Boolean(document.querySelector('dialog.confirm-dialog[open]'))")
                await eval_js(
                    "document.querySelector('dialog.confirm-dialog[open] button[value=\"confirm\"]').click()"
                )
                await wait_until(
                    "document.querySelectorAll('.chat-conv-item').length === 2 && "
                    "Array.from(document.querySelectorAll('.chat-sidebar__tabs button'))"
                    ".some(b => b.textContent.includes('Trash (1)'))"
                )

                # 2. Switch to Trash tab and Restore Gamma Chat -> Chats (3), Trash (0)
                await eval_js(
                    "Array.from(document.querySelectorAll('.chat-sidebar__tabs button'))"
                    ".find(b => b.textContent.includes('Trash')).click()"
                )
                await wait_until(
                    "Boolean(document.querySelector('button[aria-label=\"Restore Gamma Chat\"]'))"
                )
                await eval_js(
                    "document.querySelector('button[aria-label=\"Restore Gamma Chat\"]').click()"
                )
                await wait_until(
                    "document.querySelectorAll('.chat-conv-item').length === 3 && "
                    "Array.from(document.querySelectorAll('.chat-sidebar__tabs button'))"
                    ".some(b => b.textContent.includes('Trash (0)'))"
                )

                # 3. Multi-select Bulk Delete 2 chats via ConfirmDialog -> Chats (1), Trash (2)
                await eval_js(
                    "Array.from(document.querySelectorAll('.chat-sidebar__head button'))"
                    ".find(b => b.textContent.includes('Select')).click()"
                )
                await wait_until(
                    "document.querySelectorAll('.chat-conv-fieldset input[type=\"checkbox\"]').length === 3"
                )
                await eval_js(
                    "const boxes = document.querySelectorAll('.chat-conv-fieldset input[type=\"checkbox\"]');"
                    "boxes[0].click(); boxes[1].click();"
                )
                await wait_until(
                    "Array.from(document.querySelectorAll('.chat-bulk-bar button'))"
                    ".some(b => b.textContent.includes('Delete (2)'))"
                )
                await eval_js(
                    "Array.from(document.querySelectorAll('.chat-bulk-bar button'))"
                    ".find(b => b.textContent.includes('Delete (2)')).click()"
                )
                await wait_until("Boolean(document.querySelector('dialog.confirm-dialog[open]'))")
                await eval_js(
                    "document.querySelector('dialog.confirm-dialog[open] button[value=\"confirm\"]').click()"
                )
                await wait_until(
                    "document.querySelectorAll('.chat-conv-item').length === 1 && "
                    "Array.from(document.querySelectorAll('.chat-sidebar__tabs button'))"
                    ".some(b => b.textContent.includes('Trash (2)'))"
                )

                # 4. Switch to Trash -> Empty Trash via ConfirmDialog -> Trash (0)
                await eval_js(
                    "Array.from(document.querySelectorAll('.chat-sidebar__tabs button'))"
                    ".find(b => b.textContent.includes('Trash')).click()"
                )
                await wait_until(
                    "Array.from(document.querySelectorAll('.chat-sidebar button'))"
                    ".some(b => b.textContent.includes('Empty Trash (2)'))"
                )
                await eval_js(
                    "Array.from(document.querySelectorAll('.chat-sidebar button'))"
                    ".find(b => b.textContent.includes('Empty Trash (2)')).click()"
                )
                await wait_until("Boolean(document.querySelector('dialog.confirm-dialog[open]'))")
                await eval_js(
                    "document.querySelector('dialog.confirm-dialog[open] button[value=\"confirm\"]').click()"
                )
                await wait_until(
                    "Array.from(document.querySelectorAll('.chat-sidebar__tabs button'))"
                    ".some(b => b.textContent.includes('Trash (0)'))"
                )

                # 5. Return to Chats & verify Pin button toggles aria-pressed="true"
                await eval_js(
                    "Array.from(document.querySelectorAll('.chat-sidebar__tabs button'))"
                    ".find(b => b.textContent.includes('Chats')).click()"
                )
                await wait_until("Boolean(document.querySelector('.chat-pin-btn'))")
                await eval_js("document.querySelector('.chat-pin-btn').click()")
                await wait_until(
                    "document.querySelector('.chat-pin-btn').getAttribute('aria-pressed') === 'true'"
                )

                # 5b. Verify slim topbar (<= 56px) + slim left icon rail (<= 56px, vertical tablist)
                topbar_ok = await eval_js(
                    "(() => {"
                    "  const tb = document.querySelector('.topbar');"
                    "  const rail = document.querySelector('.nav-rail');"
                    "  const tl = document.querySelector('.nav-rail [role=\"tablist\"][aria-orientation=\"vertical\"]');"
                    "  return Boolean(tb && rail && tl && rail.contains(tl) && "
                    "    tb.getBoundingClientRect().height <= 56 && rail.getBoundingClientRect().width <= 56);"
                    "})()"
                )
                assert topbar_ok is True

                # Verify left sidebar splitter visibility, drag resize, localStorage persistence, keyboard, & reset
                splitter_rect = await eval_js(
                    "(() => {"
                    "  const sp = document.querySelector('.chat-splitter--left');"
                    "  if (!sp) return null;"
                    "  const r = sp.getBoundingClientRect();"
                    "  return {"
                    "    x: r.left + r.width / 2,"
                    "    y: r.top + r.height / 2,"
                    "    w: r.width,"
                    "    h: r.height,"
                    "    valuenow: sp.getAttribute('aria-valuenow'),"
                    "    varWidth: document.querySelector('.chat-layout').style.getPropertyValue('--sidebar-width')"
                    "  };"
                    "})()"
                )
                assert splitter_rect is not None
                assert splitter_rect["w"] > 0 and splitter_rect["h"] > 0
                assert splitter_rect["valuenow"] == "210"
                assert splitter_rect["varWidth"] == "210px"

                # Drag splitter right by +84px using real browser mouse events
                sx, sy = splitter_rect["x"], splitter_rect["y"]
                await cdp(
                    "Input.dispatchMouseEvent",
                    {"type": "mouseMoved", "x": sx, "y": sy},
                )
                await cdp(
                    "Input.dispatchMouseEvent",
                    {"type": "mousePressed", "x": sx, "y": sy, "button": "left", "clickCount": 1},
                )
                await cdp(
                    "Input.dispatchMouseEvent",
                    {"type": "mouseMoved", "x": sx + 84, "y": sy, "button": "left"},
                )
                await cdp(
                    "Input.dispatchMouseEvent",
                    {
                        "type": "mouseReleased",
                        "x": sx + 84,
                        "y": sy,
                        "button": "left",
                        "clickCount": 1,
                    },
                )
                await wait_until(
                    "Number(document.querySelector('.chat-splitter--left')?.getAttribute('aria-valuenow')) > 290"
                )
                dragged_state = await eval_js(
                    "(() => ({"
                    "  valuenow: document.querySelector('.chat-splitter--left').getAttribute('aria-valuenow'),"
                    "  varWidth: document.querySelector('.chat-layout').style.getPropertyValue('--sidebar-width'),"
                    "  storage: localStorage.getItem('splitch_chat_sidebar_width'),"
                    "  sidebarW: Math.round(document.querySelector('.chat-sidebar').getBoundingClientRect().width)"
                    "}))()"
                )
                assert dragged_state["varWidth"] == f"{dragged_state['valuenow']}px"
                assert dragged_state["storage"] == dragged_state["valuenow"]
                assert dragged_state["sidebarW"] >= 290

                # Keyboard ArrowRight / ArrowLeft on focused splitter
                await eval_js("document.querySelector('.chat-splitter--left').focus()")
                await cdp(
                    "Input.dispatchKeyEvent",
                    {"type": "keyDown", "key": "ArrowRight", "code": "ArrowRight", "windowsVirtualKeyCode": 39},
                )
                expected_after_key = int(dragged_state["valuenow"]) + 24
                await wait_until(
                    f"Number(document.querySelector('.chat-splitter--left')?.getAttribute('aria-valuenow')) === {expected_after_key}"
                )
                assert (
                    await eval_js("localStorage.getItem('splitch_chat_sidebar_width')")
                    == str(expected_after_key)
                )

                # Double-click splitter to reset width back to 210
                new_rect = await eval_js(
                    "(() => {"
                    "  const r = document.querySelector('.chat-splitter--left').getBoundingClientRect();"
                    "  return { x: r.left + r.width / 2, y: r.top + r.height / 2 };"
                    "})()"
                )
                nx, ny = new_rect["x"], new_rect["y"]
                for count in (1, 2):
                    await cdp(
                        "Input.dispatchMouseEvent",
                        {"type": "mousePressed", "x": nx, "y": ny, "button": "left", "clickCount": count},
                    )
                    await cdp(
                        "Input.dispatchMouseEvent",
                        {"type": "mouseReleased", "x": nx, "y": ny, "button": "left", "clickCount": count},
                    )
                await wait_until(
                    "document.querySelector('.chat-splitter--left')?.getAttribute('aria-valuenow') === '210'"
                )
                assert (
                    await eval_js(
                        "document.querySelector('.chat-layout').style.getPropertyValue('--sidebar-width')"
                    )
                    == "210px"
                )
                assert await eval_js("localStorage.getItem('splitch_chat_sidebar_width')") == "210"

                # Collapse sidebar -> splitter hides; expand -> splitter returns
                await eval_js("document.querySelector('.chat-sidebar-toggle').click()")
                await wait_until(
                    "Math.round(document.querySelector('.chat-sidebar').getBoundingClientRect().width) === 0 && "
                    "document.querySelector('.chat-splitter--left') === null"
                )
                await eval_js("document.querySelector('.chat-sidebar-toggle').click()")
                await wait_until(
                    "Math.round(document.querySelector('.chat-sidebar').getBoundingClientRect().width) > 200 && "
                    "document.querySelector('.chat-splitter--left') !== null"
                )

                # 6. Overview tab -> verify Multi-GPU subgrid renders both NVIDIA + AMD devices
@pytest.mark.skipif(
    not CHROMIUM_BIN or not (DIST_DIR / "index.html").exists(),
    reason="Headless Chromium or built dashboard/dist not present",
)
async def test_ui_overview_settings_media_models_memory_e2e(tmp_path: Path) -> None:
    async with _chromium_session(tmp_path) as (port, client, cdp, eval_js, wait_until, app, media_state):
        if True:
            if True:
                # Verify expandable Why / Hide explainable scheduling trace panel on Overview
                from backend.shared.models.telemetry import TraceEntry

                app.state.cluster.traces.appendleft(
                    TraceEntry(
                        id="trace-e2e-1",
                        timestamp=time.time(),
                        endpoint="/v1/chat/completions",
                        requested_model="auto",
                        resolved_node="dual-rig",
                        resolved_model="qwen3-coder-27b",
                        status_code=200,
                        duration_ms=42.0,
                        attempts=2,
                        fallback_reason="retry_standby",
                        est_vram_mb=14200.0,
                        route_latency_ms=3.2,
                        skip_reasons={"standby-mac": "vram_low"},
                    )
                )
                await cdp("Page.reload")
                await wait_until("document.querySelectorAll('[role=\"tab\"]').length > 0")
                await eval_js(
                    "Array.from(document.querySelectorAll('[role=\"tab\"]'))"
                    ".find(t => t.textContent.includes('Overview')).click()"
                )
                await wait_until("document.querySelectorAll('.gpu-subrow').length === 2")
                gpu_text = await eval_js("document.querySelector('.gpu-sublist').textContent")
                assert "NVIDIA" in gpu_text and "AMD" in gpu_text

                await wait_until(
                    "Boolean(document.querySelector('button[aria-label=\"Explain routing decision for auto\"]'))"
                )
                await eval_js(
                    "document.querySelector('button[aria-label=\"Explain routing decision for auto\"]').click()"
                )
                await wait_until(
                    "(document.querySelector('.trace-explain-panel')?.textContent || '').includes('standby-mac: vram_low') && "
                    "(document.querySelector('.trace-explain-panel')?.textContent || '').includes('14200 MB') && "
                    "document.querySelector('button[aria-label=\"Explain routing decision for auto\"]')?.getAttribute('aria-expanded') === 'true'"
                )
                await eval_js(
                    "document.querySelector('button[aria-label=\"Explain routing decision for auto\"]').click()"
                )
                await wait_until(
                    "!document.querySelector('.trace-explain-panel') && "
                    "document.querySelector('button[aria-label=\"Explain routing decision for auto\"]')?.getAttribute('aria-expanded') === 'false'"
                )

                # 7. Clickable topbar endpoint pill opens Settings Modal on Connect Clients
                await eval_js("document.querySelector('.endpoint-pill--btn').click()")
                await wait_until("Boolean(document.querySelector('dialog.settings-dialog[open]'))")

                # Run live /v1/models protocol probe inside Settings -> Connect Clients
                await eval_js(
                    "Array.from(document.querySelectorAll('.settings-pane button'))"
                    ".find(b => b.textContent.includes('/v1/models')).click()"
                )
                await wait_until(
                    "(document.querySelector('.probe-list')?.textContent || '').includes('HTTP 200')"
                )

                # Switch to Nodes & Runtimes -> Join Token One-Liner -> mint token
                await eval_js(
                    "Array.from(document.querySelectorAll('.settings-nav__item'))"
                    ".find(b => b.textContent.includes('Nodes & Runtimes')).click()"
                )
                await wait_until(
                    "Array.from(document.querySelectorAll('.settings-pane button'))"
                    ".some(b => b.textContent.includes('Join Token'))"
                )
                await eval_js(
                    "Array.from(document.querySelectorAll('.settings-pane button'))"
                    ".find(b => b.textContent.includes('Join Token')).click()"
                )
                await eval_js(
                    "Array.from(document.querySelectorAll('.settings-pane button'))"
                    ".find(b => b.textContent.includes('Generate Join Command')).click()"
                )
                await wait_until(
                    "(document.querySelector('.settings-pane')?.textContent || '').includes('--join-token spj_')"
                )

                # 8. Switch to Benchmarks tab in Settings and verify interactive harness renders
                await eval_js(
                    "Array.from(document.querySelectorAll('.settings-nav__item'))"
                    ".find(b => b.textContent.includes('Benchmarks')).click()"
                )
                await wait_until(
                    "(document.querySelector('.settings-pane')?.textContent || '').includes('Cluster & Model Benchmark Harness')"
                )

                # 9. Switch to Appearance tab -> select Amber (#f59e0b) -> verify <link rel="icon"> updates dynamically
                await eval_js(
                    "Array.from(document.querySelectorAll('.settings-nav__item'))"
                    ".find(b => b.textContent.includes('Appearance')).click()"
                )
                await wait_until("document.querySelectorAll('.theme-swatch').length >= 6")
                await eval_js(
                    "Array.from(document.querySelectorAll('.theme-swatch'))"
                    ".find(b => b.textContent.includes('Amber')).click()"
                )
                await wait_until(
                    "(document.querySelector('link[rel=\"icon\"]')?.getAttribute('href') || '').toLowerCase().includes('%23f59e0b')"
                )

                # 9b. Verify grouped 4-section / 11-tab nav + zero overflow at 1280x800
                nav_meta = await eval_js("""(() => {
                    const dlg = document.querySelector('dialog.settings-dialog');
                    const groups = document.querySelectorAll('.settings-nav__group').length;
                    const tabs = document.querySelectorAll('.settings-nav__item').length;
                    const noOverflow = dlg ? dlg.scrollWidth <= dlg.clientWidth + 1 : false;
                    return { groups, tabs, noOverflow };
                })()""")
                assert nav_meta == {"groups": 4, "tabs": 11, "noOverflow": True}, nav_meta

                # 9c. Switch to Services & Logs -> default Router Host badge
                await eval_js(
                    "Array.from(document.querySelectorAll('.settings-nav__item'))"
                    ".find(b => b.textContent.includes('Services & Logs')).click()"
                )
                await wait_until(
                    "(document.querySelector('.settings-pane')?.textContent || '').includes('ROUTER HOST')"
                )

                # 9d. Switch to Routing & GPU Yield -> edit health_offline_threshold -> sticky save bar persists
                await eval_js(
                    "Array.from(document.querySelectorAll('.settings-nav__item'))"
                    ".find(b => b.textContent.includes('Routing & GPU Yield')).click()"
                )
                await wait_until(
                    "Boolean(document.querySelector('[data-testid=\"health-offline-threshold-input\"]'))"
                )
                await eval_js("""(() => {
                    const inp = document.querySelector('[data-testid="health-offline-threshold-input"]');
                    if (!inp) return;
                    const desc = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value');
                    if (inp._valueTracker) inp._valueTracker.setValue('__prev__');
                    desc.set.call(inp, '5');
                    inp.dispatchEvent(new Event('input', { bubbles: true }));
                    inp.dispatchEvent(new Event('change', { bubbles: true }));
                })()""")
                await wait_until(
                    "(document.querySelector('.settings-save-bar')?.textContent || '').includes('Unsaved changes')"
                )
                await eval_js(
                    "document.querySelector('.settings-save-bar button.btn--accent')?.click()"
                )
                await wait_until(
                    "(document.querySelector('dialog.settings-dialog')?.textContent || '').includes('Saved and applied live')"
                )
                persisted_health = (await client.get(f"http://127.0.0.1:{port}/api/settings")).json()
                assert persisted_health["health_offline_threshold"] == 5

                # 9e. Switch to Audit & Sandboxes -> uncheck OSV.dev -> Run Security Audit -> verify summary renders
                await eval_js(
                    "Array.from(document.querySelectorAll('.settings-nav__item'))"
                    ".find(b => b.textContent.includes('Audit & Sandboxes')).click()"
                )
                await wait_until(
                    "(document.querySelector('.settings-pane')?.textContent || '').includes('Supply-Chain & CVE Audit')"
                )
                await wait_until(
                    "(document.querySelector('.settings-pane')?.textContent || '').includes('Node Sandbox & Workspace ACL Posture')"
                )
                await eval_js("""(() => {
                    const labels = Array.from(document.querySelectorAll('.settings-pane label.fit-switch'));
                    const cveLabel = labels.find(l => (l.textContent || '').includes('Check OSV.dev CVEs'));
                    const cb = cveLabel?.querySelector('input[type="checkbox"]');
                    if (cb && cb.checked) cb.click();
                })()""")
                await wait_until("""(() => {
                    const labels = Array.from(document.querySelectorAll('.settings-pane label.fit-switch'));
                    const cveLabel = labels.find(l => (l.textContent || '').includes('Check OSV.dev CVEs'));
                    const cb = cveLabel?.querySelector('input[type="checkbox"]');
                    return Boolean(cb && !cb.checked);
                })()""")
                await eval_js("""(() => {
                    const btn = Array.from(document.querySelectorAll('.settings-pane button'))
                        .find(b => (b.textContent || '').includes('Run Security Audit'));
                    btn?.click();
                })()""")
                await wait_until(
                    "Boolean(document.querySelector('.audit-summary')) && "
                    "(document.querySelector('.audit-summary')?.textContent || '').includes('OSV: skipped')"
                )
                # Switch to Auth, Keys & TLS to verify unified Settings inputs (no unstyled white browser defaults)
                await eval_js(
                    "Array.from(document.querySelectorAll('.settings-nav__item'))"
                    ".find(b => b.textContent.includes('Auth, Keys & TLS')).click()"
                )
                await wait_until(
                    "Boolean(Array.from(document.querySelectorAll('button')).find(b => (b.textContent || '').includes('Rotate API Key')))"
                )
                inputs_unified = await eval_js("""(() => {
                    const inputs = Array.from(document.querySelectorAll(
                        'dialog.settings-dialog input:not([type="checkbox"]):not([type="radio"]):not([type="range"]):not([type="color"]):not([type="file"])'
                    ));
                    return inputs.length > 0 && inputs.every(el => {
                        const cs = getComputedStyle(el);
                        return cs.backgroundColor !== 'rgb(255, 255, 255)' && parseFloat(cs.borderRadius) >= 4;
                    });
                })()""")
                assert inputs_unified is True

                # Close Settings modal, switch to Media Studio, verify Jeveration loading -> ready transition & focused UI
                await eval_js(
                    "document.querySelector('dialog.settings-dialog .settings-modal__header button')?.click()"
                )
                await wait_until("!document.querySelector('dialog.settings-dialog[open]')")
                await eval_js(
                    "Array.from(document.querySelectorAll('[role=\"tab\"]'))"
                    ".find(t => t.textContent.includes('Media Studio')).click()"
                )
                await wait_until(
                    "Boolean(document.querySelector('.media-engine-manager'))"
                )
                # Starting state: running=True, healthy=False -> header shows loading, NOT 'NO ENGINE', Engines & Models collapsed
                try:
                    await wait_until(
                        "(document.querySelector('.tab-stack .panel-head')?.textContent || '').toLowerCase().includes('jeveration loading')"
                    )
                except AssertionError as exc:
                    actual = await eval_js("document.querySelector('.tab-stack .panel-head')?.textContent || ''")
                    raise AssertionError(f"{exc} (actual panel-head={actual!r})") from exc
                media_head = await eval_js("document.querySelector('.tab-stack .panel-head').textContent")
                assert "NO ENGINE" not in media_head
                assert not await eval_js(
                    "document.querySelector('.media-engine-manager').hasAttribute('open')"
                )

                # Flip Jeveration to healthy -> 1.5s poll must automatically update header, auto-enable 1-Pass, and hide diffusion clutter
                media_state["jev_healthy"] = True
                await wait_until(
                    "(document.querySelector('.tab-stack .panel-head')?.textContent || '').toLowerCase().includes('jeveration :8084')",
                    timeout_s=5.0,
                )
                await wait_until(
                    "(document.querySelector('.media-params-grid')?.textContent || '').includes('512×512 · Single Forward Pass')"
                )
                form_text = await eval_js("document.querySelector('.tab-stack .panel').textContent")
                assert "Negative Prompt" not in form_text
                assert "ComfyUI Workflow JSON" not in form_text
                assert "CFG Scale" not in form_text

                # Switch to Models & Aliases tab and verify incomplete sharded GGUF badge, capability pills,
                # hidden Manage Mode by default, and bulk delete bar once Manage is toggled on
                await eval_js(
                    "Array.from(document.querySelectorAll('[role=\"tab\"]'))"
                    ".find(t => (t.textContent || '').includes('Models & Aliases')).click()"
                )
                try:
                    await wait_until(
                        "(document.querySelector('.inventory-table')?.textContent || '').includes('Incomplete (2/4)')"
                    )
                except AssertionError as exc:
                    actual = await eval_js("document.querySelector('.inventory-table')?.textContent || ''")
                    raise AssertionError(f"{exc} (actual inventory={actual[:300]!r})") from exc

                await wait_until(
                    "Array.from(document.querySelectorAll('.inventory-table .cap-tag')).some(p => p.textContent.trim() === 'vision') && "
                    "Array.from(document.querySelectorAll('.inventory-table .cap-tag')).some(p => p.textContent.trim() === 'moe')"
                )
                # Default Node Models table is 5 columns (Location hidden) with zero horizontal overflow
                await wait_until(
                    "(() => { const t = document.querySelector('.inventory-table'); "
                    "const w = t?.closest('.table-wrapper'); "
                    "if (!t || !w) return false; "
                    "const headers = Array.from(t.querySelectorAll('thead th')).map(th => th.textContent.trim()); "
                    "return !headers.includes('Location') && w.scrollWidth <= w.clientWidth + 1; })()"
                )
                # Verify slim left icon rail separator is centered and active ::after indicator is centered ~75% width
                rail_aligned = await eval_js("""(() => {
                    const rail = document.querySelector('.nav-rail');
                    const sep = document.querySelector('.nav-rail__sep');
                    const activeBtn = document.querySelector('.nav-rail__tabs [role="tab"][aria-selected="true"]');
                    if (!rail || !sep || !activeBtn) return false;
                    const rr = rail.getBoundingClientRect();
                    const sr = sep.getBoundingClientRect();
                    const br = activeBtn.getBoundingClientRect();
                    const afterCs = getComputedStyle(activeBtn, '::after');
                    const afterW = parseFloat(afterCs.width || '0');
                    const railMid = (rr.left + rr.right) / 2;
                    const sepMid = (sr.left + sr.right) / 2;
                    return Math.abs(railMid - sepMid) <= 2 && Math.abs(afterW / br.width - 0.75) <= 0.08;
                })()""")
                assert rail_aligned is True
                # Verify component files (mmproj) are isolated into .components-disclosure, not runnable Node Models
                assert not await eval_js(
                    "Boolean(document.querySelector('.inventory-table [title*=\"mmproj-BF16.gguf\"]')) || "
                    "(document.querySelector('.inventory-table')?.textContent || '').includes('mmproj')"
                )
                assert await eval_js(
                    "Boolean(document.querySelector('.components-disclosure')) && "
                    "(document.querySelector('.components-disclosure__summary')?.textContent || '').includes('Model Components & Projectors (1)')"
                )
                # Verify slim left icon rail is present
                assert await eval_js(
                    "Boolean(document.querySelector('.nav-rail [role=\"tablist\"][aria-orientation=\"vertical\"]'))"
                )
                # Expand split-model shard disclosure and verify shard filename + total footer
                await eval_js("document.querySelector('.inventory-table .shard-toggle')?.click()")
                await wait_until(
                    "Boolean(document.querySelector('.inventory-table .shard-list')) && "
                    "Boolean(document.querySelector('.inventory-table .shard-list code[title*=\"00001-of-00004\"]')) && "
                    "(document.querySelector('.inventory-table .shard-list')?.textContent || '').includes('01-of-00004.gguf') && "
                    "(document.querySelector('.inventory-table .shard-list')?.textContent || '').includes('total')"
                )
                # Manage controls (checkboxes, bulk bar, Delete buttons) must be hidden by default
                assert not await eval_js("Boolean(document.querySelector('.bulk-action-bar'))")
                assert not await eval_js("Boolean(document.querySelector('input[aria-label=\"Select all managed models\"]'))")
                assert not await eval_js(
                    "Array.from(document.querySelectorAll('.inventory-table button')).some(b => (b.textContent || '').includes('Delete'))"
                )

                # Click Manage cog toggle to expose selection & delete controls
                await eval_js(
                    "Array.from(document.querySelectorAll('button'))"
                    ".find(b => b.hasAttribute('aria-pressed') && (b.textContent || '').includes('Manage')).click()"
                )
                await wait_until(
                    "Boolean(document.querySelector('input[aria-label=\"Select all managed models\"]')) && "
                    "Array.from(document.querySelectorAll('.inventory-table thead th')).some(th => th.textContent.trim() === 'Location')"
                )

                await eval_js(
                    "document.querySelector('input[aria-label=\"Select Qwen2.5-VL-7B-Q4_K_M.gguf on dual-rig\"]').click()"
                )
                await wait_until(
                    "Boolean(document.querySelector('.bulk-action-bar')) && "
                    "(document.querySelector('.bulk-action-bar')?.textContent || '').includes('Delete Selected (1)')"
                )
                await eval_js(
                    "document.querySelector('input[aria-label=\"Select all managed models\"]').click()"
                )
                await wait_until(
                    "(document.querySelector('.bulk-action-bar')?.textContent || '').includes('Delete Selected (2)')"
                )
                await eval_js(
                    "Array.from(document.querySelectorAll('.bulk-action-bar button'))"
                    ".find(b => (b.textContent || '').includes('Clear')).click()"
                )
                await wait_until("!document.querySelector('.bulk-action-bar')")

                await eval_js(
                    "document.querySelector('input[aria-label=\"Select Qwen2.5-VL-7B-Q4_K_M.gguf on dual-rig\"]').click()"
                )
                await wait_until(
                    "(document.querySelector('.bulk-action-bar')?.textContent || '').includes('Delete Selected (1)')"
                )
                await eval_js(
                    "Array.from(document.querySelectorAll('.bulk-action-bar button'))"
                    ".find(b => (b.textContent || '').includes('Delete Selected')).click()"
                )
                await wait_until("Boolean(document.querySelector('dialog.confirm-dialog[open]'))")
                await eval_js(
                    "document.querySelector('dialog.confirm-dialog[open] button[value=\"confirm\"]').click()"
                )
                await wait_until(
                    "!document.querySelector('.bulk-action-bar') && "
                    "!(document.querySelector('.inventory-table')?.textContent || '').includes('Qwen2.5-VL-7B-Q4_K_M.gguf')"
                )

                # Exit Manage Mode and verify checkboxes hide again
                await eval_js(
                    "Array.from(document.querySelectorAll('button'))"
                    ".find(b => b.getAttribute('aria-pressed') === 'true' && (b.textContent || '').includes('Done')).click()"
                )
                await wait_until(
                    "!document.querySelector('input[aria-label=\"Select all managed models\"]')"
                )

                # Verify default 2-column Aliases table has zero horizontal overflow and hides row actions
                await wait_until(
                    "(() => { const w = document.querySelector('.aliases-table')?.closest('.table-wrapper'); "
                    "if (!w) return false; "
                    "const editBtn = Array.from(document.querySelectorAll('.aliases-table button')).find(b => (b.textContent || '').trim() === 'Edit'); "
                    "return !editBtn && w.scrollWidth <= w.clientWidth + 1; })()"
                )
                # Toggle Aliases Manage mode to reveal 3-column edit table and verify actions fit without overflow
                await eval_js(
                    "document.querySelector('button[title=\"Manage aliases (edit, reset, delete)\"]')?.click()"
                )
                await wait_until(
                    "(() => { const w = document.querySelector('.aliases-edit-table')?.closest('.table-wrapper'); "
                    "if (!w) return false; "
                    "const editBtn = Array.from(document.querySelectorAll('.aliases-edit-table button')).find(b => (b.textContent || '').trim() === 'Edit'); "
                    "if (!editBtn) return w.scrollWidth <= w.clientWidth + 1; "
                    "return w.scrollWidth <= w.clientWidth + 1 && "
                    "editBtn.getBoundingClientRect().right <= w.getBoundingClientRect().right + 2; })()"
                )
                await eval_js(
                    "document.querySelector('button[title=\"Manage aliases (edit, reset, delete)\"]')?.click()"
                )
                await wait_until("Boolean(document.querySelector('.aliases-table'))")
                # Verify Add Alias dialog live status indicator
                await eval_js(
                    "Array.from(document.querySelectorAll('button'))"
                    ".find(b => (b.textContent || '').includes('Add Alias')).click()"
                )
                await wait_until("Boolean(document.querySelector('dialog[open]'))")
                await eval_js("""(() => {
                    const inp = document.querySelector('dialog[open] input');
                    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
                    setter.call(inp, 'my-custom-alias');
                    inp.dispatchEvent(new Event('input', { bubbles: true }));
                })()""")
                await wait_until(
                    "(document.querySelector('dialog[open]')?.textContent || '').includes('Creating new custom alias')"
                )
                await eval_js("document.querySelector('dialog[open]')?.close()")
                await wait_until("!document.querySelector('dialog[open]')")

                # Verify sticky left icon rail & Return-to-Top button when scrolled down
                await eval_js("""(() => {
                    const pad = document.createElement('div');
                    pad.id = 'e2e-scroll-spacer';
                    pad.style.height = '1800px';
                    document.querySelector('.shell-main')?.appendChild(pad);
                    window.scrollTo(0, 800);
                    window.dispatchEvent(new Event('scroll'));
                })()""")
                await wait_until("Boolean(document.querySelector('button.scroll-to-top'))")
                rail_locked = await eval_js("""(() => {
                    const rail = document.querySelector('.nav-rail');
                    const settingsBtn = document.querySelector('.nav-rail button[aria-label="Settings"]');
                    if (!rail || !settingsBtn) return false;
                    const rr = rail.getBoundingClientRect();
                    const sr = settingsBtn.getBoundingClientRect();
                    return rr.top >= 40 && rr.top <= 56 && sr.bottom <= window.innerHeight + 1;
                })()""")
                assert rail_locked is True
                await eval_js("document.querySelector('button.scroll-to-top').click()")
                await wait_until("window.scrollY < 5")
                await eval_js("document.getElementById('e2e-scroll-spacer')?.remove()")
                await eval_js("document.querySelector('dialog[open]')?.close()")
                await wait_until("!document.querySelector('dialog[open]')")

                # Switch back to Agent Chat, open Context & Memory -> Long-Term Memory, create/promote/delete
                await eval_js(
                    "Array.from(document.querySelectorAll('[role=\"tab\"]'))"
                    ".find(t => (t.textContent || '').includes('Agent Chat')).click()"
                )
                await wait_until(
                    "Boolean(document.querySelector('button[title*=\"Context\"]'))"
                )
                await eval_js("document.querySelector('button[title*=\"Context\"]').click()")
                await wait_until(
                    "Array.from(document.querySelectorAll('dialog button')).some(b => (b.textContent || '').includes('Long-Term Memory'))"
                )
                await eval_js(
                    "Array.from(document.querySelectorAll('dialog button'))"
                    ".find(b => (b.textContent || '').includes('Long-Term Memory')).click()"
                )
                await wait_until("Boolean(document.querySelector('input[aria-label=\"New memory content\"]'))")
                await eval_js(
                    "(() => { const inp = document.querySelector('input[aria-label=\"New memory content\"]'); "
                    "const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set; "
                    "setter.call(inp, 'UI E2E Memory Fact'); "
                    "inp.dispatchEvent(new Event('input', { bubbles: true })); })()"
                )
                await eval_js(
                    "document.querySelector('input[aria-label=\"New memory content\"]').closest('form').requestSubmit()"
                )
                await wait_until(
                    "(document.querySelector('dialog')?.textContent || '').includes('UI E2E Memory Fact')"
                )
                await eval_js(
                    "Array.from(document.querySelectorAll('dialog button'))"
                    ".find(b => (b.textContent || '').includes('Promote')).click()"
                )
                await wait_until(
                    "(document.querySelector('dialog')?.textContent || '').includes('global')"
                )
                await eval_js(
                    "document.querySelector('dialog button[title=\"Delete memory\"]')?.click()"
                )
                await wait_until(
                    "!(document.querySelector('dialog')?.textContent || '').includes('UI E2E Memory Fact')"
                )

                # Seed a stale auto_distill memory (>60d, 0 hits) + a fresh user memory, then test Unused / Stale & Purge Stale
                from backend.shared.models import MemoryCreateRequest

                stale_rec = app.state.mem_store.add_memory(
                    MemoryCreateRequest(
                        scope="global",
                        kind="fact",
                        source="auto_distill",
                        content="Stale Auto Distill Memory E2E",
                    )
                )
                fresh_rec = app.state.mem_store.add_memory(
                    MemoryCreateRequest(
                        scope="global",
                        kind="fact",
                        source="user",
                        content="Fresh User Memory E2E",
                    )
                )
                old_ts = time.time() - (75.0 * 86400.0)
                with app.state.mem_store._connect() as conn:
                    conn.execute(
                        "UPDATE memories SET last_accessed_at = ? WHERE id = ?",
                        (old_ts, stale_rec.id),
                    )

                # Toggle Unused / Stale on -> verifies stale_only=true fetch & Purge Stale button
                await eval_js(
                    "Array.from(document.querySelectorAll('dialog button'))"
                    ".find(b => (b.textContent || '').includes('Unused / Stale')).click()"
                )
                await wait_until(
                    "Array.from(document.querySelectorAll('dialog button'))"
                    ".find(b => (b.textContent || '').includes('Unused / Stale'))"
                    "?.getAttribute('aria-pressed') === 'true' && "
                    "(document.querySelector('dialog')?.textContent || '').includes('Stale Auto Distill Memory E2E') && "
                    "!(document.querySelector('dialog')?.textContent || '').includes('Fresh User Memory E2E')"
                )
                await wait_until(
                    "Array.from(document.querySelectorAll('dialog button'))"
                    ".some(b => (b.textContent || '').includes('Purge Stale'))"
                )
                await eval_js(
                    "Array.from(document.querySelectorAll('dialog button'))"
                    ".find(b => (b.textContent || '').includes('Purge Stale')).click()"
                )
                await wait_until(
                    "!(document.querySelector('dialog')?.textContent || '').includes('Stale Auto Distill Memory E2E')"
                )
                # Toggle Unused / Stale off -> fresh user memory remains
                await eval_js(
                    "Array.from(document.querySelectorAll('dialog button'))"
                    ".find(b => (b.textContent || '').includes('Unused / Stale')).click()"
                )
                await wait_until(
                    "(document.querySelector('dialog')?.textContent || '').includes('Fresh User Memory E2E')"
                )
                assert app.state.mem_store.get_memory(stale_rec.id) is None
                assert app.state.mem_store.get_memory(fresh_rec.id) is not None

                # Close Context & Memory dialog and verify Settings -> Agent & Chat memory settings persist
                await eval_js("document.querySelector('dialog[open] button[aria-label=\"Close\"]')?.click() || document.querySelector('dialog[open]')?.close()")
                await wait_until("!document.querySelector('dialog[open]')")

                # Test Independent Multi-Pane Chat (Layout popover: Single | Split | Tile + Broadcast) WITHOUT active swarm
                await wait_until("Boolean(document.querySelector('button[aria-label=\"Chat layout\"]'))")
                await eval_js("document.querySelector('button[aria-label=\"Chat layout\"]').click()")
                await wait_until("Boolean(document.querySelector('[aria-label=\"Chat layout menu\"]'))")
                await eval_js(
                    "Array.from(document.querySelectorAll('[aria-label=\"Chat layout menu\"] button'))"
                    ".find(b => (b.textContent || '').includes('Split')).click()"
                )
                await wait_until(
                    "Boolean(document.querySelector('.chat-multi-split')) && "
                    "document.querySelectorAll('.chat-pane-card').length === 1"
                )
                await eval_js("""(() => {
                    const sel = document.querySelector('select[aria-label="Pane role"]');
                    sel.value = 'reviewer';
                    sel.dispatchEvent(new Event('change', { bubbles: true }));
                })()""")
                await wait_until(
                    "document.querySelector('select[aria-label=\"Pane role\"]')?.value === 'reviewer'"
                )
                await eval_js("document.querySelector('button[aria-label=\"Chat layout\"]').click()")
                await wait_until("Boolean(document.querySelector('[aria-label=\"Chat layout menu\"]'))")
                await eval_js(
                    "Array.from(document.querySelectorAll('[aria-label=\"Chat layout menu\"] button'))"
                    ".find(b => (b.textContent || '').includes('Tile')).click()"
                )
                await wait_until(
                    "Boolean(document.querySelector('.chat-multi-tile')) && "
                    "document.querySelectorAll('.chat-pane-card').length >= 2"
                )
                await eval_js(
                    "Array.from(document.querySelectorAll('button'))"
                    ".find(b => (b.textContent || '').includes('Broadcast')).click()"
                )
                await wait_until(
                    "Array.from(document.querySelectorAll('button'))"
                    ".find(b => (b.textContent || '').includes('Broadcast'))?.getAttribute('aria-pressed') === 'true'"
                )
                await eval_js("document.querySelector('button[aria-label=\"Chat layout\"]').click()")
                await wait_until("Boolean(document.querySelector('[aria-label=\"Chat layout menu\"]'))")
                await eval_js(
                    "Array.from(document.querySelectorAll('[aria-label=\"Chat layout menu\"] button'))"
                    ".find(b => (b.textContent || '').includes('Single')).click()"
                )
                await wait_until("!document.querySelector('.chat-pane-card')")

                await eval_js("document.querySelector('.endpoint-pill--btn').click()")
                await wait_until("Boolean(document.querySelector('dialog.settings-dialog[open]'))")
                await eval_js(
                    "Array.from(document.querySelectorAll('.settings-nav__item'))"
                    ".find(b => (b.textContent || '').includes('Agent Chat & Memory')).click()"
                )
                await wait_until(
                    "Array.from(document.querySelectorAll('.settings-pane label'))"
                    ".find(l => l.textContent.includes('Memory Extract Model Alias'))"
                    "?.querySelector('input')?.value === 'fast'"
                )
                await eval_js(
                    "(() => {"
                    "  const lbls = Array.from(document.querySelectorAll('.settings-pane label'));"
                    "  const setVal = (inp, val) => {"
                    "    inp.focus();"
                    "    const desc = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value');"
                    "    if (inp._valueTracker) inp._valueTracker.setValue('__prev__');"
                    "    desc.set.call(inp, val);"
                    "    inp.dispatchEvent(new Event('input', { bubbles: true }));"
                    "    inp.dispatchEvent(new Event('change', { bubbles: true }));"
                    "  };"
                    "  const aliasInp = lbls.find(l => l.textContent.includes('Memory Extract Model Alias')).querySelector('input');"
                    "  const tokInp = lbls.find(l => l.textContent.includes('Max Pre-Turn Recall Tokens')).querySelector('input');"
                    "  const autoChk = lbls.find(l => l.textContent.includes('Auto-distill long-term memories')).querySelector('input');"
                    "  setVal(aliasInp, 'heavy');"
                    "  setVal(tokInp, '1200');"
                    "  if (autoChk.checked) autoChk.click();"
                    "})()"
                )
                await wait_until(
                    "Array.from(document.querySelectorAll('.settings-pane label'))"
                    ".find(l => l.textContent.includes('Memory Extract Model Alias'))"
                    "?.querySelector('input')?.value === 'heavy'"
                )
                await asyncio.sleep(0.05)
                await eval_js(
                    "Array.from(document.querySelectorAll('.settings-pane button'))"
                    ".find(b => (b.textContent || '').includes('Save Agent Settings')).click()"
                )
                await wait_until(
                    "(document.querySelector('dialog.settings-dialog')?.textContent || '').includes('Saved and applied live')"
                )
                persisted_settings = (await client.get(f"http://127.0.0.1:{port}/api/settings")).json()
                assert persisted_settings["memory_extract_model"] == "heavy"
                assert persisted_settings["memory_max_recall_tokens"] == 1200
                assert persisted_settings["memory_auto_extract"] is False

                # Close Settings dialog and verify SwarmTileGrid + Shared Board + WS Live
@pytest.mark.skipif(
    not CHROMIUM_BIN or not (DIST_DIR / "index.html").exists(),
    reason="Headless Chromium or built dashboard/dist not present",
)
async def test_ui_swarm_artifacts_composer_and_rules_e2e(tmp_path: Path) -> None:
    async with _chromium_session(tmp_path) as (port, client, cdp, eval_js, wait_until, app, _media_state):
        if True:
            if True:

                chat_store = app.state.chat_store
                convs = (await client.get(f"http://127.0.0.1:{port}/api/chat/conversations")).json()
                target_conv = convs[0]
                active_id = target_conv["id"]
                seeded_run = chat_store.create_swarm_run(active_id)
                chat_store.create_swarm_agent(
                    run_id=seeded_run.id,
                    conversation_id=active_id,
                    role="Researcher",
                    task="Inspect auth flow",
                    model="fast",
                    node_id="mac",
                )
                coder_wt = chat_store.create_swarm_agent(
                    run_id=seeded_run.id,
                    conversation_id=active_id,
                    role="Coder",
                    task="Implement fix",
                    model="heavy",
                    node_id="dual-rig",
                    workspace_mode="worktree",
                    depends_on=["Researcher"],
                )
                chat_store.update_swarm_agent(coder_wt.id, held_locks=["app.py"])
                # Point dual-rig agent_url at local test server so SwarmMergeBar fetches worktree diff
                app.state.cluster.nodes["dual-rig"].agent_url = f"http://127.0.0.1:{port}"
                app.state.cluster.nodes["dual-rig"].online = True
                await client.post(
                    f"http://127.0.0.1:{port}/api/chat/swarm/{seeded_run.id}/board",
                    json={"content": "Seeded E2E handoff", "kind": "handoff", "mentions": ["Coder"]},
                )
                await cdp("Page.reload")
                await wait_until("Boolean(document.querySelector('.swarm-layout-group'))")
                await eval_js(
                    "Array.from(document.querySelectorAll('.swarm-layout-group button'))"
                    ".find(b => (b.textContent || '').trim() === 'Tile').click()"
                )
                await wait_until(
                    "document.querySelectorAll('.swarm-tile').length === 2 && "
                    "(document.querySelector('.swarm-tile-grid-shell')?.textContent || '').includes('WS Live') && "
                    "(document.querySelector('.swarm-tile-grid-shell')?.textContent || '').includes('Coder ← Researcher')"
                )
                # Maximize Researcher tile -> 1 tile + peer strip, then Restore -> 2 tiles
                await eval_js("document.querySelector('button[aria-label=\"Maximize Researcher tile\"]').click()")
                await wait_until("document.querySelectorAll('.swarm-tile').length === 1")
                await eval_js("document.querySelector('button[aria-label=\"Restore Researcher tile\"]').click()")
                await wait_until("document.querySelectorAll('.swarm-tile').length === 2")

                # Broadcast to Shared Board composer
                await eval_js(
                    "(() => {"
                    "  const inp = document.querySelector('input[aria-label=\"Broadcast to shared swarm board\"]');"
                    "  const desc = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value');"
                    "  desc.set.call(inp, 'E2E Board Broadcast');"
                    "  inp.dispatchEvent(new Event('input', { bubbles: true }));"
                    "  inp.dispatchEvent(new Event('change', { bubbles: true }));"
                    "})()"
                )
                await eval_js(
                    "Array.from(document.querySelectorAll('.swarm-tile-grid-shell button'))"
                    ".find(b => (b.textContent || '').trim() === 'Post').click()"
                )
                await wait_until(
                    "(document.querySelector('.swarm-tile-grid-shell')?.textContent || '').includes('E2E Board Broadcast')"
                )
                board_res = (await client.get(f"http://127.0.0.1:{port}/api/chat/swarm/{seeded_run.id}/board")).json()
                assert any(p["content"] == "E2E Board Broadcast" for p in board_res)

                # Verify lock badge, worktree badge, and Swarm Changes Review Bar merge flow
                await wait_until(
                    "(document.querySelector('.swarm-tile-grid-shell')?.textContent || '').includes('1 lock') && "
                    "(document.querySelector('.swarm-merge-bar')?.textContent || '').includes('Swarm Changes Review Bar') && "
                    "(document.querySelector('.swarm-merge-bar')?.textContent || '').includes('app.py (+2/-1)')"
                )
                await eval_js(
                    "Array.from(document.querySelectorAll('.swarm-merge-bar button'))"
                    ".find(b => (b.textContent || '').includes('Merge Worker')).click()"
                )
                await wait_until(
                    "(document.querySelector('.swarm-merge-bar')?.textContent || '').includes('Merged worktree')"
                )

                # Seed persistent versioned artifact (v1 -> v2) and live steps on active_id
                from backend.shared.models import AgentStepItem

                art_v1 = chat_store.upsert_artifact(
                    conversation_id=active_id,
                    slug="e2e_plan.md",
                    title="E2E Plan",
                    kind="plan",
                    content="# Plan\n- Step 1",
                )
                chat_store.upsert_artifact(
                    conversation_id=active_id,
                    slug="e2e_plan.md",
                    title="E2E Plan",
                    kind="plan",
                    content="# Plan\n- Step 1\n- Step 2",
                )
                chat_store.update_conversation_steps(
                    active_id,
                    [
                        AgentStepItem(title="Inspect DB", status="done"),
                        AgentStepItem(title="Verify UI", status="in_progress"),
                    ],
                )
                await cdp("Page.reload")
                await wait_until(
                    "(document.querySelector('.agent-steps-bar')?.textContent || '').includes('Steps (1/2 done)') && "
                    "document.querySelector('.agent-steps__toggle')?.getAttribute('aria-expanded') === 'true' && "
                    "(document.querySelector('.agent-steps__row--done')?.textContent || '').includes('Inspect DB') && "
                    "(document.querySelector('.agent-steps__row--active')?.textContent || '').includes('Verify UI') && "
                    "Boolean(document.querySelector('.agent-steps__dots')) && "
                    "Boolean(document.querySelector('button[aria-label=\"Toggle Artifacts Pane\"]'))"
                )
                await eval_js("document.querySelector('.agent-steps__toggle').click()")
                await wait_until(
                    "document.querySelector('.agent-steps__toggle')?.getAttribute('aria-expanded') === 'false' && "
                    "!document.querySelector('.agent-steps__list')"
                )
                await eval_js("document.querySelector('.agent-steps__toggle').click()")
                await wait_until(
                    "document.querySelector('.agent-steps__toggle')?.getAttribute('aria-expanded') === 'true' && "
                    "Boolean(document.querySelector('.agent-steps__list'))"
                )
                await eval_js("document.querySelector('button[aria-label=\"Toggle Artifacts Pane\"]').click()")
                await wait_until(
                    "(document.querySelector('.artifact-pane')?.textContent || '').includes('E2E Plan') && "
                    "(document.querySelector('.artifact-pane')?.textContent || '').includes('Step 2')"
                )
                await wait_until(
                    "Array.from(document.querySelectorAll('.artifact-pane button'))"
                    ".some(b => (b.textContent || '').includes('Diff v1'))"
                )
                await eval_js(
                    "Array.from(document.querySelectorAll('.artifact-pane button'))"
                    ".find(b => (b.textContent || '').includes('Diff v1')).click()"
                )
                await wait_until(
                    "(document.querySelector('.artifact-pane pre')?.textContent || '').includes('+ - Step 2')"
                )
                assert art_v1.id

                # Test Plan/Build segmented toggle + Approve & Execute gate
                await eval_js(
                    "Array.from(document.querySelectorAll('.composer-mode-group button'))"
                    ".find(b => (b.textContent || '').trim() === 'Plan').click()"
                )
                await wait_until(
                    "Array.from(document.querySelectorAll('.composer-mode-group button'))"
                    ".find(b => (b.textContent || '').trim() === 'Plan')?.getAttribute('aria-pressed') === 'true'"
                )
                chat_store.set_artifact_status(active_id, art_v1.id, "awaiting_approval")
                await cdp("Page.reload")
                await wait_until("Boolean(document.querySelector('button[aria-label=\"Toggle Artifacts Pane\"]'))")
                await eval_js("document.querySelector('button[aria-label=\"Toggle Artifacts Pane\"]').click()")
                await wait_until(
                    "(document.querySelector('.artifact-approval-bar')?.textContent || '').includes('Approve & Execute')"
                )
                no_clip = await eval_js(
                    "(() => { const el = document.querySelector('.artifact-approval-bar');"
                    " return Boolean(el) && el.scrollWidth <= el.clientWidth + 2; })()"
                )
                assert no_clip is True
                await eval_js(
                    "Array.from(document.querySelectorAll('.artifact-approval-bar button'))"
                    ".find(b => (b.textContent || '').includes('Approve & Execute')).click()"
                )
                await wait_until(
                    "Array.from(document.querySelectorAll('.composer-mode-group button'))"
                    ".find(b => (b.textContent || '').trim() === 'Build')?.getAttribute('aria-pressed') === 'true'"
                )
                updated_art = chat_store.get_artifact(active_id, art_v1.id)
                assert updated_art is not None and updated_art.status == "approved"

                # Test / slash popover -> /plan & @ mention popover -> removable chip
                await eval_js("""(() => {
                    const ta = document.querySelector('textarea.chat-composer__input');
                    const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value').set;
                    setter.call(ta, '/pl');
                    ta.dispatchEvent(new Event('input', { bubbles: true }));
                    ta.setSelectionRange(3, 3);
                    ta.dispatchEvent(new Event('select', { bubbles: true }));
                })()""")
                await wait_until(
                    "(document.querySelector('.composer-popover')?.textContent || '').includes('/plan')"
                )
                await eval_js("""(() => {
                    const btn = Array.from(document.querySelectorAll('.composer-popover__item'))
                      .find(b => (b.textContent || '').includes('/plan'));
                    btn.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, cancelable: true }));
                })()""")
                await wait_until(
                    "(document.querySelector('textarea.chat-composer__input')?.value || '').startsWith('/plan')"
                )

                await eval_js("""(() => {
                    const chatTab = Array.from(document.querySelectorAll('[role="tab"]'))
                      .find(t => (t.textContent || '').includes('Chat'));
                    if (chatTab) chatTab.click();
                    const ta = document.querySelector('textarea.chat-composer__input');
                    const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value').set;
                    setter.call(ta, '@');
                    ta.dispatchEvent(new Event('input', { bubbles: true }));
                    ta.setSelectionRange(1, 1);
                    ta.dispatchEvent(new Event('select', { bubbles: true }));
                })()""")
                await wait_until(
                    "(() => { const el = document.querySelector('.composer-popover');"
                    " return Boolean(el) && el.offsetWidth > 0 && el.offsetHeight > 0 && "
                    "(el.textContent || '').includes('@git-diff'); })()"
                )
                popover_bg = await eval_js(
                    "(() => { const el = document.querySelector('.composer-popover');"
                    " const cs = getComputedStyle(el);"
                    " return { bg: cs.backgroundColor, display: cs.display, visibility: cs.visibility }; })()"
                )
                assert popover_bg is not None
                assert popover_bg["display"] != "none" and popover_bg["visibility"] != "hidden"
                bg_color = str(popover_bg["bg"]).strip().lower()
                assert bg_color != "rgba(0, 0, 0, 0)" and bg_color != "transparent"
                if bg_color.startswith("rgba("):
                    alpha = float(bg_color[5:-1].split(",")[3].strip())
                    assert alpha == 1.0, f"Expected opaque popover background, got {bg_color}"
                else:
                    assert bg_color.startswith("rgb("), f"Unexpected backgroundColor: {bg_color}"

                await eval_js("""(() => {
                    const ta = document.querySelector('textarea.chat-composer__input');
                    const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value').set;
                    setter.call(ta, '@git');
                    ta.dispatchEvent(new Event('input', { bubbles: true }));
                    ta.setSelectionRange(4, 4);
                    ta.dispatchEvent(new Event('select', { bubbles: true }));
                })()""")
                await wait_until(
                    "(document.querySelector('.composer-popover')?.textContent || '').includes('@git-diff')"
                )
                await eval_js("""(() => {
                    const btn = Array.from(document.querySelectorAll('.composer-popover__item'))
                      .find(b => (b.textContent || '').includes('@git-diff'));
                    btn.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, cancelable: true }));
                })()""")
                await wait_until(
                    "(document.querySelector('.composer-mentions')?.textContent || '').includes('git-diff')"
                )
                await eval_js("document.querySelector('.composer-mention-chip__rm').click()")
                await wait_until("!document.querySelector('.composer-mention-chip')")

                # Test Multi-Agent Split UI (Single | Split | Tile) on seeded_run
                await wait_until(
                    "(document.querySelector('.swarm-layout-group')?.textContent || '').includes('Split')"
                )
                await eval_js(
                    "Array.from(document.querySelectorAll('.swarm-layout-group button'))"
                    ".find(b => (b.textContent || '').trim() === 'Split').click()"
                )
                await wait_until(
                    "Boolean(document.querySelector('.chat-swarm-split .chat-swarm-split__thread')) && "
                    "Boolean(document.querySelector('.chat-swarm-split .swarm-tile-grid-shell'))"
                )

                # Return swarm layout to Single before testing 1-click Split-Pane Model Compare
                await eval_js(
                    "Array.from(document.querySelectorAll('.swarm-layout-group button'))"
                    ".find(b => (b.textContent || '').trim() === 'Single').click()"
                )
                await eval_js("document.querySelector('button[aria-label=\"Chat layout\"]').click()")
                await wait_until(
                    "Boolean(Array.from(document.querySelectorAll('[aria-label=\"Chat layout menu\"] button'))"
                    ".find(b => (b.textContent || '').includes('Compare')))"
                )
                await eval_js(
                    "Array.from(document.querySelectorAll('[aria-label=\"Chat layout menu\"] button'))"
                    ".find(b => (b.textContent || '').includes('Compare')).click()"
                )
                await wait_until(
                    "Boolean(document.querySelector('.chat-multi-split')) && "
                    "(Array.from(document.querySelectorAll('.chat-toolbar button'))"
                    ".find(b => (b.textContent || '').includes('Broadcast'))?.getAttribute('aria-pressed') === 'true')"
                )

                # Test Rules Loaded & Runtime Guardrails popover (.rules-guard-btn)
                r_rules = await client.put(
                    f"http://127.0.0.1:{port}/api/chat/rules",
                    json={"global_rules": "Never skip preflight checks.", "personas": []},
                )
                r_rules.raise_for_status()
                await cdp("Page.reload")
                await wait_until(
                    "(document.querySelector('.rules-guard-btn')?.textContent || '').includes('Rules (1)')"
                )
                await eval_js("document.querySelector('.rules-guard-btn').click()")
                await wait_until(
                    "(document.querySelector('.rules-guard-popover')?.textContent || '').includes('Global User Rules') && "
                    "(document.querySelector('.rules-guard-popover')?.textContent || '').includes('Workspace Sandbox') && "
                    "(document.querySelector('.rules-guard-popover')?.textContent || '').includes('HITL Approvals')"
                )

                # Test Settings -> Auth, Keys & TLS -> Key & Certificate Management
                await eval_js(
                    "document.querySelector('button[aria-label=\"Settings\"], button[title*=\"Settings\"]').click()"
                )
                await wait_until(
                    "Boolean(Array.from(document.querySelectorAll('.settings-nav__item')).find(b => (b.textContent || '').includes('Auth, Keys & TLS')))"
                )
                await eval_js(
                    "Array.from(document.querySelectorAll('.settings-nav__item')).find(b => (b.textContent || '').includes('Auth, Keys & TLS')).click()"
                )
                await wait_until(
                    "Boolean(Array.from(document.querySelectorAll('button')).find(b => (b.textContent || '').includes('Rotate API Key'))) && "
                    "Boolean(Array.from(document.querySelectorAll('button')).find(b => (b.textContent || '').includes('Regenerate Agent Signing Key')))"
                )
                await eval_js(
                    "Array.from(document.querySelectorAll('button')).find(b => (b.textContent || '').includes('Regenerate Agent Signing Key')).click()"
                )
                await wait_until(
                    "(document.body.textContent || '').includes('Regenerated Ed25519 agent signing keypair.') && "
                    "(document.body.textContent || '').includes('ed25519:')"
                )
                await eval_js(
                    "Array.from(document.querySelectorAll('button')).find(b => (b.textContent || '').includes('Rotate API Key')).click()"
                )
                await wait_until(
                    "Boolean(document.querySelector('[data-testid=\"rotated-api-key-banner\"]')) && "
                    "(document.querySelector('[data-testid=\"rotated-api-key-banner\"]')?.textContent || '').includes('sp_')"
                )


@pytest.mark.skipif(
    not CHROMIUM_BIN or not (DIST_DIR / "index.html").exists(),
    reason="Chromium or dashboard/dist bundle unavailable",
)
@pytest.mark.asyncio
async def test_ui_runtime_checkbox_and_kv_save_path_e2e(tmp_path: Path) -> None:
    prev_channel = os.environ.pop("SPLITCH_ENGINE_CHANNEL", None)
    try:
        await _run_ui_runtime_checkbox_and_kv_save_path_e2e(tmp_path)
    finally:
        if prev_channel is None:
            os.environ.pop("SPLITCH_ENGINE_CHANNEL", None)
        else:
            os.environ["SPLITCH_ENGINE_CHANNEL"] = prev_channel


async def _run_ui_runtime_checkbox_and_kv_save_path_e2e(tmp_path: Path) -> None:
    async with _chromium_session(tmp_path) as (port, client, _cdp, eval_js, wait_until, _app, media_state):
        # 1. Open Settings -> Updates & Doctor and verify updated engines, channel select & runtimes wording
        await eval_js(
            "document.querySelector('button[aria-label=\"Settings\"], button[title*=\"Settings\"]').click()"
        )
        await wait_until("Boolean(document.querySelector('dialog.settings-dialog[open]'))")
        await eval_js(
            "Array.from(document.querySelectorAll('.settings-nav__item'))"
            ".find(b => (b.textContent || '').includes('Updates & Doctor')).click()"
        )
        await wait_until(
            "(document.querySelector('.settings-pane')?.textContent || '')"
            ".includes('Include installed engines & runtimes (llama.cpp, sd.cpp, strata, mlx-lm, uv, Node.js)')"
        )
        default_channel = await eval_js(
            "document.querySelector('select[aria-label=\"Engine channel\"]')?.value || ''"
        )
        assert default_channel == "tested"

        await eval_js("""(() => {
            const label = Array.from(document.querySelectorAll('.settings-pane label.gaming-toggle'))
              .find(l => (l.textContent || '').includes('Include installed engines & runtimes'));
            const cb = label?.querySelector('input[type="checkbox"]');
            if (cb && !cb.checked) cb.click();
        })()""")
        await eval_js(
            "Array.from(document.querySelectorAll('.settings-pane button'))"
            ".find(b => (b.textContent || '').includes('Update All Nodes')).click()"
        )
        await wait_until(
            "(document.querySelector('.settings-pane')?.textContent || '')"
            ".includes('(including installed engines on tested channel & managed runtimes)')"
        )
        await eval_js(
            "Array.from(document.querySelectorAll('.settings-pane button'))"
            ".find(b => (b.textContent || '').trim() === 'Cancel').click()"
        )

        # Switch Engine channel select to 'latest' -> triggers PATCH /api/settings + /api/system/engine?check_remote=true&channel=latest
        queries_before = len(media_state["engine_queries"])
        await eval_js("""(() => {
            const sel = document.querySelector('select[aria-label="Engine channel"]');
            const setter = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value').set;
            setter.call(sel, 'latest');
            sel.dispatchEvent(new Event('change', { bubbles: true }));
        })()""")
        await wait_until(
            "document.querySelector('select[aria-label=\"Engine channel\"]')?.value === 'latest'"
        )
        for _ in range(40):
            new_queries = media_state["engine_queries"][queries_before:]
            settings_resp = await client.get(f"http://127.0.0.1:{port}/api/settings")
            if (
                any(q.get("check_remote") is True and q.get("channel") == "latest" for q in new_queries)
                and settings_resp.status_code == 200
                and settings_resp.json().get("engine_channel") == "latest"
            ):
                break
            await asyncio.sleep(0.05)
        new_queries = media_state["engine_queries"][queries_before:]
        assert any(
            q.get("check_remote") is True and q.get("channel") == "latest" for q in new_queries
        ), f"Expected check_remote=true&channel=latest query, got {new_queries}"
        assert (await client.get(f"http://127.0.0.1:{port}/api/settings")).json()["engine_channel"] == "latest"

        # Switch Update branch select to 'dev' -> persists via PATCH /api/settings and reflects in confirm box
        default_branch = await eval_js(
            "document.querySelector('select[aria-label=\"Update branch\"]')?.value || ''"
        )
        assert default_branch == "main"
        await eval_js("""(() => {
            const sel = document.querySelector('select[aria-label="Update branch"]');
            const setter = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value').set;
            setter.call(sel, 'dev');
            sel.dispatchEvent(new Event('change', { bubbles: true }));
        })()""")
        await wait_until(
            "document.querySelector('select[aria-label=\"Update branch\"]')?.value === 'dev'"
        )
        for _ in range(40):
            s_resp = await client.get(f"http://127.0.0.1:{port}/api/settings")
            if s_resp.status_code == 200 and s_resp.json().get("update_branch") == "dev":
                break
            await asyncio.sleep(0.05)
        assert (await client.get(f"http://127.0.0.1:{port}/api/settings")).json()["update_branch"] == "dev"

        await eval_js(
            "Array.from(document.querySelectorAll('.settings-pane button'))"
            ".find(b => (b.textContent || '').includes('Update All Nodes')).click()"
        )
        await wait_until(
            "(document.querySelector('.settings-pane')?.textContent || '')"
            ".includes('on dev branch (including installed engines on latest channel & managed runtimes)')"
        )
        await eval_js(
            "Array.from(document.querySelectorAll('.settings-pane button'))"
            ".find(b => (b.textContent || '').trim() === 'Cancel').click()"
        )

        # 2. Switch to Nodes & Runtimes -> Engine & Cache -> verify KV Cache Save Path input & persistence
        await eval_js(
            "Array.from(document.querySelectorAll('.settings-nav__item'))"
            ".find(b => (b.textContent || '').includes('Nodes & Runtimes')).click()"
        )
        await wait_until(
            "Boolean(Array.from(document.querySelectorAll('.settings-pane button'))"
            ".find(b => (b.textContent || '').includes('Engine & Cache')))"
        )
        await eval_js(
            "Array.from(document.querySelectorAll('.settings-pane button'))"
            ".find(b => (b.textContent || '').includes('Engine & Cache')).click()"
        )
        await wait_until(
            "Boolean(Array.from(document.querySelectorAll('.settings-pane label.media-field'))"
            ".find(l => (l.textContent || '').includes('KV Cache Save Path (--slot-save-path)')))"
        )

        # Toggle NVMe KV-Prefix Paging off -> input disables, then back on -> input enables
        await eval_js("""(() => {
            const lbl = Array.from(document.querySelectorAll('.settings-pane label.gaming-toggle'))
              .find(l => (l.textContent || '').includes('NVMe KV-Prefix Paging'));
            lbl?.querySelector('input[type="checkbox"]')?.click();
        })()""")
        await wait_until("""(() => {
            const field = Array.from(document.querySelectorAll('.settings-pane label.media-field'))
              .find(l => (l.textContent || '').includes('KV Cache Save Path (--slot-save-path)'));
            return Boolean(field?.querySelector('input')?.disabled);
        })()""")
        await eval_js("""(() => {
            const lbl = Array.from(document.querySelectorAll('.settings-pane label.gaming-toggle'))
              .find(l => (l.textContent || '').includes('NVMe KV-Prefix Paging'));
            lbl?.querySelector('input[type="checkbox"]')?.click();
        })()""")
        await wait_until("""(() => {
            const field = Array.from(document.querySelectorAll('.settings-pane label.media-field'))
              .find(l => (l.textContent || '').includes('KV Cache Save Path (--slot-save-path)'));
            const inp = field?.querySelector('input');
            return Boolean(inp && !inp.disabled);
        })()""")

        custom_kv_path = str(tmp_path / "e2e_custom_kv_cache")
        await eval_js(f"""(() => {{
            const field = Array.from(document.querySelectorAll('.settings-pane label.media-field'))
              .find(l => (l.textContent || '').includes('KV Cache Save Path (--slot-save-path)'));
            const inp = field.querySelector('input');
            const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
            setter.call(inp, {json.dumps(custom_kv_path)});
            inp.dispatchEvent(new Event('input', {{ bubbles: true }}));
        }})()""")
        await eval_js(
            "Array.from(document.querySelectorAll('.settings-pane button'))"
            ".find(b => (b.textContent || '').trim() === 'Save Config' || (b.textContent || '').trim() === 'Save Drop-In').click()"
        )
        await wait_until(
            "Array.from(document.querySelectorAll('.settings-pane .pill')).some(p => (p.textContent || '').includes("
            f"{json.dumps(custom_kv_path)}))"
        )
        saved_input_val = await eval_js("""(() => {
            const field = Array.from(document.querySelectorAll('.settings-pane label.media-field'))
              .find(l => (l.textContent || '').includes('KV Cache Save Path (--slot-save-path)'));
            return field?.querySelector('input')?.value || '';
        })()""")
        assert saved_input_val == custom_kv_path
        assert Path(custom_kv_path).is_dir()

        # Verify P4.1b KV Cache & Budget Inspector renders progress meter & snapshot pills
        await wait_until("Boolean(document.querySelector('.kv-inspector progress.context-meter__bar'))")
        kv_txt = await eval_js("document.querySelector('.kv-inspector')?.textContent || ''")
        assert "KV Snapshots:" in kv_txt
        assert "Saves:" in kv_txt


@pytest.mark.skipif(
    not CHROMIUM_BIN or not (DIST_DIR / "index.html").exists(),
    reason="Chromium or dashboard/dist bundle unavailable",
)
@pytest.mark.asyncio
async def test_ui_e2e_chat_fork_branch_workflow(tmp_path: Path) -> None:
    """Headless Chromium E2E: clicking 'Fork' on a message creates a forked branch & renders banner."""
    async with _chromium_session(tmp_path) as (port, client, _cdp, eval_js, wait_until, _app, _media_state):
        # Seed a conversation + 2 messages via real API + SQLite store (bound to workspace)
        c_resp = await client.post(
            f"http://127.0.0.1:{port}/api/chat/conversations",
            json={
                "title": "E2E Fork Parent with an excessively long title that should ellipsize cleanly",
                "exec_node": "pc",
                "workspace_subpath": "AntiGravity/ai_orchestrator",
            },
        )
        assert c_resp.status_code == 200
        conv_id = c_resp.json()["id"]

        from backend.router.chat_store import ChatStore
        from backend.shared.models import ChatMessageRecord

        store = ChatStore(tmp_path / "data" / "chats.db")
        store.add_message(
            ChatMessageRecord(
                id="e2e_u1", conversation_id=conv_id, role="user", content="Prompt one", created_at=100.0
            )
        )
        store.add_message(
            ChatMessageRecord(
                id="e2e_a1", conversation_id=conv_id, role="assistant", content="Answer one", created_at=101.0
            )
        )

        # Reload Chat tab and click the seeded conversation
        await eval_js("window.location.reload()")
        await wait_until(
            "Array.from(document.querySelectorAll('.chat-sidebar__item, .conv-item, aside button')).some("
            "el => (el.textContent || '').includes('E2E Fork Parent'))"
        )
        # Verify workspace info renders on a second line below chat title and sidebar stays compact
        sidebar_metrics = await eval_js("""(() => {
            const aside = document.querySelector('aside.chat-sidebar');
            const btn = Array.from(document.querySelectorAll('.chat-conv-item__btn'))
              .find(el => (el.textContent || '').includes('E2E Fork Parent'));
            const titleEl = btn?.querySelector('.chat-conv-item__title');
            const wsEl = btn?.querySelector('.chat-conv-item__ws');
            if (!aside || !btn || !titleEl || !wsEl) return null;
            const tr = titleEl.getBoundingClientRect();
            const wr = wsEl.getBoundingClientRect();
            return {
              sidebarWidth: aside.getBoundingClientRect().width,
              titleBottom: tr.bottom,
              wsTop: wr.top,
              wsText: (wsEl.textContent || '').trim(),
              sidebarOverflow: aside.scrollWidth - aside.clientWidth,
            };
        })()""")
        assert sidebar_metrics is not None
        assert sidebar_metrics["sidebarWidth"] <= 225, f"Sidebar too wide: {sidebar_metrics}"
        assert sidebar_metrics["wsTop"] >= sidebar_metrics["titleBottom"] - 1, (
            f"Workspace label must sit on a 2nd line below title: {sidebar_metrics}"
        )
        assert sidebar_metrics["sidebarOverflow"] <= 1, f"Sidebar overflowed: {sidebar_metrics}"
        assert "pc:" in sidebar_metrics["wsText"]
        await eval_js("""(() => {
            const item = Array.from(document.querySelectorAll('.chat-sidebar__item, .conv-item, aside button'))
              .find(el => (el.textContent || '').includes('E2E Fork Parent'));
            item?.click();
        })()""")
        await wait_until("Boolean(document.querySelector('button[data-action=\"fork-chat\"]'))")

        # Click Fork on the first message
        await eval_js("document.querySelector('button[data-action=\"fork-chat\"]')?.click()")
        await wait_until("Boolean(document.querySelector('[data-testid=\"chat-fork-banner\"]'))")
        banner_txt = await eval_js(
            "document.querySelector('[data-testid=\"chat-fork-banner\"]')?.textContent || ''"
        )
        assert "Forked" in banner_txt

        # Verify P4.2 Second Opinion dialog opens from toolbar layout menu & shows LEAVES MACHINE badge on external opt-in
        await eval_js("document.querySelector('button[aria-label=\"Chat layout\"]')?.click()")
        await wait_until("Boolean(document.querySelector('button[data-action=\"second-opinion\"]'))")
        await eval_js("document.querySelector('button[data-action=\"second-opinion\"]')?.click()")
        await wait_until("Boolean(document.querySelector('dialog[data-testid=\"second-opinion-dialog\"][open]'))")
        await eval_js("""(() => {
            const dlg = document.querySelector('dialog[data-testid="second-opinion-dialog"]');
            const lbl = Array.from(dlg.querySelectorAll('label.gaming-toggle'))
              .find(l => (l.textContent || '').includes('Opt-in External Reviewer'));
            lbl?.querySelector('input[type="checkbox"]')?.click();
        })()""")
        await wait_until("Boolean(document.querySelector('[data-testid=\"external-leaves-machine-badge\"]'))")
        await eval_js(
            "document.querySelector('button[aria-label=\"Close Second Opinion\"]')?.click()"
        )

        # Verify P4.4 HITL Screen Capture & Annotation modal opens & closes cleanly
        await wait_until("Boolean(document.querySelector('button[data-action=\"capture-screen\"]'))")
        await eval_js("document.querySelector('button[data-action=\"capture-screen\"]')?.click()")
        await wait_until("Boolean(document.querySelector('dialog[data-testid=\"screen-capture-dialog\"][open]'))")
        await eval_js(
            "document.querySelector('button[aria-label=\"Close Screen Capture\"]')?.click()"
        )


@pytest.mark.skipif(
    not CHROMIUM_BIN or not (DIST_DIR / "index.html").exists(),
    reason="Chromium or dashboard/dist bundle unavailable",
)
@pytest.mark.asyncio
async def test_ui_e2e_undo_turn_checkpoint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Headless Chromium E2E: clicking 'Undo Turn' restores real git checkpoint and shows 'Undone'."""
    import subprocess

    import backend.agent.main as agent_main
    from backend.router.chat_store import ChatStore
    from backend.shared.models import ChatMessageRecord

    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    tracked = repo_dir / "app.py"

    def _setup_repo() -> str:
        subprocess.run(["git", "init"], cwd=str(repo_dir), check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo_dir), check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo_dir), check=True, capture_output=True)
        tracked.write_text("value = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "app.py"], cwd=str(repo_dir), check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo_dir), check=True, capture_output=True)
        sha = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=str(repo_dir), check=True, capture_output=True, text=True
        ).stdout.strip()
        tracked.write_text("value = 999\n", encoding="utf-8")
        return sha

    head_sha = await asyncio.to_thread(_setup_repo)

    monkeypatch.setattr(agent_main, "WORKSPACE_ROOT", str(repo_dir))
    monkeypatch.setattr(agent_main, "ENABLE_TOOLS", True)
    monkeypatch.setattr(agent_main, "AGENT_TOKEN", "")
    agent_port = _free_port()
    agent_server = uvicorn.Server(
        uvicorn.Config(agent_main.app, host="127.0.0.1", port=agent_port, log_level="error")
    )
    agent_task = asyncio.create_task(agent_server.serve())
    try:
        for _ in range(50):
            if agent_server.started:
                break
            await asyncio.sleep(0.05)

        async with _chromium_session(tmp_path) as (port, client, _cdp, eval_js, wait_until, app, _media_state):
            app.state.cluster.nodes["dual-rig"].agent_url = f"http://127.0.0.1:{agent_port}"
            app.state.cluster.nodes["dual-rig"].online = True

            c_resp = await client.post(
                f"http://127.0.0.1:{port}/api/chat/conversations",
                json={"title": "E2E Undo Turn", "exec_node": "dual-rig", "workspace_subpath": ""},
            )
            assert c_resp.status_code == 200
            conv_id = c_resp.json()["id"]

            store = ChatStore(tmp_path / "data" / "chats.db")
            store.add_message(
                ChatMessageRecord(
                    id="undo_u1", conversation_id=conv_id, role="user", content="Edit app.py", created_at=100.0
                )
            )
            store.add_message(
                ChatMessageRecord(
                    id="undo_a1",
                    conversation_id=conv_id,
                    role="assistant",
                    content="Updated app.py.",
                    meta={
                        "turn_checkpoint": {
                            "node_id": "dual-rig",
                            "workspace_subpath": "",
                            "head_sha": head_sha,
                            "stash_sha": "",
                            "existing_untracked": [],
                            "touched_files": ["app.py"],
                            "undone": False,
                        }
                    },
                    created_at=101.0,
                )
            )

            await eval_js("window.location.reload()")
            await wait_until(
                "Array.from(document.querySelectorAll('.chat-conv-item__btn')).some("
                "el => (el.textContent || '').includes('E2E Undo Turn'))"
            )
            await eval_js("""(() => {
                const btn = Array.from(document.querySelectorAll('.chat-conv-item__btn'))
                  .find(el => (el.textContent || '').includes('E2E Undo Turn'));
                btn?.click();
            })()""")
            await wait_until("Boolean(document.querySelector('[data-testid=\"undo-turn-btn\"]'))")
            await eval_js("document.querySelector('[data-testid=\"undo-turn-btn\"]')?.click()")
            await wait_until("Boolean(document.querySelector('[data-testid=\"undo-turn-done\"]'))")
            assert tracked.read_text(encoding="utf-8") == "value = 1\n"
    finally:
        agent_server.should_exit = True
        await agent_task


@pytest.mark.skipif(
    not CHROMIUM_BIN or not (DIST_DIR / "index.html").exists(),
    reason="Chromium or dashboard/dist bundle unavailable",
)
@pytest.mark.asyncio
async def test_ui_e2e_schedules_tab_workflow(tmp_path: Path) -> None:
    """Headless Chromium E2E: create schedule, toggle pause/resume, and open seeded run transcript."""
    async with _chromium_session(tmp_path) as (port, client, _cdp, eval_js, wait_until, app, _media_state):
        await eval_js("document.querySelector('button[aria-label=\"Schedules\"]')?.click()")
        await wait_until("Boolean(document.querySelector('[data-testid=\"schedule-new-btn\"]'))")

        await eval_js("document.querySelector('[data-testid=\"schedule-new-btn\"]')?.click()")
        await wait_until("Boolean(document.querySelector('[data-testid=\"schedule-create-form\"]'))")

        await eval_js("""(() => {
            const form = document.querySelector('[data-testid="schedule-create-form"]');
            const setVal = (el, v) => {
                const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
                Object.getOwnPropertyDescriptor(proto, 'value').set.call(el, v);
                el.dispatchEvent(new Event('input', { bubbles: true }));
                el.dispatchEvent(new Event('change', { bubbles: true }));
            };
            setVal(form.querySelector('input[placeholder="Morning Repo Digest"]'), 'E2E Nightly Digest');
            setVal(form.querySelector('textarea'), 'Summarize recent commits.');
            form.querySelector('[data-testid="schedule-submit-btn"]').click();
        })()""")
        await wait_until(
            "(document.querySelector('section[aria-label=\"Scheduled tasks\"]')?.textContent || '').includes('E2E Nightly Digest')"
        )

        # Toggle pause/resume on the created schedule
        tasks = (await client.get(f"http://127.0.0.1:{port}/api/schedules")).json()
        assert len(tasks) == 1
        tid = tasks[0]["id"]
        assert tasks[0]["enabled"] is True

        await eval_js(f"document.querySelector('[data-testid=\"schedule-toggle-{tid}\"]')?.click()")
        await wait_until(
            f"(document.querySelector('[data-testid=\"schedule-row-{tid}\"]')?.textContent || '').includes('Paused')"
        )

        # Seed a conversation + run and click Open Transcript to navigate into Agent Chat
        conv_res = await client.post(
            f"http://127.0.0.1:{port}/api/chat/conversations",
            json={"title": "E2E Schedule Transcript"},
        )
        conv_id = conv_res.json()["id"]
        app.state.schedule_store.create_run(tid, status="succeeded", conversation_id=conv_id)

        await eval_js(
            f"document.querySelector('[data-testid=\"schedule-row-{tid}\"] button[aria-expanded]')?.click()"
        )
        await wait_until("Boolean(document.querySelector('[data-testid=\"schedule-open-transcript\"]'))")
        await eval_js("document.querySelector('[data-testid=\"schedule-open-transcript\"]')?.click()")
        await wait_until(
            "document.querySelector('button[aria-label=\"Agent Chat\"]')?.getAttribute('aria-selected') === 'true'"
        )


@pytest.mark.asyncio
async def test_ui_v081_logs_services_shortcuts_and_1280px_fit(tmp_path: Path) -> None:
    """Headless Chromium E2E: Settings logs/services viewer, ? shortcuts dialog, nav ArrowDown, and 1280px table fit."""
    async with _chromium_session(tmp_path) as (_port, _client, cdp, eval_js, wait_until, _app, _media_state):
        # Enforce 1280x800 viewport for zero-horizontal-overflow assertions
        await cdp(
            "Emulation.setDeviceMetricsOverride",
            {"width": 1280, "height": 800, "deviceScaleFactor": 1, "mobile": False},
        )

        # 1. Context-aware Chat empty state should render cleanly
        await wait_until("Boolean(document.querySelector('[data-testid=\"chat-empty-state\"]'))")

        # 2. Press '?' outside an input to open KeyboardShortcutsDialog, then close with Escape
        await eval_js("document.body.focus()")
        await eval_js(
            "window.dispatchEvent(new KeyboardEvent('keydown', { key: '?', bubbles: true }))"
        )
        await wait_until("Boolean(document.querySelector('dialog[open]'))")
        dialog_text = await eval_js("document.querySelector('dialog[open]')?.textContent || ''")
        assert "Keyboard Shortcuts" in dialog_text
        await eval_js("document.querySelector('dialog[open]')?.close()")
        await wait_until("!document.querySelector('dialog[open]')")

        # 3. ArrowDown on vertical nav rail moves focus to next tab button
        focused_after_arrow = await eval_js("""(() => {
            const tablist = document.querySelector('[role="tablist"]');
            const tabs = Array.from(tablist.querySelectorAll('[role="tab"]'));
            tabs[0].focus();
            tabs[0].dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowDown', bubbles: true }));
            return document.activeElement?.getAttribute('aria-label') || '';
        })()""")
        assert focused_after_arrow and focused_after_arrow != "Agent Chat", focused_after_arrow

        # 4. Open Settings -> Services & Logs and verify Live System Logs & Services UI
        await eval_js("document.querySelector('button[aria-label=\"Settings\"]')?.click()")
        await wait_until("Boolean(document.querySelector('dialog[open]'))")
        await eval_js("""(() => {
            const tabs = Array.from(document.querySelectorAll('dialog[open] [role="tab"]'));
            const sec = tabs.find(t => (t.textContent || '').includes('Services & Logs'));
            sec?.click();
        })()""")
        await wait_until(
            "(document.querySelector('dialog[open]')?.textContent || '').includes('System Logs')"
        )
        await wait_until(
            "(document.querySelector('dialog[open]')?.textContent || '').includes('Background Services')"
        )
        await eval_js("document.querySelector('dialog[open]')?.close()")
        await wait_until("!document.querySelector('dialog[open]')")

        # 5. Zero horizontal overflow at 1280x800 across Overview, Models, Schedules, MCP, Skills
        for label in ("Overview", "Models & Aliases", "Schedules", "MCP Servers", "Skills Library"):
            await eval_js(f"document.querySelector('button[aria-label=\"{label}\"]')?.click()")
            await wait_until(
                f"document.querySelector('button[aria-label=\"{label}\"]')?.getAttribute('aria-selected') === 'true'"
            )
            overflow = await eval_js("""(() => {
                const docOverflow = document.documentElement.scrollWidth - document.documentElement.clientWidth;
                const tables = Array.from(document.querySelectorAll('.table-wrapper')).filter(el => el.offsetParent !== null);
                const bad = tables
                    .map(el => ({ cls: el.className, diff: el.scrollWidth - el.clientWidth }))
                    .filter(x => x.diff > 1);
                return { docOverflow, bad };
            })()""")
            assert overflow["docOverflow"] <= 1, f"{label} doc overflow: {overflow}"
            assert not overflow["bad"], f"{label} table overflow: {overflow['bad']}"


@pytest.mark.skipif(
    not CHROMIUM_BIN or not (DIST_DIR / "index.html").exists(),
    reason="Headless Chromium or built dashboard/dist not present",
)
@pytest.mark.asyncio
async def test_ui_v092_long_context_kv_profiler_e2e(tmp_path: Path) -> None:
    """Headless Chromium E2E: Settings -> Benchmarks -> Long-Context & KV Profiler tabs, visuals & 1280px fit."""
    async with _chromium_session(tmp_path) as (_port, _client, cdp, eval_js, wait_until, app, _media_state):
        await cdp(
            "Emulation.setDeviceMetricsOverride",
            {"width": 1280, "height": 800, "deviceScaleFactor": 1, "mobile": False},
        )

        # Seed a real KvBenchReport + profile in SQLite WAL so history & views render real data
        from backend.shared.models import (
            KvBenchProfileSummary,
            KvBenchReport,
            KvBenchRungResult,
            KvNeedleCheck,
        )

        seeded_rung = KvBenchRungResult(
            node_id="pc",
            engine="llamacpp",
            model="Qwen2.5-14B-Instruct-Q4_K_M.gguf",
            recipe_label="q8_0/q8_0 (vram)",
            target_ctx=32768,
            exact_prompt_tokens=32700,
            status="ok",
            cold_ttft_ms=14200.0,
            pp_tok_s=2302.8,
            tg_tok_s=48.4,
            kv_supported=True,
            kv_save_ms=410.0,
            kv_restore_ms=390.0,
            warm_ttft_ms=180.0,
            total_resume_ms=570.0,
            speedup_x=24.9,
            kv_blob_bytes=420 * 1024 * 1024,
            nvme_read_mb_s=1076.9,
            cold_disk_applied=True,
            vram_peak_mb=18400.0,
            vram_floor_mb=1100.0,
            vram_evicted_confirmed=True,
            needles=[
                KvNeedleCheck(depth_pct=10, expected="N1", matched=True),
                KvNeedleCheck(depth_pct=50, expected="N2", matched=True),
                KvNeedleCheck(depth_pct=90, expected="N3", matched=True),
            ],
            needles_passed=3,
            needles_total=3,
            negative_ctrl_passed=True,
        )
        seeded_profile = KvBenchProfileSummary(
            node_id="pc",
            engine="llamacpp",
            model="Qwen2.5-14B-Instruct-Q4_K_M.gguf",
            recipe_label="q8_0/q8_0 (vram)",
            max_fit_ctx=32768,
            kv_mb_per_1k_tokens=12.8,
            pp_tok_s=2302.8,
            tg_tok_s=48.4,
            peak_vram_mb=18400.0,
            recall_pct=100.0,
            updated_at=time.time(),
        )
        seeded_report = KvBenchReport(
            id="kvbench-e2e-092",
            timestamp=time.time(),
            node_id="pc",
            preset="ceiling",
            run_nonce="deadbeef1234",
            splitch_version="0.92.0",
            engine_build="b13844",
            gpu_name="RTX 4090",
            rungs=[seeded_rung],
            profiles=[seeded_profile],
            recommended_recipe="q8_0/q8_0 (vram)",
        )
        await app.state.cluster.trace_store.save_kv_bench_run(seeded_report)
        await app.state.cluster.trace_store.upsert_bench_profile(seeded_profile)

        # Open Settings -> Benchmarks -> Long-Context & KV Profiler (8k–1M)
        await eval_js("document.querySelector('button[aria-label=\"Settings\"]')?.click()")
        await wait_until("Boolean(document.querySelector('dialog[open]'))")
        await eval_js("""(() => {
            const tabs = Array.from(document.querySelectorAll('dialog[open] [role="tab"]'));
            const b = tabs.find(t => (t.textContent || '').includes('Benchmarks'));
            b?.click();
        })()""")
        await wait_until(
            "(document.querySelector('dialog[open]')?.textContent || '').includes('Long-Context & KV Profiler')"
        )
        await eval_js("""(() => {
            const tabs = Array.from(document.querySelectorAll('dialog[open] [role="tab"]'));
            const kv = tabs.find(t => (t.textContent || '').includes('Long-Context & KV Profiler'));
            kv?.click();
        })()""")
        await wait_until(
            "(document.querySelector('dialog[open]')?.textContent || '').includes('kvbench-e2e-092')"
        )

        # Inspect seeded receipt and verify all 3 views (Console, Matrix, Compare)
        await eval_js("""(() => {
            const btns = Array.from(document.querySelectorAll('dialog[open] button'));
            const insp = btns.find(b => (b.textContent || '').trim() === 'Inspect');
            insp?.click();
        })()""")
        await wait_until(
            "(document.querySelector('dialog[open]')?.textContent || '').includes('24.9x')"
        )

        for view_label in ("Scaling & Break-Even Curves", "Decision Matrix", "Live Telemetry & VRAM Cliff"):
            await eval_js(f"""(() => {{
                const tabs = Array.from(document.querySelectorAll('dialog[open] [role="tab"]'));
                const v = tabs.find(t => (t.textContent || '').includes({json.dumps(view_label)}));
                v?.click();
            }})()""")
            await asyncio.sleep(0.1)

        overflow = await eval_js("""(() => {
            const dlg = document.querySelector('dialog[open]');
            return dlg ? (dlg.scrollWidth - dlg.clientWidth) : 0;
        })()""")
        assert overflow <= 2, f"Settings KV Profiler horizontal overflow at 1280px: {overflow}"

