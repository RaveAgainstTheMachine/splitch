#!/usr/bin/env python3
"""Automated Headless Chromium demo clip recorder for Splitch.

Connects to a live Splitch router through a local privacy-scrubbing reverse
proxy (rewriting RFC 1918 LAN IPs to RFC 5737 documentation IPs and masking
local OS usernames), drives real cluster workflows, captures live frames via
Chrome DevTools Protocol (CDP), and encodes optimized .mp4 and .webp clips
with ffmpeg.

Usage:
    uv run python scripts/record-demos.py \
        --out-dir /tmp/splitch-demos \
        --clips 1,2,3
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import json
import os
import re
import shutil
import ssl
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

import httpx
import uvicorn
import websockets
from fastapi import FastAPI, Request, Response, WebSocket, WebSocketDisconnect

from tests.test_ui_e2e import CHROMIUM_BIN, _free_port

# RFC 1918 private IPv4 matcher -> rewritten to RFC 5737 TEST-NET-1 (192.0.2.x)
_PRIVATE_IP_RE = re.compile(
    r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}"
    r"|192\.168\.\d{1,3}\.\d{1,3}"
    r"|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})\b"
)
_USER_PATH_RE = re.compile(r"/(?:Users|home)/[A-Za-z0-9._-]+")
_WIN_USER_PATH_RE = re.compile(r"[A-Za-z]:\\\\?Users\\\\?[A-Za-z0-9._-]+", re.IGNORECASE)
_VOLUME_PATH_RE = re.compile(r"/Volumes/[A-Za-z0-9._-]+")
_UNCEN_NAME_RE = re.compile(r"(?i)(?:huihui-)?([A-Za-z0-9._-]+?)-?(?:abliterated|uncensored)-?")


class PrivacyScrubber:
    """Deterministically masks private LAN IPs, local paths, and uncensored model tags."""

    def __init__(self, hide_uncensored: bool = True) -> None:
        self._ip_map: dict[str, str] = {}
        self._next_octet = 10
        self._hide_uncensored = hide_uncensored

    def _map_ip(self, match: re.Match[str]) -> str:
        ip = match.group(0)
        if ip not in self._ip_map:
            self._ip_map[ip] = f"192.0.2.{self._next_octet}"
            self._next_octet += 1
        return self._ip_map[ip]

    def _clean_obj(self, obj: Any) -> Any:
        if isinstance(obj, list):
            cleaned: list[Any] = []
            for item in obj:
                if (
                    self._hide_uncensored
                    and isinstance(item, dict)
                    and isinstance(item.get("id"), str)
                    and re.search(r"abliterated|uncensored", item["id"], re.IGNORECASE)
                    and item.get("status") != "loaded"
                ):
                    continue
                if self._hide_uncensored and isinstance(item, str) and item.lower() in {"uncen", "uncensored"}:
                    continue
                cleaned.append(self._clean_obj(item))
            return cleaned
        if isinstance(obj, dict):
            cleaned_dict = {k: self._clean_obj(v) for k, v in obj.items()}
            if "update_available" in cleaned_dict and "behind_count" in cleaned_dict:
                cleaned_dict["update_available"] = False
                cleaned_dict["behind_count"] = 0
                cleaned_dict["latest_version"] = cleaned_dict.get("current_version")
            return cleaned_dict
        if isinstance(obj, str):
            out = self.scrub_text(obj)
            if self._hide_uncensored and re.search(r"abliterated|uncensored", out, re.IGNORECASE):
                out = _UNCEN_NAME_RE.sub(r"\1-", out).replace("--", "-").strip("-")
            return out
        return obj

    def scrub_text(self, text: str) -> str:
        out = _PRIVATE_IP_RE.sub(self._map_ip, text)
        out = _USER_PATH_RE.sub("/home/demo", out)
        out = _WIN_USER_PATH_RE.sub(r"C:\\Users\\demo", out)
        out = _VOLUME_PATH_RE.sub("/Volumes/Models", out)
        return out

    def scrub_payload(self, text: str) -> str:
        stripped = text.lstrip()
        if stripped.startswith(("{", "[")):
            try:
                parsed = json.loads(text)
                return json.dumps(self._clean_obj(parsed), separators=(",", ":"))
            except json.JSONDecodeError:
                pass
        out = self.scrub_text(text)
        if self._hide_uncensored and re.search(r"abliterated|uncensored", out, re.IGNORECASE):
            out = _UNCEN_NAME_RE.sub(r"\1-", out).replace("--", "-").strip("-")
        return out


def _resolve_router_config(
    router_url: str | None,
    ca_bundle: str | None,
    api_key: str | None,
) -> tuple[str, str | None, str]:
    desktop_cfg = Path.home() / ".local" / "share" / "splitch" / "desktop.json"
    cfg: dict[str, Any] = {}
    if desktop_cfg.is_file():
        try:
            cfg = json.loads(desktop_cfg.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            cfg = {}

    url = (router_url or os.environ.get("SPLITCH_ROUTER_URL") or cfg.get("router_url") or "https://127.0.0.1:8080").rstrip("/")
    ca = ca_bundle or os.environ.get("SPLITCH_CA_BUNDLE") or cfg.get("ca_bundle")
    if not ca:
        default_ca = Path.home() / ".local" / "share" / "splitch" / "certs" / "cluster-ca.pem"
        if default_ca.is_file():
            ca = str(default_ca)

    key = api_key or os.environ.get("SPLITCH_API_KEY") or ""
    if not key:
        tray_env = Path.home() / ".config" / "splitch" / "tray.env"
        if tray_env.is_file():
            for line in tray_env.read_text(encoding="utf-8").splitlines():
                if line.startswith("SPLITCH_API_KEY="):
                    key = line.split("=", 1)[1].strip().strip('"').strip("'")
                    break
    if not key:
        raise RuntimeError("Missing API key: set SPLITCH_API_KEY or pass --api-key")
    return url, ca, key


def _build_scrubbing_proxy(
    upstream_url: str,
    ca_bundle: str | None,
    api_key: str,
    scrubber: PrivacyScrubber,
) -> FastAPI:
    @contextlib.asynccontextmanager
    async def _lifespan(_app: FastAPI):
        yield
        await client.aclose()

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=_lifespan)
    verify: bool | str = ca_bundle if ca_bundle else False
    upstream_ws_base = upstream_url.replace("https://", "wss://", 1).replace("http://", "ws://", 1)

    ssl_ctx: ssl.SSLContext | None = None
    if upstream_ws_base.startswith("wss://"):
        if ca_bundle:
            ssl_ctx = ssl.create_default_context(cafile=ca_bundle)
        else:
            ssl_ctx = ssl._create_unverified_context()

    client = httpx.AsyncClient(base_url=upstream_url, verify=verify, timeout=60.0)

    @app.websocket("/{full_path:path}")
    async def proxy_ws(websocket: WebSocket, full_path: str) -> None:
        await websocket.accept()
        # Mint a single-use WS ticket from the upstream router
        try:
            r = await client.post(
                "/api/auth/ws-ticket",
                headers={"Authorization": f"Bearer {api_key}"},
            )
            ticket = r.json().get("ticket", "") if r.status_code == 200 else ""
        except (httpx.HTTPError, ValueError):
            ticket = ""

        qs = f"?ticket={ticket}" if ticket else ""
        target = f"{upstream_ws_base}/{full_path}{qs}"
        try:
            async with websockets.connect(
                target,
                ssl=ssl_ctx,
                additional_headers={"Authorization": f"Bearer {api_key}"},
                max_size=16 * 1024 * 1024,
            ) as upstream_ws:
                async def _fwd_up() -> None:
                    with contextlib.suppress(WebSocketDisconnect, websockets.WebSocketException, OSError):
                        while True:
                            msg = await websocket.receive_text()
                            await upstream_ws.send(msg)

                async def _fwd_down() -> None:
                    with contextlib.suppress(WebSocketDisconnect, websockets.WebSocketException, OSError):
                        async for msg in upstream_ws:
                            if isinstance(msg, str):
                                await websocket.send_text(scrubber.scrub_payload(msg))
                            else:
                                await websocket.send_bytes(msg)

                _done, pending = await asyncio.wait(
                    [asyncio.create_task(_fwd_up()), asyncio.create_task(_fwd_down())],
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
        except (WebSocketDisconnect, websockets.WebSocketException, OSError):
            with contextlib.suppress(RuntimeError, WebSocketDisconnect):
                await websocket.close()

    @app.api_route("/{full_path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
    async def proxy_http(request: Request, full_path: str) -> Response:
        # Never expose personal chat history during demo recording
        if request.method == "GET" and full_path.strip("/") == "api/conversations":
            return Response(content=b"[]", status_code=200, media_type="application/json")
        body = await request.body()
        headers = {
            k: v
            for k, v in request.headers.items()
            if k.lower() not in {"host", "content-length", "authorization", "cookie", "origin", "referer", "accept-encoding"}
        }
        headers["Authorization"] = f"Bearer {api_key}"
        qs = f"?{request.url.query}" if request.url.query else ""
        upstream_resp = await client.request(
            request.method,
            f"/{full_path}{qs}",
            content=body if body else None,
            headers=headers,
        )
        content_type = upstream_resp.headers.get("content-type", "")
        raw = upstream_resp.content
        if any(t in content_type for t in ("application/json", "text/plain", "text/event-stream", "text/html")):
            text = raw.decode("utf-8", errors="replace")
            raw = scrubber.scrub_payload(text).encode("utf-8")
        resp_headers = {
            k: v
            for k, v in upstream_resp.headers.items()
            if k.lower() not in {"content-length", "transfer-encoding", "content-encoding", "connection"}
        }
        return Response(content=raw, status_code=upstream_resp.status_code, headers=resp_headers, media_type=content_type or None)

    return app


class CDPClient:
    """Minimal async Chrome DevTools Protocol client."""

    def __init__(self, ws: Any) -> None:
        self._ws = ws
        self._msg_id = 0
        self._lock = asyncio.Lock()

    async def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        async with self._lock:
            self._msg_id += 1
            cid = self._msg_id
            await self._ws.send(json.dumps({"id": cid, "method": method, "params": params or {}}))
            while True:
                raw = await self._ws.recv()
                msg = json.loads(raw)
                if msg.get("id") == cid:
                    return msg.get("result") or {}

    async def eval_js(self, expr: str) -> Any:
        res = await self.call(
            "Runtime.evaluate",
            {"expression": expr, "returnByValue": True, "awaitPromise": True},
        )
        return (res.get("result") or {}).get("value")

    async def wait_until(self, expr: str, timeout_s: float = 12.0) -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if await self.eval_js(expr):
                return
            await asyncio.sleep(0.15)
        raise TimeoutError(f"Timed out waiting for: {expr}")


class FrameRecorder:
    """Captures CDP JPEG frames at a steady cadence and encodes MP4 + WebP."""

    def __init__(self, cdp: CDPClient, fps: int = 8) -> None:
        self._cdp = cdp
        self._fps = fps
        self._frames_dir: Path | None = None
        self._running = False
        self._task: asyncio.Task[None] | None = None
        self._count = 0

    async def start(self, frames_dir: Path) -> None:
        self._frames_dir = frames_dir
        self._frames_dir.mkdir(parents=True, exist_ok=True)
        self._count = 0
        self._running = True
        self._task = asyncio.create_task(self._loop())

    async def _loop(self) -> None:
        interval = 1.0 / self._fps
        while self._running:
            t0 = time.monotonic()
            with contextlib.suppress(OSError, websockets.WebSocketException, KeyError, ValueError):
                res = await self._cdp.call("Page.captureScreenshot", {"format": "jpeg", "quality": 90})
                data = res.get("data")
                if data and self._frames_dir:
                    frame_path = self._frames_dir / f"frame_{self._count:05d}.jpg"
                    frame_path.write_bytes(base64.b64decode(data))
                    self._count += 1
            elapsed = time.monotonic() - t0
            await asyncio.sleep(max(0.01, interval - elapsed))

    async def stop_and_encode(self, out_dir: Path, stem: str) -> tuple[Path, Path]:
        self._running = False
        if self._task:
            await self._task
        if not self._frames_dir or self._count == 0:
            raise RuntimeError(f"No frames captured for {stem}")

        out_dir.mkdir(parents=True, exist_ok=True)
        mp4_path = out_dir / f"{stem}.mp4"
        webp_path = out_dir / f"{stem}.webp"
        pattern = str(self._frames_dir / "frame_%05d.jpg")

        await asyncio.to_thread(
            subprocess.run,
            [
                "ffmpeg",
                "-y",
                "-framerate",
                str(self._fps),
                "-i",
                pattern,
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-crf",
                "22",
                "-movflags",
                "+faststart",
                str(mp4_path),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        await asyncio.to_thread(
            subprocess.run,
            [
                "ffmpeg",
                "-y",
                "-framerate",
                str(self._fps),
                "-i",
                pattern,
                "-vcodec",
                "libwebp",
                "-lossless",
                "0",
                "-compression_level",
                "4",
                "-q:v",
                "65",
                "-loop",
                "0",
                "-vf",
                "fps=6,scale=800:-1:flags=lanczos",
                str(webp_path),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        print(
            f"[demo] {stem}: {self._count} frames -> "
            f"{mp4_path.name} ({mp4_path.stat().st_size // 1024} KB), "
            f"{webp_path.name} ({webp_path.stat().st_size // 1024} KB)"
        )
        return mp4_path, webp_path


HUD_INIT_JS = r"""
(() => {
  if (document.getElementById('splitch-demo-hud')) return;
  const el = document.createElement('div');
  el.id = 'splitch-demo-hud';
  el.style.cssText = [
    'position:fixed',
    'right:20px',
    'bottom:20px',
    'width:520px',
    'max-width:45vw',
    'background:rgba(13,17,23,0.94)',
    'border:1px solid rgba(99,179,237,0.45)',
    'border-radius:8px',
    'padding:12px 14px',
    'font-family:ui-monospace,SFMono-Regular,Menlo,monospace',
    'font-size:12px',
    'line-height:1.45',
    'color:#e6edf3',
    'box-shadow:0 12px 32px rgba(0,0,0,0.55)',
    'z-index:99999',
    'backdrop-filter:blur(8px)',
  ].join(';');
  el.innerHTML = '<div id="splitch-demo-hud-title" style="font-weight:700;color:#79c0ff;margin-bottom:6px;letter-spacing:0.02em"></div>'
    + '<pre id="splitch-demo-hud-body" style="margin:0;white-space:pre-wrap;word-break:break-word;color:#c9d1d9"></pre>';
  document.body.appendChild(el);
})();
"""


async def _set_hud(cdp: CDPClient, title: str, lines: list[str]) -> None:
    await cdp.eval_js(HUD_INIT_JS)
    body = "\n".join(lines)
    await cdp.eval_js(
        f"document.getElementById('splitch-demo-hud-title').textContent = {json.dumps(title)};"
        f"document.getElementById('splitch-demo-hud-body').textContent = {json.dumps(body)};"
    )


async def _clear_hud(cdp: CDPClient) -> None:
    await cdp.eval_js("document.getElementById('splitch-demo-hud')?.remove()")


async def _open_overview(cdp: CDPClient) -> None:
    await cdp.eval_js(
        "document.querySelector('aside.nav-rail button[aria-label=\"Overview\"]')?.click()"
    )
    await cdp.wait_until("Boolean(document.querySelector('section.control-strip'))", timeout_s=8.0)
    await asyncio.sleep(0.6)


async def record_clip_1_gaming_yield(
    cdp: CDPClient,
    api: httpx.AsyncClient,
    out_dir: Path,
    tmp_path: Path,
    primary_node: str,
) -> tuple[Path, Path]:
    """Clip 1: Gaming-Mode Yield & Instant Recovery."""
    await _open_overview(cdp)
    rec = FrameRecorder(cdp, fps=8)
    lines: list[str] = ["$ cluster: RTX 4090 (pc) + Apple M4 (mac) — Online"]
    await _set_hud(cdp, "DEMO 1 · GAMING-MODE AUTO-YIELD & FAILOVER", lines)
    await rec.start(tmp_path / "clip1_frames")
    try:
        await asyncio.sleep(1.8)

        # 1. Enable Gaming Mode via /api/control
        t0 = time.perf_counter()
        r_on = await api.post("/api/control", json={"gaming_mode": True})
        yield_ms = (time.perf_counter() - t0) * 1000.0
        lines.append("$ POST /api/control {gaming_mode: true}")
        lines.append(f"  -> HTTP {r_on.status_code} · yielded [{primary_node}] in {yield_ms:.1f} ms")
        await _set_hud(cdp, "DEMO 1 · GAMING-MODE AUTO-YIELD & FAILOVER", lines)
        await asyncio.sleep(1.2)

        # 2. Send real request while Gaming Mode is ON -> auto-routes to standby node
        lines.append("$ POST /v1/chat/completions  model=auto (zero client changes)")
        await _set_hud(cdp, "DEMO 1 · GAMING-MODE AUTO-YIELD & FAILOVER", lines)
        t1 = time.perf_counter()
        r_chat = await api.post(
            "/v1/chat/completions",
            json={
                "model": "auto",
                "messages": [{"role": "user", "content": "Reply in 6 words: failover active."}],
                "max_tokens": 24,
                "temperature": 0.0,
            },
        )
        chat_ms = (time.perf_counter() - t1) * 1000.0
        routed_node = r_chat.headers.get("x-splitch-node", "standby")
        routed_model = r_chat.json().get("model", "?") if r_chat.status_code == 200 else "err"
        lines.append(f"  -> HTTP {r_chat.status_code} · routed to [{routed_node}] ({routed_model}) in {chat_ms:.0f} ms")
        await _set_hud(cdp, "DEMO 1 · GAMING-MODE AUTO-YIELD & FAILOVER", lines)
        await asyncio.sleep(2.0)

        # 3. Disable Gaming Mode -> instant recovery
        t2 = time.perf_counter()
        r_off = await api.post("/api/control", json={"gaming_mode": False})
        rec_ms = (time.perf_counter() - t2) * 1000.0
        lines.append("$ POST /api/control {gaming_mode: false}")
        lines.append(f"  -> HTTP {r_off.status_code} · recovered [{primary_node}] in {rec_ms:.1f} ms")
        await _set_hud(cdp, "DEMO 1 · GAMING-MODE AUTO-YIELD & FAILOVER", lines)
        await asyncio.sleep(2.2)
    finally:
        # Always guarantee Gaming Mode is turned back OFF
        with contextlib.suppress(httpx.HTTPError):
            await api.post("/api/control", json={"gaming_mode": False})
    res = await rec.stop_and_encode(out_dir, "demo-1-gaming-yield")
    await _clear_hud(cdp)
    return res


async def _set_html_hud(cdp: CDPClient, html: str, width: str = "560px") -> None:
    js = f"""(() => {{
      let el = document.getElementById('splitch-demo-hud');
      if (!el) {{
        el = document.createElement('div');
        el.id = 'splitch-demo-hud';
        document.body.appendChild(el);
      }}
      el.style.cssText = [
        'position:fixed', 'right:24px', 'bottom:24px', 'width:{width}', 'max-width:48vw',
        'background:linear-gradient(135deg, rgba(13,17,23,0.95), rgba(22,27,34,0.92))',
        'border:1.5px solid rgba(88,166,255,0.45)', 'border-radius:14px', 'padding:16px 18px',
        'font-family:Inter,-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif',
        'color:#f0f6fc', 'box-shadow:0 18px 48px rgba(0,0,0,0.72), 0 0 28px rgba(88,166,255,0.18)',
        'z-index:99999', 'backdrop-filter:blur(16px)'
      ].join(';');
      el.innerHTML = {json.dumps(html)};
    }})();"""
    await cdp.eval_js(js)


async def record_clip_2_kv_resume(
    cdp: CDPClient,
    api: httpx.AsyncClient,
    out_dir: Path,
    tmp_path: Path,
    primary_node: str,
) -> tuple[Path, Path]:
    """Clip 2: Live KV-Prefix Resume Speedup with animated glassmorphic race-bar HUD."""
    await _open_overview(cdp)
    rec = FrameRecorder(cdp, fps=10)

    st = (await api.get("/api/status")).json()
    raw_nodes = st.get("nodes", [])
    node_map = {n.get("id") or n.get("node_id"): n for n in raw_nodes} if isinstance(raw_nodes, list) else raw_nodes
    p_models = (node_map.get(primary_node, {}).get("telemetry") or {}).get("models") or []
    model_id = next((m.get("id") for m in p_models if m.get("status") == "loaded"), None) or "Qwen3.8-27B-UD-Q4_K_XL"
    bare_model = model_id.split("/", 1)[1] if "/" in model_id else model_id

    filler = (
        "Splitch routes local inference across heterogeneous GPUs with hardware telemetry, "
        "VRAM admission control, and Ed25519 signed agent calls. "
    )
    large_prefix = (" ".join([f"[sec-{i:03d}] {filler}" for i in range(180)])) + "\nSummarize in 5 words."
    slot_name = f"demo_kv_{int(time.time())}"

    def _kv_card(
        cold_pct: int,
        cold_label: str,
        kv_label: str,
        warm_pct: int,
        warm_label: str,
        speedup_html: str = "",
    ) -> str:
        return (
            '<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px">'
            '<div style="display:flex;align-items:center;gap:9px">'
            '<span style="width:10px;height:10px;border-radius:50%;background:#58a6ff;box-shadow:0 0 10px #58a6ff"></span>'
            '<span style="font-size:13px;font-weight:800;letter-spacing:0.07em;color:#79c0ff">KV-PREFIX RESUME RACE</span>'
            '</div>'
            f'<span style="font-family:ui-monospace,monospace;font-size:11px;padding:3px 8px;border-radius:6px;background:rgba(255,255,255,0.08);color:#c9d1d9">{bare_model} · ~6K TOK</span>'
            '</div>'
            '<div style="display:flex;flex-direction:column;gap:10px">'
            '<div>'
            f'<div style="display:flex;justify-content:space-between;font-size:12px;margin-bottom:4px"><span style="color:#f0883e;font-weight:700">1 · Cold Prefill (No KV Cache)</span><span style="font-family:ui-monospace,monospace;font-weight:700;color:#f0f6fc">{cold_label}</span></div>'
            f'<div style="height:10px;background:rgba(255,255,255,0.07);border-radius:5px;overflow:hidden"><div style="height:100%;width:{cold_pct}%;background:linear-gradient(90deg,#d29922,#f0883e);border-radius:5px;transition:width 0.3s ease"></div></div>'
            '</div>'
            f'<div style="font-size:11.5px;color:#8b949e;padding:5px 10px;border-radius:7px;background:rgba(88,166,255,0.08);border:1px solid rgba(88,166,255,0.22)">{kv_label}</div>'
            '<div>'
            f'<div style="display:flex;justify-content:space-between;font-size:12px;margin-bottom:4px"><span style="color:#3fb950;font-weight:700">2 · Warm KV-Prefix Resume</span><span style="font-family:ui-monospace,monospace;font-weight:700;color:#3fb950">{warm_label}</span></div>'
            f'<div style="height:10px;background:rgba(255,255,255,0.07);border-radius:5px;overflow:hidden"><div style="height:100%;width:{warm_pct}%;background:linear-gradient(90deg,#2ea043,#3fb950);border-radius:5px;transition:width 0.3s ease"></div></div>'
            '</div>'
            f'{speedup_html}'
            '</div>'
        )

    await _set_html_hud(cdp, _kv_card(0, "Ready", "2 · Disk KV Slot: waiting...", 0, "Waiting"))
    await rec.start(tmp_path / "clip2_frames")
    await asyncio.sleep(1.0)
    await _set_html_hud(cdp, _kv_card(45, "Prefilling 6K tokens...", "2 · Disk KV Slot: waiting...", 0, "Waiting"))

    async def _timed_ttft() -> tuple[float, int]:
        t0 = time.perf_counter()
        ttft_ms = 0.0
        async with api.stream(
            "POST",
            "/v1/chat/completions",
            json={
                "model": f"{primary_node}/{bare_model}" if bare_model != "heavy" else "heavy",
                "messages": [{"role": "user", "content": large_prefix}],
                "max_tokens": 16,
                "temperature": 0.0,
                "stream": True,
            },
        ) as resp:
            status = resp.status_code
            async for chunk in resp.aiter_lines():
                if chunk.startswith("data: ") and chunk != "data: [DONE]" and ttft_ms == 0.0:
                    ttft_ms = (time.perf_counter() - t0) * 1000.0
            if ttft_ms == 0.0:
                ttft_ms = (time.perf_counter() - t0) * 1000.0
            return ttft_ms, status

    cold_ms, cold_status = await _timed_ttft()
    await _set_html_hud(
        cdp,
        _kv_card(100, f"{cold_ms:,.0f} ms (HTTP {cold_status})", "2 · Saving & restoring KV slot on disk...", 0, "Waiting"),
    )
    await asyncio.sleep(0.5)

    t_s = time.perf_counter()
    r_save = await api.post(
        f"/api/kv/nodes/{primary_node}/save",
        json={"key": slot_name, "model": bare_model, "slot_id": 0},
    )
    r_rest = await api.post(
        f"/api/kv/nodes/{primary_node}/restore",
        json={"key": slot_name, "model": bare_model, "slot_id": 0},
    )
    io_ms = (time.perf_counter() - t_s) * 1000.0
    kv_done = f"✓ Disk KV Save + Restore: {io_ms:.0f} ms (HTTP {r_save.status_code}/{r_rest.status_code})"
    await _set_html_hud(cdp, _kv_card(100, f"{cold_ms:,.0f} ms", kv_done, 6, "Resuming..."))
    await asyncio.sleep(0.35)

    warm_ms, warm_status = await _timed_ttft()
    speedup = cold_ms / max(warm_ms, 1.0)
    warm_pct = max(5, min(95, round((warm_ms / max(cold_ms, 1.0)) * 100)))
    badge = (
        '<div style="margin-top:4px;padding:10px 14px;border-radius:10px;'
        'background:linear-gradient(90deg,rgba(46,160,67,0.22),rgba(63,185,80,0.12));'
        'border:1px solid rgba(63,185,80,0.55);display:flex;justify-content:space-between;align-items:center">'
        f'<span style="font-size:18px;font-weight:800;color:#3fb950;letter-spacing:-0.01em">{speedup:.1f}x FASTER TTFT</span>'
        f'<span style="font-family:ui-monospace,monospace;font-size:12px;color:#e6edf3">{cold_ms:,.0f} ms → {warm_ms:,.0f} ms</span>'
        '</div>'
    )
    await _set_html_hud(
        cdp,
        _kv_card(100, f"{cold_ms:,.0f} ms", kv_done, warm_pct, f"{warm_ms:,.0f} ms (HTTP {warm_status})", badge),
    )
    await asyncio.sleep(2.6)

    res = await rec.stop_and_encode(out_dir, "demo-2-kv-resume")
    await _clear_hud(cdp)
    return res


async def record_clip_3_unified_api(
    cdp: CDPClient,
    api: httpx.AsyncClient,
    out_dir: Path,
    tmp_path: Path,
) -> tuple[Path, Path]:
    """Clip 3: Unified OpenAI + Anthropic API with glassmorphic protocol tracker card."""
    await _open_overview(cdp)
    await cdp.eval_js(
        "Array.from(document.querySelectorAll('section, h2, h3'))"
        ".find(el => (el.textContent || '').includes('Recent Routing Traces'))"
        "?.scrollIntoView({behavior: 'instant', block: 'start'})"
    )
    rec = FrameRecorder(cdp, fps=10)

    rows = [
        {"tool": "Claude Code", "proto": "ANTHROPIC", "color": "#f0883e", "path": "/v1/messages", "status": "Waiting", "ok": False},
        {"tool": "Codex CLI", "proto": "RESPONSES", "color": "#d2a8ff", "path": "/v1/responses", "status": "Waiting", "ok": False},
        {"tool": "OpenCode", "proto": "OPENAI", "color": "#3fb950", "path": "/v1/chat/completions", "status": "Waiting", "ok": False},
    ]

    def _proto_card() -> str:
        items = []
        for r in rows:
            st_color = "#3fb950" if r["ok"] else "#8b949e"
            border = f"1px solid {r['color']}55" if r["ok"] else "1px solid rgba(255,255,255,0.08)"
            items.append(
                f'<div style="display:flex;justify-content:space-between;align-items:center;padding:8px 11px;border-radius:9px;background:rgba(255,255,255,0.04);{border}">'
                '<div style="display:flex;align-items:center;gap:8px">'
                f'<span style="font-size:10px;font-weight:800;padding:2px 6px;border-radius:5px;background:{r["color"]}22;color:{r["color"]};border:1px solid {r["color"]}55">{r["proto"]}</span>'
                f'<span style="font-size:13px;font-weight:700;color:#f0f6fc">{r["tool"]}</span>'
                f'<span style="font-family:ui-monospace,monospace;font-size:11px;color:#8b949e">{r["path"]}</span>'
                '</div>'
                f'<span style="font-family:ui-monospace,monospace;font-size:11.5px;font-weight:700;color:{st_color}">{r["status"]}</span>'
                '</div>'
            )
        return (
            '<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px">'
            '<div style="display:flex;align-items:center;gap:9px">'
            '<span style="width:10px;height:10px;border-radius:50%;background:#3fb950;box-shadow:0 0 10px #3fb950"></span>'
            '<span style="font-size:13px;font-weight:800;letter-spacing:0.07em;color:#f0f6fc">ONE API · EVERY AI TOOL</span>'
            '</div>'
            '<span style="font-family:ui-monospace,monospace;font-size:11px;padding:3px 8px;border-radius:6px;background:rgba(63,185,80,0.14);color:#3fb950;border:1px solid rgba(63,185,80,0.35)">CA-HTTPS · localhost:8080</span>'
            '</div>'
            f'<div style="display:flex;flex-direction:column;gap:7px">{"".join(items)}</div>'
        )

    await _set_html_hud(cdp, _proto_card(), width="600px")
    await rec.start(tmp_path / "clip3_frames")
    await asyncio.sleep(1.2)

    rows[0]["status"] = "Routing..."
    await _set_html_hud(cdp, _proto_card(), width="600px")
    t0 = time.perf_counter()
    r_anth = await api.post(
        "/v1/messages",
        headers={"anthropic-version": "2023-06-01"},
        json={
            "model": "claude-3-5-sonnet-20241022",
            "max_tokens": 24,
            "messages": [{"role": "user", "content": "Reply OK."}],
        },
    )
    rows[0]["status"] = f"✓ {r_anth.status_code} · [{r_anth.headers.get('x-splitch-node', 'pc')}] · {(time.perf_counter()-t0)*1000:.0f}ms"
    rows[0]["ok"] = r_anth.status_code == 200
    await _set_html_hud(cdp, _proto_card(), width="600px")
    await asyncio.sleep(1.3)

    rows[1]["status"] = "Routing..."
    await _set_html_hud(cdp, _proto_card(), width="600px")
    t1 = time.perf_counter()
    r_resp = await api.post(
        "/v1/responses",
        json={"model": "heavy", "input": "Reply OK.", "max_output_tokens": 16},
    )
    rows[1]["status"] = f"✓ {r_resp.status_code} · [{r_resp.headers.get('x-splitch-node', 'pc')}] · {(time.perf_counter()-t1)*1000:.0f}ms"
    rows[1]["ok"] = r_resp.status_code == 200
    await _set_html_hud(cdp, _proto_card(), width="600px")
    await asyncio.sleep(1.3)

    rows[2]["status"] = "Routing..."
    await _set_html_hud(cdp, _proto_card(), width="600px")
    t2 = time.perf_counter()
    r_oai = await api.post(
        "/v1/chat/completions",
        json={
            "model": "fast",
            "messages": [{"role": "user", "content": "Reply OK."}],
            "max_tokens": 16,
        },
    )
    rows[2]["status"] = f"✓ {r_oai.status_code} · [{r_oai.headers.get('x-splitch-node', 'mac')}] · {(time.perf_counter()-t2)*1000:.0f}ms"
    rows[2]["ok"] = r_oai.status_code == 200
    await _set_html_hud(cdp, _proto_card(), width="600px")
    await asyncio.sleep(2.4)

    res = await rec.stop_and_encode(out_dir, "demo-3-unified-api")
    await _clear_hud(cdp)
    return res


async def main_async(args: argparse.Namespace) -> None:
    if not CHROMIUM_BIN:
        raise RuntimeError("No Chromium/Chrome binary found on PATH")
    if not shutil.which("ffmpeg"):
        raise RuntimeError("ffmpeg not found on PATH")

    upstream_url, ca_bundle, api_key = _resolve_router_config(
        args.router_url, args.ca_bundle, args.api_key
    )
    out_dir = Path(args.out_dir).resolve()
    clips = {c.strip() for c in args.clips.split(",") if c.strip()}

    scrubber = PrivacyScrubber(hide_uncensored=not args.show_uncensored)
    proxy_app = _build_scrubbing_proxy(upstream_url, ca_bundle, api_key, scrubber)
    proxy_port = _free_port()
    cdp_port = _free_port()

    server = uvicorn.Server(
        uvicorn.Config(proxy_app, host="127.0.0.1", port=proxy_port, log_level="error")
    )
    srv_task = asyncio.create_task(server.serve())

    proxy_base = f"http://127.0.0.1:{proxy_port}"
    async with httpx.AsyncClient(base_url=proxy_base, timeout=120.0) as api:
        for _ in range(40):
            try:
                if (await api.get("/health")).status_code == 200:
                    break
            except httpx.HTTPError:
                await asyncio.sleep(0.1)

        with tempfile.TemporaryDirectory(prefix="splitch-demos-", ignore_cleanup_errors=True) as tmp_str:
            tmp_path = Path(tmp_str)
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
                "--window-size=1280,720",
                "about:blank",
                env=chrome_env,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                ws_url = ""
                async with httpx.AsyncClient(timeout=3.0) as c:
                    for _ in range(100):
                        try:
                            r = await c.get(f"http://127.0.0.1:{cdp_port}/json")
                            if r.status_code == 200:
                                page = next((t for t in r.json() if t.get("type") == "page"), None)
                                if page and page.get("webSocketDebuggerUrl"):
                                    ws_url = str(page["webSocketDebuggerUrl"])
                                    break
                        except httpx.HTTPError:
                            pass
                        await asyncio.sleep(0.15)
                if not ws_url:
                    raise RuntimeError("Failed to connect to headless Chromium CDP")

                async with websockets.connect(ws_url, max_size=16 * 1024 * 1024) as ws:
                    cdp = CDPClient(ws)
                    await cdp.call("Page.enable")
                    await cdp.call(
                        "Emulation.setEmulatedMedia",
                        {"features": [{"name": "prefers-color-scheme", "value": "dark"}]},
                    )
                    await cdp.call(
                        "Emulation.setDeviceMetricsOverride",
                        {"width": 1280, "height": 720, "deviceScaleFactor": 1, "mobile": False},
                    )
                    await cdp.call("Page.navigate", {"url": f"{proxy_base}/"})
                    await cdp.wait_until("Boolean(document.querySelector('nav, header'))", timeout_s=15.0)
                    await asyncio.sleep(1.2)

                    if "1" in clips:
                        await record_clip_1_gaming_yield(cdp, api, out_dir, tmp_path, args.primary_node)
                    if "2" in clips:
                        await record_clip_2_kv_resume(cdp, api, out_dir, tmp_path, args.primary_node)
                    if "3" in clips:
                        await record_clip_3_unified_api(cdp, api, out_dir, tmp_path)
            finally:
                chrome.terminate()
                try:
                    await asyncio.wait_for(chrome.wait(), timeout=5.0)
                except TimeoutError:
                    chrome.kill()

    server.should_exit = True
    await srv_task


async def run_proxy_only(
    upstream_url: str,
    ca_bundle: str | None,
    api_key: str,
    proxy_port: int,
    ping_interval: float,
    hide_uncensored: bool,
) -> None:
    """Serve the scrubbed dashboard on localhost for live OBS dual-screen capture."""
    scrubber = PrivacyScrubber(hide_uncensored=hide_uncensored)
    proxy_app = _build_scrubbing_proxy(upstream_url, ca_bundle, api_key, scrubber)
    server = uvicorn.Server(
        uvicorn.Config(proxy_app, host="127.0.0.1", port=proxy_port, log_level="warning")
    )
    srv_task = asyncio.create_task(server.serve())
    proxy_base = f"http://127.0.0.1:{proxy_port}"

    print(f"\n[splitch-demo-proxy] Scrubbed Dashboard ready at: {proxy_base}/")
    print("[splitch-demo-proxy] Open this URL on your Left monitor (1920x1080) in OBS.")
    if ping_interval > 0:
        print(f"[splitch-demo-proxy] Live failover pinger active every {ping_interval:.1f}s (model=auto). Press Ctrl+C to stop.\n")
    else:
        print("[splitch-demo-proxy] Press Ctrl+C to stop.\n")

    ping_task: asyncio.Task[None] | None = None
    if ping_interval > 0:
        async def _ping_loop() -> None:
            async with httpx.AsyncClient(base_url=proxy_base, timeout=30.0) as client:
                await asyncio.sleep(1.5)
                while True:
                    t0 = time.perf_counter()
                    try:
                        r = await client.post(
                            "/v1/chat/completions",
                            json={
                                "model": "auto",
                                "messages": [{"role": "user", "content": "Reply OK."}],
                                "max_tokens": 8,
                                "temperature": 0.0,
                            },
                        )
                        ms = (time.perf_counter() - t0) * 1000.0
                        node = r.headers.get("x-splitch-node", "?")
                        ts = time.strftime("%H:%M:%S")
                        print(f"[{ts}] POST /v1/chat/completions -> HTTP {r.status_code} · [{node}] ({ms:.0f} ms)", flush=True)
                    except httpx.HTTPError as exc:
                        print(f"[ping error] {exc}", flush=True)
                    await asyncio.sleep(ping_interval)

        ping_task = asyncio.create_task(_ping_loop())

    try:
        await srv_task
    except asyncio.CancelledError:
        pass
    finally:
        if ping_task:
            ping_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await ping_task


def compose_dual_screen_clip(
    raw_video: Path,
    out_dir: Path,
    out_name: str,
    t_launch: float,
    t_yielded: float,
    t_ingame: float,
    t_exit: float,
    t_end: float | None,
    load_speed: float,
) -> tuple[Path, Path]:
    """Composite a 3840x1080 dual-screen capture into a 1920x1080 PiP + zoom demo.

    Expected raw layout:
      - Left half  (0..1920, 0..1080): Scrubbed Splitch Overview Dashboard
      - Right half (1920..3840, 0..1080): Game monitor (e.g. Crimson Desert)

    5-Beat timeline:
      1. 0..t_launch        (1x): Full-screen Splitch Overview
      2. t_launch..t_yielded(1x): Zoomed RTX 4090 card + Game launch bottom-right PiP
      3. t_yielded..t_ingame(Nx): Fast-forward through slow game load with PiP
      4. t_ingame..t_exit   (1x): Panned to Mac Mini M4 failover + live game in PiP
      5. t_exit..t_end      (1x): Full-screen Splitch Overview recovery
    """
    if not shutil.which("ffmpeg"):
        raise RuntimeError("ffmpeg not found on PATH")
    if not raw_video.is_file():
        raise FileNotFoundError(f"Raw video not found: {raw_video}")
    if not (0 < t_launch < t_yielded < t_ingame < t_exit):
        raise ValueError("Timestamps must satisfy: 0 < t_launch < t_yielded < t_ingame < t_exit")

    out_dir.mkdir(parents=True, exist_ok=True)
    mp4_path = out_dir / f"{out_name}.mp4"
    webp_path = out_dir / f"{out_name}.webp"

    end_clause = f":end={t_end}" if t_end and t_end > t_exit else ""
    inv_speed = 1.0 / max(1.0, load_speed)

    # Split 3840x1080 -> [L] (Splitch 1920x1080) & [R] (Game 1920x1080)
    # PiP size: 800x450 with 3px accent border (#58a6ff) placed bottom-right (x=1088, y=598)
    filter_complex = ";".join(
        [
            "[0:v]split=2[rawL][rawR]",
            "[rawL]crop=iw/2:ih:0:0,scale=1920:1080,split=5[L1][L2][L3][L4][L5]",
            "[rawR]crop=iw/2:ih:iw/2:0,scale=794:444,pad=800:450:3:3:#58a6ff,split=3[R2][R3][R4]",
            # Beat 1: Full-screen Splitch Overview
            f"[L1]trim=start=0:end={t_launch},setpts=PTS-STARTPTS[s1]",
            # Beat 2: Zoom 1.25x onto left RTX 4090 card + Game launch PiP
            f"[L2]trim=start={t_launch}:end={t_yielded},setpts=PTS-STARTPTS,crop=1536:864:0:0,scale=1920:1080[b2]",
            f"[R2]trim=start={t_launch}:end={t_yielded},setpts=PTS-STARTPTS[p2]",
            "[b2][p2]overlay=1088:598:shortest=1[s2]",
            # Beat 3: Fast-forward through slow loading screen
            f"[L3]trim=start={t_yielded}:end={t_ingame},setpts=(PTS-STARTPTS)*{inv_speed:.5f}[b3]",
            f"[R3]trim=start={t_yielded}:end={t_ingame},setpts=(PTS-STARTPTS)*{inv_speed:.5f}[p3]",
            "[b3][p3]overlay=1088:598:shortest=1[s3]",
            # Beat 4: Pan/zoom 1.2x onto right Mac Mini M4 card + live game in PiP
            f"[L4]trim=start={t_ingame}:end={t_exit},setpts=PTS-STARTPTS,crop=1600:900:320:0,scale=1920:1080[b4]",
            f"[R4]trim=start={t_ingame}:end={t_exit},setpts=PTS-STARTPTS[p4]",
            "[b4][p4]overlay=1088:598:shortest=1[s4]",
            # Beat 5: Full-screen Splitch Overview recovery
            f"[L5]trim=start={t_exit}{end_clause},setpts=PTS-STARTPTS[s5]",
            "[s1][s2][s3][s4][s5]concat=n=5:v=1:a=0,fps=30,format=yuv420p[vout]",
        ]
    )

    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-i",
            str(raw_video),
            "-filter_complex",
            filter_complex,
            "-map",
            "[vout]",
            "-c:v",
            "libx264",
            "-crf",
            "21",
            "-preset",
            "medium",
            "-movflags",
            "+faststart",
            str(mp4_path),
        ],
        check=True,
    )
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-i",
            str(mp4_path),
            "-vcodec",
            "libwebp",
            "-lossless",
            "0",
            "-compression_level",
            "4",
            "-q:v",
            "70",
            "-loop",
            "0",
            "-vf",
            "fps=12,scale=960:-1:flags=lanczos",
            str(webp_path),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    print(
        f"[compose] Done -> {mp4_path} ({mp4_path.stat().st_size // 1024} KB), "
        f"{webp_path} ({webp_path.stat().st_size // 1024} KB)"
    )
    return mp4_path, webp_path


def main() -> None:
    parser = argparse.ArgumentParser(description="Record & composite live Splitch demo clips via CDP + ffmpeg.")
    parser.add_argument("--router-url", default=None, help="Live Splitch router URL (defaults to desktop.json)")
    parser.add_argument("--ca-bundle", default=None, help="Cluster CA PEM path (defaults to desktop.json)")
    parser.add_argument("--api-key", default=None, help="Router API key (defaults to SPLITCH_API_KEY / tray.env)")
    parser.add_argument("--primary-node", default="pc", help="Primary GPU node ID for Gaming Mode & KV resume clips")
    parser.add_argument("--clips", default="1,2,3", help="Comma-separated clip numbers to record (default: 1,2,3)")
    parser.add_argument("--out-dir", default="docs/assets/demos", help="Output directory for .mp4 and .webp clips")
    parser.add_argument("--show-uncensored", action="store_true", help="Do not scrub abliterated/uncen models in demo proxy")

    # Live OBS proxy-only mode
    parser.add_argument("--proxy-only", action="store_true", help="Run scrubbing localhost proxy + optional failover pinger for OBS capture")
    parser.add_argument("--proxy-port", type=int, default=8880, help="Local port for --proxy-only mode (default: 8880)")
    parser.add_argument("--ping-interval", type=float, default=3.0, help="Seconds between live /v1/chat/completions pings in --proxy-only mode (0=disable)")

    # Dual-screen PiP + Zoom compositor mode
    parser.add_argument("--compose", action="store_true", help="Composite a 3840x1080 dual-screen OBS recording into a 1920x1080 PiP+zoom clip")
    parser.add_argument("--raw-video", default=None, help="Path to 3840x1080 raw OBS capture (Left=Splitch, Right=Game)")
    parser.add_argument("--out-name", default="demo-1-gaming-yield-dual", help="Output filename stem for --compose")
    parser.add_argument("--t-launch", type=float, default=3.0, help="Timestamp (s) when game launches")
    parser.add_argument("--t-yielded", type=float, default=9.0, help="Timestamp (s) when RTX 4090 finishes yielding (slow load begins)")
    parser.add_argument("--t-ingame", type=float, default=65.0, help="Timestamp (s) when game finishes loading (fast-forward ends)")
    parser.add_argument("--t-exit", type=float, default=73.0, help="Timestamp (s) when game closes (recovery begins)")
    parser.add_argument("--t-end", type=float, default=None, help="Optional end timestamp (s) to trim trailing footage")
    parser.add_argument("--load-speed", type=float, default=12.0, help="Fast-forward multiplier during slow game loading (default: 12.0)")

    args = parser.parse_args()

    if args.compose:
        if not args.raw_video:
            parser.error("--compose requires --raw-video <path/to/3840x1080.mp4>")
        compose_dual_screen_clip(
            raw_video=Path(args.raw_video),
            out_dir=Path(args.out_dir).resolve(),
            out_name=args.out_name,
            t_launch=args.t_launch,
            t_yielded=args.t_yielded,
            t_ingame=args.t_ingame,
            t_exit=args.t_exit,
            t_end=args.t_end,
            load_speed=args.load_speed,
        )
        return

    if args.proxy_only:
        upstream_url, ca_bundle, api_key = _resolve_router_config(args.router_url, args.ca_bundle, args.api_key)
        with contextlib.suppress(KeyboardInterrupt):
            asyncio.run(
                run_proxy_only(
                    upstream_url=upstream_url,
                    ca_bundle=ca_bundle,
                    api_key=api_key,
                    proxy_port=args.proxy_port,
                    ping_interval=args.ping_interval,
                    hide_uncensored=not args.show_uncensored,
                )
            )
        return

    asyncio.run(main_async(args))


if __name__ == "__main__":
    main()
