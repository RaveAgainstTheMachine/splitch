"""
Unified Image & Video Generation Control Plane (`sd-server`, `ComfyUI`, `openai-images`).

Endpoints:
  - GET    /api/media/backends
  - GET    /api/media/jobs
  - GET    /api/media/jobs/{job_id}
  - POST   /api/media/generate
  - DELETE /api/media/jobs/{job_id}
  - GET    /api/media/files/{filename}
  - POST   /v1/images/generations
  - POST   /v1/videos/generations
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import mimetypes
import random
import re
import sys
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from backend.router.http_utils import extract_agent_error_detail, raise_for_agent_error
from backend.router.policy import check_node_eligibility
from backend.router.telemetry import ClusterState
from backend.shared.models import (
    DownloadJob,
    InstallMediaEngineRequest,
    MediaBackendNode,
    MediaEngineKind,
    MediaGenerateRequest,
    MediaHfFile,
    MediaHfRepoResult,
    MediaJob,
    MediaOutputArtifact,
    NodeJeverationStatus,
    NodeMediaEngineStatus,
    NodeStatus,
    OpenAIImageRequest,
    OpenAIVideoRequest,
    PullModelRequest,
    SdCliVideoRequest,
    StartJeverationRequest,
    StartMediaEngineRequest,
)

SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
MAX_JOBS_KEPT = 120


def _resolve_node_media_url(node: NodeStatus) -> str:
    """Resolve router-reachable URL for a node's media engine (always via agent proxy when agent_url exists)."""
    explicit = (node.media_url or "").strip().rstrip("/")
    reported = (node.telemetry.media_url if node.telemetry else "") or explicit
    reported = reported.strip().rstrip("/")
    if not reported:
        return ""
    if (node.agent_url or "").strip():
        return f"{node.agent_url.rstrip('/')}/media/proxy"
    return reported


def _default_port_for_scheme(scheme: str) -> int:
    return 443 if scheme.lower() == "https" else 80


def _validate_same_origin_media_download_url(raw_url: str, base_url: str) -> str:
    """Ensure media output URL stays strictly same-origin with `base_url` and never hits metadata/non-proxy paths."""
    import ipaddress
    from urllib.parse import unquote

    cleaned = (raw_url or "").strip()
    if not cleaned:
        raise ValueError("Empty media output URL")
    parsed = urlparse(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"Unsupported media download URL scheme: {scheme!r}")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise ValueError("Media download URL missing hostname")
    meta_hosts = {
        "169.254.169.254",
        "169.254.170.2",
        "169.254.169.253",
        "fd00:ec2::254",
        "metadata.google.internal",
        "metadata.goog",
    }
    if host in meta_hosts:
        raise ValueError(f"Blocked metadata media download host: {host!r}")
    with contextlib.suppress(ValueError):
        ip = ipaddress.ip_address(host)
        if ip.is_link_local or str(ip).lower() in meta_hosts:
            raise ValueError(f"Blocked link-local/metadata media download host: {host!r}")
        if (
            isinstance(ip, ipaddress.IPv6Address)
            and ip.ipv4_mapped is not None
            and (ip.ipv4_mapped.is_link_local or str(ip.ipv4_mapped) in meta_hosts)
        ):
            raise ValueError(f"Blocked link-local/metadata media download host: {host!r}")
    p_base = urlparse(base_url.strip())
    base_scheme = p_base.scheme.lower()
    base_host = (p_base.hostname or "").strip().lower().rstrip(".")
    base_port = p_base.port or _default_port_for_scheme(base_scheme)
    url_port = parsed.port or _default_port_for_scheme(scheme)
    if (scheme, host, url_port) != (base_scheme, base_host, base_port):
        raise ValueError(
            f"Refusing cross-origin media download URL '{cleaned}' (expected origin {base_scheme}://{base_host}:{base_port})"
        )
    base_path = (p_base.path or "").rstrip("/")
    if base_path.endswith("/media/proxy"):
        raw_url_path = parsed.path or ""
        decoded_path = unquote(raw_url_path)
        raw_lo = raw_url_path.lower()
        if (
            not raw_url_path.startswith(f"{base_path}/")
            or not decoded_path.startswith(f"{base_path}/")
            or ".." in raw_url_path.split("/")
            or ".." in decoded_path.split("/")
            or "\\" in raw_url_path
            or "\\" in decoded_path
            or "\x00" in raw_url_path
            or "\x00" in decoded_path
            or "%2f" in raw_lo
            or "%5c" in raw_lo
        ):
            raise ValueError(
                f"Refusing non-proxy media download path '{raw_url_path}' on agent origin"
            )
    return cleaned


def _parse_size(raw: str, default_w: int = 1024, default_h: int = 1024) -> tuple[int, int]:
    m = re.match(r"^\s*(\d{3,4})\s*[xX×]\s*(\d{3,4})\s*$", raw or "")
    if not m:
        return default_w, default_h
    w = max(128, min(2048, int(m.group(1))))
    h = max(128, min(2048, int(m.group(2))))
    return w, h


def _decode_data_url_or_b64(raw: str) -> bytes:
    payload = raw.strip()
    if payload.startswith("data:") and "," in payload:
        payload = payload.split(",", 1)[1]
    return base64.b64decode(payload)


def _guess_ext_and_mime(raw: bytes, fallback_kind: str = "image") -> tuple[str, str]:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png", "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return ".jpg", "image/jpeg"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return ".webp", "image/webp"
    if raw[:4] == b"GIF8":
        return ".gif", "image/gif"
    if len(raw) >= 12 and raw[4:8] == b"ftyp":
        return ".mp4", "video/mp4"
    if raw.startswith(b"\x1a\x45\xdf\xa3"):
        return ".webm", "video/webm"
    if fallback_kind == "video":
        return ".mp4", "video/mp4"
    return ".png", "image/png"


def _build_default_comfy_image_graph(
    *,
    prompt: str,
    negative_prompt: str,
    model: str,
    width: int,
    height: int,
    steps: int,
    cfg_scale: float,
    seed: int,
    uploaded_image: str | None = None,
    strength: float = 0.7,
) -> dict[str, Any]:
    graph: dict[str, Any] = {
        "1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": model}},
        "2": {"class_type": "CLIPTextEncode", "inputs": {"text": prompt, "clip": ["1", 1]}},
        "3": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": negative_prompt, "clip": ["1", 1]},
        },
        "6": {"class_type": "VAEDecode", "inputs": {"samples": ["5", 0], "vae": ["1", 2]}},
        "7": {"class_type": "SaveImage", "inputs": {"filename_prefix": "splitch", "images": ["6", 0]}},
    }
    if uploaded_image:
        graph["4a"] = {"class_type": "LoadImage", "inputs": {"image": uploaded_image}}
        graph["4"] = {
            "class_type": "VAEEncode",
            "inputs": {"pixels": ["4a", 0], "vae": ["1", 2]},
        }
        denoise = max(0.05, min(1.0, strength))
    else:
        graph["4"] = {
            "class_type": "EmptyLatentImage",
            "inputs": {"width": width, "height": height, "batch_size": 1},
        }
        denoise = 1.0

    graph["5"] = {
        "class_type": "KSampler",
        "inputs": {
            "seed": seed,
            "steps": steps,
            "cfg": cfg_scale,
            "sampler_name": "euler",
            "scheduler": "normal",
            "denoise": denoise,
            "model": ["1", 0],
            "positive": ["2", 0],
            "negative": ["3", 0],
            "latent_image": ["4", 0],
        },
    }
    return graph


def _build_default_comfy_video_graph(
    *,
    prompt: str,
    negative_prompt: str,
    model: str,
    width: int,
    height: int,
    steps: int,
    cfg_scale: float,
    seed: int,
    frames: int,
    fps: int,
) -> dict[str, Any]:
    return {
        "1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": model}},
        "2": {"class_type": "CLIPTextEncode", "inputs": {"text": prompt, "clip": ["1", 1]}},
        "3": {
            "class_type": "CLIPTextEncode",
            "inputs": {"text": negative_prompt, "clip": ["1", 1]},
        },
        "4": {
            "class_type": "EmptyLatentImage",
            "inputs": {"width": width, "height": height, "batch_size": frames},
        },
        "5": {
            "class_type": "KSampler",
            "inputs": {
                "seed": seed,
                "steps": steps,
                "cfg": cfg_scale,
                "sampler_name": "euler",
                "scheduler": "normal",
                "denoise": 1.0,
                "model": ["1", 0],
                "positive": ["2", 0],
                "negative": ["3", 0],
                "latent_image": ["4", 0],
            },
        },
        "6": {"class_type": "VAEDecode", "inputs": {"samples": ["5", 0], "vae": ["1", 2]}},
        "7": {
            "class_type": "SaveAnimatedWEBP",
            "inputs": {
                "filename_prefix": "splitch_vid",
                "fps": float(fps),
                "lossless": False,
                "quality": 85,
                "method": "default",
                "images": ["6", 0],
            },
        },
    }


def _apply_workflow_placeholders(
    raw_json: str,
    *,
    prompt: str,
    negative_prompt: str,
    model: str,
    width: int,
    height: int,
    steps: int,
    cfg_scale: float,
    seed: int,
    frames: int,
    fps: int,
    uploaded_image: str | None,
) -> dict[str, Any]:
    parsed = json.loads(raw_json)
    if not isinstance(parsed, dict):
        raise TypeError("Custom ComfyUI workflow JSON must be a JSON object mapping node IDs to nodes")

    def _walk(val: Any) -> Any:
        if isinstance(val, dict):
            return {k: _walk(v) for k, v in val.items()}
        if isinstance(val, list):
            return [_walk(v) for v in val]
        if isinstance(val, str):
            exact_map: dict[str, Any] = {
                "{{WIDTH}}": width,
                "{{HEIGHT}}": height,
                "{{STEPS}}": steps,
                "{{CFG}}": cfg_scale,
                "{{SEED}}": seed,
                "{{FRAMES}}": frames,
                "{{FPS}}": fps,
            }
            if val in exact_map:
                return exact_map[val]
            return (
                val.replace("{{PROMPT}}", prompt)
                .replace("{{NEGATIVE_PROMPT}}", negative_prompt)
                .replace("{{MODEL}}", model)
                .replace("{{IMAGE}}", uploaded_image or "")
                .replace("{{WIDTH}}", str(width))
                .replace("{{HEIGHT}}", str(height))
                .replace("{{STEPS}}", str(steps))
                .replace("{{CFG}}", str(cfg_scale))
                .replace("{{SEED}}", str(seed))
                .replace("{{FRAMES}}", str(frames))
                .replace("{{FPS}}", str(fps))
            )
        return val

    return _walk(parsed)


class MediaService:
    def __init__(self, cluster: ClusterState, data_dir: Path) -> None:
        self.cluster = cluster
        self.media_dir = data_dir / "media"
        self.jobs_path = self.media_dir / "jobs.json"
        self.jobs: dict[str, MediaJob] = {}
        self._tasks: set[asyncio.Task] = set()
        self._load_jobs()

    def _load_jobs(self) -> None:
        if not self.jobs_path.exists():
            return
        try:
            raw = json.loads(self.jobs_path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                for item in raw:
                    job = MediaJob.model_validate(item)
                    if job.status in ("queued", "evicting_vram", "running"):
                        job.status = "error"
                        job.error = "Interrupted by router restart"
                    self.jobs[job.id] = job
        except (OSError, ValueError):
            return

    def _save_jobs_sync(self) -> None:
        self.media_dir.mkdir(parents=True, exist_ok=True)
        ordered = sorted(self.jobs.values(), key=lambda j: j.created_at, reverse=True)[:MAX_JOBS_KEPT]
        self.jobs = {j.id: j for j in ordered}
        self.jobs_path.write_text(
            json.dumps([j.model_dump(mode="json") for j in ordered], indent=2),
            encoding="utf-8",
        )
        if sys.platform != "win32":
            with contextlib.suppress(OSError):
                self.jobs_path.chmod(0o600)

    async def _save_jobs(self) -> None:
        await asyncio.to_thread(self._save_jobs_sync)

    def list_backends(self) -> list[MediaBackendNode]:
        out: list[MediaBackendNode] = []
        for n in self.cluster.nodes.values():
            t = n.telemetry
            m_url = _resolve_node_media_url(n)
            m_engine: MediaEngineKind = t.media_engine if t else "none"
            m_healthy = bool(t.media_healthy) if t else False
            if not m_healthy and n.media_url and m_engine == "none":
                m_engine = "comfyui" if ":8188" in n.media_url else "sd-server"
            out.append(
                MediaBackendNode(
                    node_id=n.node_id,
                    display_name=n.display_name,
                    role=n.role,
                    online=n.online,
                    media_engine=m_engine,
                    media_healthy=m_healthy,
                    media_url=m_url,
                    media_models=list(t.media_models) if t else [],
                    vram_free_mb=t.vram_free_mb if t else 0.0,
                    vram_total_mb=t.vram_total_mb if t else 0.0,
                    busy_reason=n.busy_reason,
                )
            )
            if t and t.jeveration_healthy:
                out.append(
                    MediaBackendNode(
                        node_id=n.node_id,
                        display_name=n.display_name,
                        role=n.role,
                        online=n.online,
                        media_engine="jeveration",
                        media_healthy=True,
                        media_url=f"{n.agent_url.rstrip('/')}/jeveration/proxy",
                        media_models=["jeveration-512"],
                        vram_free_mb=t.vram_free_mb,
                        vram_total_mb=t.vram_total_mb,
                        busy_reason=n.busy_reason,
                    )
                )
        return out

    def has_healthy_backend(self) -> bool:
        return any(b.online and b.media_healthy and b.media_url for b in self.list_backends())

    def resolve_media_node(
        self,
        preferred_node_id: str = "auto",
        *,
        preferred_engine: MediaEngineKind | None = None,
        preferred_model: str = "",
    ) -> tuple[NodeStatus, MediaEngineKind, str]:
        candidates: list[NodeStatus] = []
        if preferred_node_id and preferred_node_id != "auto":
            n = self.cluster.nodes.get(preferred_node_id)
            if not n:
                raise HTTPException(status_code=404, detail=f"Node '{preferred_node_id}' not found")
            candidates = [n]
        else:
            # Prefer GPU nodes first, then unified, then CPU
            role_rank = {"gpu": 0, "unified": 1, "cpu": 2}
            candidates = sorted(
                self.cluster.nodes.values(),
                key=lambda x: (
                    role_rank.get(x.role, 3),
                    -(x.telemetry.vram_total_mb if x.telemetry else 0.0),
                ),
            )

        want_jev = preferred_engine == "jeveration" or preferred_model.strip().lower().startswith(
            "jeveration"
        )
        skip_reasons: list[str] = []
        for n in candidates:
            if not n.online:
                skip_reasons.append(f"{n.node_id}: offline")
                continue
            t = n.telemetry
            if not t:
                skip_reasons.append(f"{n.node_id}: no telemetry")
                continue
            reason = check_node_eligibility(n, "", self.cluster.control, self.cluster.config.guards)
            if reason and not reason.endswith("_engine_down") and not reason.endswith("_vram_low"):
                skip_reasons.append(f"{n.node_id}: {reason}")
                continue
            if want_jev:
                if t.jeveration_healthy and n.agent_url:
                    return n, "jeveration", f"{n.agent_url.rstrip('/')}/jeveration/proxy"
                skip_reasons.append(f"{n.node_id}: jeveration worker not running")
                continue
            m_url = _resolve_node_media_url(n)
            if m_url and t.media_healthy:
                return n, t.media_engine, m_url
            if preferred_engine is None and t.jeveration_healthy and n.agent_url:
                return n, "jeveration", f"{n.agent_url.rstrip('/')}/jeveration/proxy"
            skip_reasons.append(f"{n.node_id}: no healthy media engine (sd-server / ComfyUI / Jeveration)")

        raise HTTPException(
            status_code=503,
            detail=(
                "No healthy image/video engine available. Start `sd-server` (:8082), "
                "`jeveration` (:8084), or ComfyUI (:8188) on a node. "
                f"Reasons: {', '.join(skip_reasons) or 'none'}"
            ),
        )

    async def _evict_llm_vram_before_media(self, node: NodeStatus, job: MediaJob) -> None:
        t = node.telemetry
        if not t or node.role != "gpu":
            return
        loaded = [m for m in t.models if m.status == "loaded"]
        if not loaded:
            return
        job.status = "evicting_vram"
        job.stage = f"Unloading {len(loaded)} LLM model(s) on {node.display_name} to free GPU VRAM"
        job.progress = 8
        for m in loaded:
            with contextlib.suppress(Exception):
                await self.cluster.proxy_model_action(node.node_id, "unload", m.id)
        await asyncio.sleep(0.4)

    def _media_client_kwargs(self, base_url: str) -> dict[str, Any]:
        is_agent_proxy = base_url.rstrip("/").endswith("/media/proxy")
        if not is_agent_proxy:
            return {}
        return {"auth": self.cluster.agent_auth(), "verify": self.cluster.httpx_verify}

    async def _run_sd_server(
        self,
        base_url: str,
        req: MediaGenerateRequest,
        seed: int,
        job: MediaJob,
    ) -> tuple[bytes, str, str]:
        job.stage = f"Generating {req.kind} via sd-server ({req.width}x{req.height}, {req.steps} steps)"
        job.progress = 25
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(600.0, connect=10.0),
            **self._media_client_kwargs(base_url),
        ) as client:
            if req.kind == "video":
                payload: dict[str, Any] = {
                    "prompt": req.prompt,
                    "negative_prompt": req.negative_prompt,
                    "size": f"{req.width}x{req.height}",
                    "frames": req.frames,
                    "fps": req.fps,
                    "steps": req.steps,
                    "cfg_scale": req.cfg_scale,
                    "seed": seed,
                    "response_format": "b64_json",
                }
                if req.model:
                    payload["model"] = req.model
                if req.init_image:
                    payload["image"] = req.init_image
                resp = await client.post(f"{base_url}/v1/videos/generations", json=payload)
                if resp.status_code == 404:
                    raise RuntimeError(
                        "Connected sd-server does not expose /v1/videos/generations. "
                        "Use a ComfyUI backend or a video-enabled sd-server build (Wan 2.1/2.2)."
                    )
                resp.raise_for_status()
                body = resp.json()
            elif req.init_image:
                img_bytes = _decode_data_url_or_b64(req.init_image)
                data_fields: dict[str, str] = {
                    "prompt": req.prompt,
                    "size": f"{req.width}x{req.height}",
                    "n": "1",
                    "response_format": "b64_json",
                }
                if req.model:
                    data_fields["model"] = req.model
                resp = await client.post(
                    f"{base_url}/v1/images/edits",
                    data=data_fields,
                    files={"image": ("init.png", img_bytes, "image/png")},
                )
                resp.raise_for_status()
                body = resp.json()
            else:
                payload = {
                    "prompt": req.prompt,
                    "negative_prompt": req.negative_prompt,
                    "n": 1,
                    "size": f"{req.width}x{req.height}",
                    "response_format": "b64_json",
                    "steps": req.steps,
                    "cfg_scale": req.cfg_scale,
                    "seed": seed,
                }
                if req.model:
                    payload["model"] = req.model
                resp = await client.post(f"{base_url}/v1/images/generations", json=payload)
                resp.raise_for_status()
                body = resp.json()

            items = body.get("data") if isinstance(body, dict) else None
            if not isinstance(items, list) or not items:
                raise RuntimeError("Media backend returned empty data list")
            first = items[0]
            if isinstance(first, dict) and first.get("b64_json"):
                raw = base64.b64decode(first["b64_json"])
            elif isinstance(first, dict) and first.get("url"):
                safe_dl_url = _validate_same_origin_media_download_url(
                    str(first["url"]), base_url
                )
                is_agent_proxy = urlparse(base_url.strip()).path.rstrip("/").endswith("/media/proxy")
                dl_kwargs: dict[str, Any] = {
                    "timeout": httpx.Timeout(120.0, connect=10.0),
                    "follow_redirects": False,
                    "verify": self.cluster.httpx_verify,
                }
                if is_agent_proxy:
                    dl_kwargs["auth"] = self.cluster.agent_auth()
                async with httpx.AsyncClient(**dl_kwargs) as dl_client:
                    dl = await dl_client.get(safe_dl_url)
                    dl.raise_for_status()
                    if len(dl.content) > 128 * 1024 * 1024:
                        raise RuntimeError("Downloaded media output exceeds 128 MiB limit")
                    raw = dl.content
            else:
                raise RuntimeError("Media backend response missing b64_json or url")
            ext, mime = _guess_ext_and_mime(raw, req.kind)
            return raw, ext, mime

    async def _run_comfyui(
        self,
        base_url: str,
        node: NodeStatus,
        req: MediaGenerateRequest,
        seed: int,
        job: MediaJob,
    ) -> tuple[bytes, str, str]:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(60.0, connect=10.0),
            **self._media_client_kwargs(base_url),
        ) as client:
            uploaded_name: str | None = None
            if req.init_image:
                job.stage = "Uploading reference image to ComfyUI"
                job.progress = 15
                img_bytes = _decode_data_url_or_b64(req.init_image)
                up = await client.post(
                    f"{base_url}/upload/image",
                    files={"image": (f"splitch_{job.id}.png", img_bytes, "image/png")},
                    data={"overwrite": "true"},
                )
                up.raise_for_status()
                uploaded_name = str(up.json().get("name") or f"splitch_{job.id}.png")

            chosen_model = req.model.strip()
            if not chosen_model and node.telemetry and node.telemetry.media_models:
                chosen_model = node.telemetry.media_models[0]

            if req.workflow_json and req.workflow_json.strip():
                graph = _apply_workflow_placeholders(
                    req.workflow_json,
                    prompt=req.prompt,
                    negative_prompt=req.negative_prompt,
                    model=chosen_model,
                    width=req.width,
                    height=req.height,
                    steps=req.steps,
                    cfg_scale=req.cfg_scale,
                    seed=seed,
                    frames=req.frames,
                    fps=req.fps,
                    uploaded_image=uploaded_name,
                )
            elif req.kind == "video":
                if not chosen_model:
                    raise RuntimeError(
                        "Select a checkpoint or supply a custom ComfyUI workflow JSON for video generation."
                    )
                graph = _build_default_comfy_video_graph(
                    prompt=req.prompt,
                    negative_prompt=req.negative_prompt,
                    model=chosen_model,
                    width=req.width,
                    height=req.height,
                    steps=req.steps,
                    cfg_scale=req.cfg_scale,
                    seed=seed,
                    frames=req.frames,
                    fps=req.fps,
                )
            else:
                if not chosen_model:
                    raise RuntimeError(
                        "No checkpoint detected in ComfyUI. Install a checkpoint or pass a model name."
                    )
                graph = _build_default_comfy_image_graph(
                    prompt=req.prompt,
                    negative_prompt=req.negative_prompt,
                    model=chosen_model,
                    width=req.width,
                    height=req.height,
                    steps=req.steps,
                    cfg_scale=req.cfg_scale,
                    seed=seed,
                    uploaded_image=uploaded_name,
                    strength=req.strength,
                )

            job.stage = "Queued workflow in ComfyUI"
            job.progress = 20
            q_resp = await client.post(
                f"{base_url}/prompt",
                json={"prompt": graph, "client_id": f"splitch-{job.id}"},
            )
            if q_resp.status_code >= 400:
                raise RuntimeError(f"ComfyUI rejected workflow: {q_resp.text[:400]}")
            prompt_id = str(q_resp.json().get("prompt_id") or "")
            if not prompt_id:
                raise RuntimeError("ComfyUI did not return a prompt_id")

            # Poll ComfyUI history until complete (max 10 min)
            deadline = time.monotonic() + 600.0
            output_entry: dict[str, Any] | None = None
            while time.monotonic() < deadline:
                await asyncio.sleep(0.8)
                h_resp = await client.get(f"{base_url}/history/{prompt_id}")
                if h_resp.status_code != 200:
                    continue
                hist = h_resp.json()
                record = hist.get(prompt_id) if isinstance(hist, dict) else None
                if not isinstance(record, dict):
                    job.progress = min(85, job.progress + 3)
                    job.stage = "Rendering in ComfyUI..."
                    continue

                status_obj = record.get("status") or {}
                if status_obj.get("status_str") == "error":
                    raise RuntimeError(f"ComfyUI execution error: {status_obj}")

                outputs = record.get("outputs") or {}
                for node_out in outputs.values():
                    if not isinstance(node_out, dict):
                        continue
                    for key in ("gifs", "videos", "images"):
                        arr = node_out.get(key)
                        if isinstance(arr, list) and arr and isinstance(arr[0], dict):
                            output_entry = arr[0]
                            break
                    if output_entry:
                        break
                if output_entry:
                    break

            if not output_entry or not output_entry.get("filename"):
                raise RuntimeError("ComfyUI workflow completed without producing an image or video output")

            job.stage = "Downloading generated output from ComfyUI"
            job.progress = 92
            v_resp = await client.get(
                f"{base_url}/view",
                params={
                    "filename": str(output_entry["filename"]),
                    "subfolder": str(output_entry.get("subfolder") or ""),
                    "type": str(output_entry.get("type") or "output"),
                },
            )
            v_resp.raise_for_status()
            raw = v_resp.content
            ext, mime = _guess_ext_and_mime(raw, req.kind)
            return raw, ext, mime

    async def _run_sd_cli_video(
        self,
        node: NodeStatus,
        req: MediaGenerateRequest,
        seed: int,
        job: MediaJob,
    ) -> tuple[bytes, str, str]:
        job.stage = (
            f"Generating video via sd-cli on {node.display_name} "
            f"({req.width}x{req.height}, {req.frames}f @ {req.fps}fps)"
        )
        job.progress = 25
        payload = SdCliVideoRequest(
            prompt=req.prompt,
            negative_prompt=req.negative_prompt,
            model_file=req.model,
            width=req.width,
            height=req.height,
            steps=req.steps,
            cfg_scale=req.cfg_scale,
            seed=seed,
            frames=req.frames,
            fps=req.fps,
        ).model_dump()
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(660.0, connect=10.0),
            auth=self.cluster.agent_auth(),
            verify=self.cluster.httpx_verify,
        ) as client:
            resp = await client.post(f"{node.agent_url}/media/video/generate", json=payload)
            if resp.status_code >= 400:
                detail = extract_agent_error_detail(resp, max_len=400)
                raise RuntimeError(detail or f"Video generation failed (HTTP {resp.status_code})")
            raw = resp.content
            ext, mime = _guess_ext_and_mime(raw, "video")
            return raw, ext, mime

    async def _run_jeveration(
        self,
        base_url: str,
        req: MediaGenerateRequest,
        seed: int,
        job: MediaJob,
    ) -> tuple[bytes, str, str, list[MediaOutputArtifact]]:
        task = req.jeveration_task or ("hed" if req.init_image else "t2i")
        job.stage = f"Jeveration 1-pass ({task}, 512x512)"
        job.progress = 35
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(120.0, connect=10.0),
            auth=self.cluster.agent_auth(),
            verify=self.cluster.httpx_verify,
        ) as client:
            if task == "dense":
                if not req.init_image:
                    raise RuntimeError("Jeveration dense prediction requires an input image")
                resp = await client.post(
                    f"{base_url}/v1/dense-predict",
                    json={"image_b64": req.init_image},
                )
                if resp.status_code >= 400:
                    raise RuntimeError(
                        f"Jeveration dense error HTTP {resp.status_code}: {resp.text[:300]}"
                    )
                data = resp.json()
                self.media_dir.mkdir(parents=True, exist_ok=True)
                artifacts: list[MediaOutputArtifact] = []
                primary_raw = b""
                for idx, (label, key) in enumerate(
                    (("Segmentation", "seg_png_b64"), ("Depth", "depth_png_b64"), ("Normals", "normal_png_b64"))
                ):
                    raw_part = base64.b64decode(str(data[key]))
                    if idx == 0:
                        primary_raw = raw_part
                    fname = f"{job.id}_{label.lower()}.png"
                    out_p = self.media_dir / fname
                    await asyncio.to_thread(out_p.write_bytes, raw_part)
                    if sys.platform != "win32":
                        with contextlib.suppress(OSError):
                            out_p.chmod(0o600)
                    artifacts.append(
                        MediaOutputArtifact(
                            label=label,
                            filename=fname,
                            file_url=f"/api/media/files/{fname}",
                            mime_type="image/png",
                        )
                    )
                return primary_raw, ".png", "image/png", artifacts

            if task != "t2i":
                if not req.init_image:
                    raise RuntimeError(f"Jeveration '{task}' requires an input image")
                resp = await client.post(
                    f"{base_url}/v1/image-to-image",
                    json={
                        "image_b64": req.init_image,
                        "task": task,
                        "caption": req.prompt,
                        "from_photo": req.from_photo,
                        "seed": seed,
                    },
                )
            else:
                resp = await client.post(
                    f"{base_url}/v1/text-to-image",
                    json={"prompt": req.prompt, "seed": seed},
                )
            if resp.status_code >= 400:
                raise RuntimeError(f"Jeveration error HTTP {resp.status_code}: {resp.text[:300]}")
            raw = resp.content
            ext, mime = _guess_ext_and_mime(raw, "image")
            return raw, ext, mime, []

    async def _execute_job(
        self,
        job: MediaJob,
        req: MediaGenerateRequest,
        node: NodeStatus,
        engine: MediaEngineKind,
        base_url: str,
    ) -> MediaJob:
        started = time.perf_counter()
        seed = req.seed if req.seed is not None else random.randint(1, 2**31 - 1)
        job.seed = seed
        node.in_flight += 1
        try:
            if req.evict_llm_vram:
                await self._evict_llm_vram_before_media(node, job)

            job.status = "running"
            extra_outputs: list[MediaOutputArtifact] = []
            if engine == "jeveration":
                raw, ext, mime, extra_outputs = await self._run_jeveration(base_url, req, seed, job)
                job.width = 512
                job.height = 512
            elif engine == "comfyui":
                raw, ext, mime = await self._run_comfyui(base_url, node, req, seed, job)
            elif req.kind == "video":
                raw, ext, mime = await self._run_sd_cli_video(node, req, seed, job)
            else:
                raw, ext, mime = await self._run_sd_server(base_url, req, seed, job)

            self.media_dir.mkdir(parents=True, exist_ok=True)
            filename = f"{job.id}{ext}"
            out_path = self.media_dir / filename
            await asyncio.to_thread(out_path.write_bytes, raw)
            if sys.platform != "win32":
                with contextlib.suppress(OSError):
                    out_path.chmod(0o600)

            job.filename = filename
            job.file_url = f"/api/media/files/{filename}"
            job.mime_type = mime
            job.extra_outputs = extra_outputs
            job.status = "completed"
            job.progress = 100
            job.stage = "Done"
            job.completed_at = time.time()
            job.duration_ms = round((time.perf_counter() - started) * 1000.0, 1)
        except (httpx.HTTPError, OSError, RuntimeError, ValueError, TypeError) as exc:
            job.status = "error"
            job.error = str(exc)
            job.stage = "Failed"
            job.completed_at = time.time()
            job.duration_ms = round((time.perf_counter() - started) * 1000.0, 1)
        finally:
            node.last_splitch_work_ts = time.time()
            node.in_flight = max(0, node.in_flight - 1)
            await self._save_jobs()
        return job

    async def start_job(self, req: MediaGenerateRequest) -> MediaJob:
        node, engine, base_url = self.resolve_media_node(
            req.node_id, preferred_engine=req.engine, preferred_model=req.model
        )
        job_id = f"med_{uuid.uuid4().hex[:10]}"
        chosen_model = req.model.strip() or (
            "jeveration-512"
            if engine == "jeveration"
            else (
                node.telemetry.media_models[0]
                if node.telemetry and node.telemetry.media_models
                else ""
            )
        )
        job = MediaJob(
            id=job_id,
            kind=req.kind,
            status="queued",
            progress=2,
            stage=f"Scheduled on {node.display_name} ({engine})",
            prompt=req.prompt,
            negative_prompt=req.negative_prompt,
            node_id=node.node_id,
            media_engine=engine,
            model=chosen_model,
            width=512 if engine == "jeveration" else req.width,
            height=512 if engine == "jeveration" else req.height,
            steps=1 if engine == "jeveration" else req.steps,
            cfg_scale=req.cfg_scale,
            seed=req.seed,
            frames=req.frames,
            fps=req.fps,
            created_at=time.time(),
        )
        self.jobs[job.id] = job
        await self._save_jobs()
        task = asyncio.create_task(self._execute_job(job, req, node, engine, base_url))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return job

    async def generate_sync(self, req: MediaGenerateRequest) -> MediaJob:
        node, engine, base_url = self.resolve_media_node(
            req.node_id, preferred_engine=req.engine, preferred_model=req.model
        )
        job_id = f"med_{uuid.uuid4().hex[:10]}"
        chosen_model = req.model.strip() or (
            "jeveration-512"
            if engine == "jeveration"
            else (
                node.telemetry.media_models[0]
                if node.telemetry and node.telemetry.media_models
                else ""
            )
        )
        job = MediaJob(
            id=job_id,
            kind=req.kind,
            status="queued",
            progress=2,
            stage=f"Scheduled on {node.display_name} ({engine})",
            prompt=req.prompt,
            negative_prompt=req.negative_prompt,
            node_id=node.node_id,
            media_engine=engine,
            model=chosen_model,
            width=req.width,
            height=req.height,
            steps=req.steps,
            cfg_scale=req.cfg_scale,
            seed=req.seed,
            frames=req.frames,
            fps=req.fps,
            created_at=time.time(),
        )
        self.jobs[job.id] = job
        await self._save_jobs()
        return await self._execute_job(job, req, node, engine, base_url)

    def resolve_file_path(self, filename: str) -> Path:
        if not SAFE_FILENAME_RE.fullmatch(filename):
            raise HTTPException(status_code=400, detail="Invalid media filename")
        root = self.media_dir.resolve()
        target = (root / filename).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            raise HTTPException(status_code=404, detail="Media file not found")
        return target

    async def delete_job(self, job_id: str) -> bool:
        job = self.jobs.pop(job_id, None)
        if not job:
            return False
        if job.filename and SAFE_FILENAME_RE.fullmatch(job.filename):
            p = (self.media_dir / job.filename).resolve()
            if p.is_relative_to(self.media_dir.resolve()) and p.is_file():
                with contextlib.suppress(OSError):
                    p.unlink()
        await self._save_jobs()
        return True


def build_media_router(cluster: ClusterState, data_dir: Path) -> tuple[APIRouter, MediaService]:
    service = MediaService(cluster, data_dir)
    router = APIRouter(tags=["media"])

    @router.get("/api/media/backends", response_model=list[MediaBackendNode])
    async def list_media_backends() -> list[MediaBackendNode]:
        return service.list_backends()

    def _require_online_node(node_id: str) -> NodeStatus:
        node = cluster.nodes.get(node_id)
        if not node or not node.online:
            raise HTTPException(status_code=503, detail=f"Node '{node_id}' is offline")
        return node

    @router.get("/api/media/nodes/{node_id}/engine", response_model=NodeMediaEngineStatus)
    async def get_node_media_engine(node_id: str) -> NodeMediaEngineStatus:
        node = _require_online_node(node_id)
        try:
            async with httpx.AsyncClient(
                timeout=8.0,
                auth=cluster.agent_auth(),
                verify=cluster.httpx_verify,
            ) as client:
                r = await client.get(f"{node.agent_url}/media/engine/status")
                if r.status_code >= 400:
                    raise HTTPException(status_code=r.status_code, detail=r.text[:300])
                return NodeMediaEngineStatus.model_validate(r.json())
        except HTTPException:
            raise
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @router.post("/api/media/nodes/{node_id}/install", response_model=NodeMediaEngineStatus)
    async def install_node_media_engine(
        node_id: str, req: InstallMediaEngineRequest
    ) -> NodeMediaEngineStatus:
        node = _require_online_node(node_id)
        try:
            async with httpx.AsyncClient(
                timeout=20.0,
                auth=cluster.agent_auth(),
                verify=cluster.httpx_verify,
            ) as client:
                r = await client.post(
                    f"{node.agent_url}/media/engine/install", json=req.model_dump()
                )
                if r.status_code >= 400:
                    raise HTTPException(status_code=r.status_code, detail=r.text[:300])
                return NodeMediaEngineStatus.model_validate(r.json())
        except HTTPException:
            raise
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @router.post("/api/media/nodes/{node_id}/start", response_model=NodeMediaEngineStatus)
    async def start_node_media_engine(
        node_id: str, req: StartMediaEngineRequest
    ) -> NodeMediaEngineStatus:
        node = _require_online_node(node_id)
        try:
            async with httpx.AsyncClient(
                timeout=30.0,
                auth=cluster.agent_auth(),
                verify=cluster.httpx_verify,
            ) as client:
                r = await client.post(
                    f"{node.agent_url}/media/engine/start", json=req.model_dump()
                )
                raise_for_agent_error(r, max_len=400)
                await cluster.poll_all_nodes()
                return NodeMediaEngineStatus.model_validate(r.json())
        except HTTPException:
            raise
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @router.post("/api/media/nodes/{node_id}/stop", response_model=NodeMediaEngineStatus)
    async def stop_node_media_engine(node_id: str) -> NodeMediaEngineStatus:
        node = _require_online_node(node_id)
        try:
            async with httpx.AsyncClient(
                timeout=15.0,
                auth=cluster.agent_auth(),
                verify=cluster.httpx_verify,
            ) as client:
                r = await client.post(f"{node.agent_url}/media/engine/stop")
                if r.status_code >= 400:
                    raise HTTPException(status_code=r.status_code, detail=r.text[:300])
                await cluster.poll_all_nodes()
                return NodeMediaEngineStatus.model_validate(r.json())
        except HTTPException:
            raise
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @router.post("/api/media/nodes/{node_id}/pull", response_model=DownloadJob)
    async def pull_node_media_model(node_id: str, req: PullModelRequest) -> DownloadJob:
        node = _require_online_node(node_id)
        payload = req.model_dump()
        payload["node_id"] = node_id
        try:
            async with httpx.AsyncClient(
                timeout=15.0,
                auth=cluster.agent_auth(),
                verify=cluster.httpx_verify,
            ) as client:
                r = await client.post(f"{node.agent_url}/files/models/pull", json=payload)
                raise_for_agent_error(r, max_len=400)
                return DownloadJob.model_validate(r.json())
        except HTTPException:
            raise
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @router.get("/api/media/jeveration/status", response_model=list[NodeJeverationStatus])
    async def get_cluster_jeveration_status() -> list[NodeJeverationStatus]:
        out: list[NodeJeverationStatus] = []

        async def _fetch(node_id: str, agent_url: str) -> None:
            try:
                async with httpx.AsyncClient(
                    timeout=6.0, auth=cluster.agent_auth(), verify=cluster.httpx_verify
                ) as client:
                    r = await client.get(f"{agent_url}/jeveration/status")
                    if r.status_code == 200:
                        out.append(NodeJeverationStatus.model_validate(r.json()))
                        return
            except (httpx.HTTPError, ValueError):
                pass
            out.append(NodeJeverationStatus(node_id=node_id, error="Agent unreachable"))

        await asyncio.gather(
            *(_fetch(n.node_id, n.agent_url) for n in cluster.nodes.values() if n.online)
        )
        out.sort(key=lambda s: s.node_id)
        return out

    @router.post("/api/media/nodes/{node_id}/jeveration/install", response_model=NodeJeverationStatus)
    async def install_node_jeveration(node_id: str) -> NodeJeverationStatus:
        node = _require_online_node(node_id)
        try:
            async with httpx.AsyncClient(
                timeout=20.0, auth=cluster.agent_auth(), verify=cluster.httpx_verify
            ) as client:
                r = await client.post(f"{node.agent_url}/jeveration/install", json={})
                if r.status_code >= 400:
                    raise HTTPException(status_code=r.status_code, detail=r.text[:300])
                return NodeJeverationStatus.model_validate(r.json())
        except HTTPException:
            raise
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @router.post(
        "/api/media/nodes/{node_id}/jeveration/pull-weights",
        response_model=NodeJeverationStatus,
    )
    async def pull_node_jeveration_weights(node_id: str) -> NodeJeverationStatus:
        node = _require_online_node(node_id)
        headers: dict[str, str] = {}
        try:
            import os

            from backend.shared.secrets import resolve_secret_value

            hf_tok = resolve_secret_value(os.getenv("HF_TOKEN", ""), vault=cluster.vault) or (
                cluster.vault.get("hf_token") or ""
            )
            if hf_tok.strip():
                headers["x-splitch-hf-token"] = hf_tok.strip()
        except (OSError, PermissionError, ValueError):
            pass
        try:
            async with httpx.AsyncClient(
                timeout=15.0,
                headers=headers or None,
                auth=cluster.agent_auth(),
                verify=cluster.httpx_verify,
            ) as client:
                r = await client.post(f"{node.agent_url}/jeveration/pull-weights", json={})
                if r.status_code >= 400:
                    raise HTTPException(status_code=r.status_code, detail=r.text[:300])
                return NodeJeverationStatus.model_validate(r.json())
        except HTTPException:
            raise
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @router.post("/api/media/nodes/{node_id}/jeveration/start", response_model=NodeJeverationStatus)
    async def start_node_jeveration(
        node_id: str, req: StartJeverationRequest | None = None
    ) -> NodeJeverationStatus:
        node = _require_online_node(node_id)
        payload = (req or StartJeverationRequest()).model_dump()
        try:
            async with httpx.AsyncClient(
                timeout=60.0, auth=cluster.agent_auth(), verify=cluster.httpx_verify
            ) as client:
                r = await client.post(f"{node.agent_url}/jeveration/start", json=payload)
                raise_for_agent_error(r, max_len=400)
                await cluster.poll_all_nodes()
                return NodeJeverationStatus.model_validate(r.json())
        except HTTPException:
            raise
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @router.post("/api/media/nodes/{node_id}/jeveration/stop", response_model=NodeJeverationStatus)
    async def stop_node_jeveration(node_id: str) -> NodeJeverationStatus:
        node = _require_online_node(node_id)
        try:
            async with httpx.AsyncClient(
                timeout=15.0, auth=cluster.agent_auth(), verify=cluster.httpx_verify
            ) as client:
                r = await client.post(f"{node.agent_url}/jeveration/stop", json={})
                if r.status_code >= 400:
                    raise HTTPException(status_code=r.status_code, detail=r.text[:300])
                await cluster.poll_all_nodes()
                return NodeJeverationStatus.model_validate(r.json())
        except HTTPException:
            raise
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @router.get("/api/media/hf/search", response_model=list[MediaHfRepoResult])
    async def search_hf_media_models(
        q: str = "",
        kind: str = "image",
        sort: str = "downloads",
        limit: int = 16,
    ) -> list[MediaHfRepoResult]:
        """Search Hugging Face for diffusion image/video models (.gguf & .safetensors)."""
        clean_q = q.strip()[:120]
        eff_sort = sort if sort in ("downloads", "likes", "lastModified") else "downloads"
        eff_limit = max(1, min(30, limit))
        pipeline = "text-to-video" if kind == "video" else "text-to-image"
        params: dict[str, str | int] = {
            "sort": eff_sort,
            "direction": -1,
            "limit": eff_limit,
            "full": "true",
        }
        if clean_q:
            params["search"] = clean_q
            if kind == "video" and not any(
                tok in clean_q.lower() for tok in ("wan", "ltx", "video", "hunyuan", "mochi", "cogvideo")
            ):
                params["pipeline_tag"] = pipeline
        else:
            params["pipeline_tag"] = pipeline

        try:
            async with httpx.AsyncClient(timeout=12.0) as client:
                r = await client.get("https://huggingface.co/api/models", params=params)
                r.raise_for_status()
                raw_items = r.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise HTTPException(status_code=502, detail=f"Hugging Face search failed: {exc}") from exc

        results: list[MediaHfRepoResult] = []
        for item in raw_items if isinstance(raw_items, list) else []:
            if not isinstance(item, dict):
                continue
            repo_id = str(item.get("id") or "")
            if not repo_id:
                continue
            siblings = item.get("siblings") or []
            media_files = [
                s
                for s in siblings
                if isinstance(s, dict)
                and str(s.get("rfilename") or "").lower().endswith((".gguf", ".safetensors"))
            ]
            if not media_files:
                continue
            results.append(
                MediaHfRepoResult(
                    repo_id=repo_id,
                    downloads=int(item.get("downloads") or 0),
                    likes=int(item.get("likes") or 0),
                    pipeline_tag=str(item.get("pipeline_tag") or ""),
                    last_modified=item.get("lastModified"),
                    gated=bool(item.get("gated")),
                    file_count=len(media_files),
                )
            )
        return results

    @router.get("/api/media/hf/files", response_model=list[MediaHfFile])
    async def list_hf_media_files(repo_id: str) -> list[MediaHfFile]:
        if not re.fullmatch(r"[A-Za-z0-9._\-]+/[A-Za-z0-9._\-]+", repo_id):
            raise HTTPException(status_code=400, detail="Invalid Hugging Face repo_id")
        owner_seg, repo_seg = repo_id.split("/", 1)
        if (
            ".." in owner_seg
            or ".." in repo_seg
            or owner_seg in (".", "..")
            or repo_seg in (".", "..")
        ):
            raise HTTPException(status_code=400, detail="Invalid Hugging Face repo_id")
        try:
            async with httpx.AsyncClient(timeout=12.0) as client:
                r = await client.get(
                    f"https://huggingface.co/api/models/{repo_id}",
                    params={"blobs": "true"},
                )
                r.raise_for_status()
                body = r.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise HTTPException(status_code=502, detail=f"Failed to list repo files: {exc}") from exc

        files: list[MediaHfFile] = []
        for s in body.get("siblings") or []:
            if not isinstance(s, dict):
                continue
            fname = str(s.get("rfilename") or "")
            low = fname.lower()
            if not low.endswith((".gguf", ".safetensors")):
                continue
            size_b = int(s.get("size") or (s.get("lfs") or {}).get("size") or 0)
            files.append(
                MediaHfFile(
                    filename=fname,
                    size_gb=round(size_b / (1024**3), 2) if size_b > 0 else 0.0,
                    format="gguf" if low.endswith(".gguf") else "safetensors",
                )
            )
        files.sort(key=lambda f: (0 if f.format == "gguf" else 1, f.size_gb, f.filename))
        return files

    @router.get("/api/media/jobs", response_model=list[MediaJob])
    async def list_media_jobs() -> list[MediaJob]:
        return sorted(service.jobs.values(), key=lambda j: j.created_at, reverse=True)

    @router.get("/api/media/jobs/{job_id}", response_model=MediaJob)
    async def get_media_job(job_id: str) -> MediaJob:
        job = service.jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Media job not found")
        return job

    @router.post("/api/media/generate", response_model=MediaJob)
    async def create_media_job(req: MediaGenerateRequest) -> MediaJob:
        return await service.start_job(req)

    @router.delete("/api/media/jobs/{job_id}")
    async def delete_media_job(job_id: str) -> dict:
        if not await service.delete_job(job_id):
            raise HTTPException(status_code=404, detail="Media job not found")
        return {"ok": True, "deleted": job_id}

    @router.get("/api/media/files/{filename}")
    async def get_media_file(filename: str):
        p = service.resolve_file_path(filename)
        mime, _ = mimetypes.guess_type(str(p))
        return FileResponse(str(p), media_type=mime or "application/octet-stream")

    @router.post("/v1/images/generations")
    async def openai_images_generations(req: OpenAIImageRequest) -> dict:
        w, h = _parse_size(req.size, 1024, 1024)
        model_name = "" if req.model in ("auto", "image", "") else req.model
        results: list[dict[str, Any]] = []
        for idx in range(req.n):
            job_req = MediaGenerateRequest(
                kind="image",
                prompt=req.prompt,
                negative_prompt=req.negative_prompt,
                node_id=req.node_id,
                model=model_name,
                width=w,
                height=h,
                steps=req.steps,
                cfg_scale=req.cfg_scale,
                seed=(req.seed + idx) if req.seed is not None else None,
                evict_llm_vram=req.evict_llm_vram,
            )
            job = await service.generate_sync(job_req)
            if job.status != "completed" or not job.filename:
                raise HTTPException(status_code=502, detail=job.error or "Image generation failed")
            if req.response_format == "url":
                results.append(
                    {
                        "url": job.file_url,
                        "revised_prompt": req.prompt,
                        "seed": job.seed,
                        "node": job.node_id,
                    }
                )
            else:
                raw = await asyncio.to_thread(service.resolve_file_path(job.filename).read_bytes)
                results.append(
                    {
                        "b64_json": base64.b64encode(raw).decode("ascii"),
                        "url": job.file_url,
                        "revised_prompt": req.prompt,
                        "seed": job.seed,
                        "node": job.node_id,
                    }
                )
        return {"created": int(time.time()), "data": results}

    @router.post("/v1/videos/generations")
    async def openai_videos_generations(req: OpenAIVideoRequest) -> dict:
        w, h = _parse_size(req.size, 768, 512)
        model_name = "" if req.model in ("auto", "video", "") else req.model
        job = await service.generate_sync(
            MediaGenerateRequest(
                kind="video",
                prompt=req.prompt,
                negative_prompt=req.negative_prompt,
                node_id=req.node_id,
                model=model_name,
                width=w,
                height=h,
                steps=req.steps,
                cfg_scale=req.cfg_scale,
                seed=req.seed,
                frames=req.frames,
                fps=req.fps,
                init_image=req.init_image,
                evict_llm_vram=req.evict_llm_vram,
                workflow_json=req.workflow_json,
            )
        )
        if job.status != "completed" or not job.filename:
            raise HTTPException(status_code=502, detail=job.error or "Video generation failed")
        return {
            "created": int(time.time()),
            "data": [
                {
                    "url": job.file_url,
                    "mime_type": job.mime_type,
                    "seed": job.seed,
                    "node": job.node_id,
                    "duration_ms": job.duration_ms,
                }
            ],
        }

    return router, service
