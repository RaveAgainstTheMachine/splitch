"""Telemetry probing helpers for storage, LLM engines, Strata, and media sidecars."""

from __future__ import annotations

import contextlib
import logging
import os
import re
import shutil
import sys
from pathlib import Path

import httpx

from backend.shared.model_capabilities import (
    classify_model_kind,
    infer_model_capabilities,
    parse_param_billions,
)
from backend.shared.models import EngineKind, LoadedModel, MediaEngineKind

logger = logging.getLogger("splitch.agent")


def _collect_storage(path_str: str) -> tuple[bool, float, float]:
    p = Path(path_str)
    if sys.platform == "darwin" and path_str.startswith("/Volumes/"):
        parts = p.parts
        if len(parts) >= 3:
            vol_root = Path(parts[0]) / parts[1] / parts[2]
            if not vol_root.exists() or not os.path.ismount(vol_root):
                return False, 0.0, 0.0
    elif sys.platform.startswith("linux") and path_str.startswith(("/mnt/", "/media/")):
        parts = p.parts
        if len(parts) >= 3:
            mnt_root = Path(parts[0]) / parts[1] / parts[2]
            if not mnt_root.exists() or not os.path.ismount(mnt_root):
                return False, 0.0, 0.0
    check_path = p if p.exists() else p.parent
    while not check_path.exists() and check_path != check_path.parent:
        check_path = check_path.parent
    try:
        usage = shutil.disk_usage(check_path)
        return (
            True,
            round(usage.total / (1024**3), 1),
            round(usage.free / (1024**3), 1),
        )
    except OSError:
        return False, 0.0, 0.0


_NON_FIRST_SHARD_RE = re.compile(r"-(\d{5})-of-(\d{5})(?:\.gguf)?$", re.IGNORECASE)


def _normalize_models(payload: dict) -> list[LoadedModel]:
    models: list[LoadedModel] = []
    for item in payload.get("data", []):
        if not isinstance(item, dict) or not item.get("id"):
            continue
        mid = str(item["id"])
        shard_m = _NON_FIRST_SHARD_RE.search(mid)
        if shard_m and int(shard_m.group(1)) > 1 and int(shard_m.group(2)) > 1:
            continue
        raw_status = item.get("status")
        if raw_status is None:
            status_val = "loaded"
        elif isinstance(raw_status, dict):
            val = str(raw_status.get("value", "unloaded")).lower()
            status_val = val if val in ("loaded", "loading", "unloaded") else "unloaded"
        elif isinstance(raw_status, str):
            val = raw_status.lower()
            status_val = val if val in ("loaded", "loading", "unloaded") else "unloaded"
        else:
            status_val = "unloaded"
        extra_tags: list[str] = []
        verified_caps: list[str] = []
        raw_caps = item.get("capabilities")
        if isinstance(raw_caps, list):
            for c in raw_caps:
                if isinstance(c, str):
                    extra_tags.append(c)
                    cl = c.lower()
                    if cl in ("vision", "embed", "embedding"):
                        canon = "embed" if cl == "embedding" else cl
                        if canon not in verified_caps:
                            verified_caps.append(canon)
        explicit_text_only = False
        arch = item.get("architecture")
        if isinstance(arch, dict):
            arch_inp = arch.get("input_modalities")
            if isinstance(arch_inp, list):
                inp_low = [str(x).lower() for x in arch_inp]
                if any(x in ("image", "vision") for x in inp_low):
                    extra_tags.append("vision")
                    if "vision" not in verified_caps:
                        verified_caps.append("vision")
                elif len(inp_low) > 0:
                    explicit_text_only = True
        modalities = item.get("modalities")
        if isinstance(modalities, dict):
            inp = modalities.get("input") or []
            if isinstance(inp, list) and any(str(x).lower() == "image" for x in inp):
                extra_tags.append("vision")
                if "vision" not in verified_caps:
                    verified_caps.append("vision")
        elif isinstance(modalities, list) and any("vision" in str(x).lower() or "image" in str(x).lower() for x in modalities):
            extra_tags.append("vision")
            if "vision" not in verified_caps:
                verified_caps.append("vision")
        caps = infer_model_capabilities(
            mid,
            extra_tags=extra_tags,
            allow_name_vision=not explicit_text_only,
        )
        kind, is_comp = classify_model_kind(mid, capabilities=caps)
        if is_comp:
            continue
        size_bytes = item.get("size_bytes") or item.get("size")
        size_int = int(size_bytes) if isinstance(size_bytes, (int, float)) and size_bytes > 0 else None
        models.append(
            LoadedModel(
                id=mid,
                status=status_val,  # type: ignore[arg-type]
                capabilities=caps,
                verified_capabilities=verified_caps,
                capability_source="verified" if verified_caps else "discovered",
                size_bytes=size_int,
                params_b=parse_param_billions(mid),
                model_kind=kind,  # type: ignore[arg-type]
                is_component=False,
            )
        )
    return models


_OLLAMA_SHOW_CAP_CACHE: dict[str, list[str]] = {}


def _normalize_ollama_models(
    tags_payload: dict,
    ps_payload: dict | None = None,
    show_caps: dict[str, list[str]] | None = None,
) -> list[LoadedModel]:
    running: set[str] = set()
    if isinstance(ps_payload, dict):
        for item in ps_payload.get("models") or []:
            if isinstance(item, dict) and item.get("name"):
                running.add(str(item["name"]))
    models: list[LoadedModel] = []
    for item in tags_payload.get("models") or []:
        if not isinstance(item, dict) or not item.get("name"):
            continue
        mid = str(item["name"])
        details = item.get("details") if isinstance(item.get("details"), dict) else {}
        extra_tags = list((show_caps or {}).get(mid, ()))
        verified_caps: list[str] = []
        for tc in extra_tags:
            tl = tc.lower()
            if tl in ("vision", "embed", "embedding"):
                canon = "embed" if tl == "embedding" else tl
                if canon not in verified_caps:
                    verified_caps.append(canon)
        for fam in details.get("families") or []:
            if isinstance(fam, str) and "clip" in fam.lower():
                extra_tags.append("vision")
                if "vision" not in verified_caps:
                    verified_caps.append("vision")
        caps = infer_model_capabilities(mid, extra_tags=extra_tags)
        kind, is_comp = classify_model_kind(mid, capabilities=caps)
        if is_comp:
            continue
        raw_size = item.get("size")
        size_int = int(raw_size) if isinstance(raw_size, (int, float)) and raw_size > 0 else None
        param_str = str(details.get("parameter_size") or "")
        params_b = parse_param_billions(param_str) if param_str else parse_param_billions(mid)
        quant = str(details.get("quantization_level") or "").strip() or None
        models.append(
            LoadedModel(
                id=mid,
                status="loaded" if mid in running else "unloaded",
                capabilities=caps,
                verified_capabilities=verified_caps,
                capability_source="verified" if verified_caps else "discovered",
                size_bytes=size_int,
                params_b=params_b,
                quant=quant,
                model_kind=kind,  # type: ignore[arg-type]
                is_component=False,
            )
        )
    return models


async def collect_engine_models_with_error(
    client: httpx.AsyncClient,
    *,
    engine_url: str,
    open_ports: set[int] | None = None,
) -> tuple[bool, EngineKind, list[LoadedModel], int | None, str]:
    from backend.shared.loopback import is_loopback_url_listening

    if open_ports is not None and not is_loopback_url_listening(engine_url, open_ports):
        return False, "unknown", [], None, ""

    detected_llama_err = ""

    # 0. Splitch managed MLX-LM or Strata server (/health engine/server tag + /v1/models)
    try:
        h_resp = await client.get(f"{engine_url}/health")
        if h_resp.status_code == 200:
            h_body = h_resp.json()
            if isinstance(h_body, dict):
                h_eng = str(h_body.get("engine") or "").lower()
                h_srv = str(h_body.get("server") or h_body.get("name") or "").lower()
                detected_kind: EngineKind | None = (
                    "mlx-lm"
                    if h_eng == "mlx-lm"
                    else ("strata" if (h_eng == "strata" or "strata" in h_srv) else None)
                )
                if detected_kind is not None:
                    m_resp = await client.get(f"{engine_url}/v1/models")
                    if m_resp.status_code == 200:
                        m_body = m_resp.json()
                        if isinstance(m_body, dict) and isinstance(m_body.get("data"), list):
                            return True, detected_kind, _normalize_models(m_body), None, ""
    except (httpx.HTTPError, ValueError) as exc:
        logger.debug("mlx-lm / strata /health probe skipped: %s", exc)

    # 1. llama-server router mode (/models + optional /props for n_ctx)
    try:
        resp = await client.get(f"{engine_url}/models")
        if resp.status_code == 200:
            body = resp.json()
            if isinstance(body, dict) and isinstance(body.get("data"), list):
                ctx_len: int | None = None
                with contextlib.suppress(httpx.HTTPError, ValueError, TypeError):
                    pr = await client.get(f"{engine_url}/props")
                    if pr.status_code == 200:
                        dgs = pr.json().get("default_generation_settings") or {}
                        if isinstance(dgs.get("n_ctx"), int) and dgs["n_ctx"] > 0:
                            ctx_len = dgs["n_ctx"]
                return True, "llama-server", _normalize_models(body), ctx_len, ""
        elif resp.status_code >= 500:
            detected_llama_err = resp.text.strip()[:300]
    except (httpx.HTTPError, ValueError) as exc:
        logger.debug("llama-server /models probe skipped: %s", exc)

    # 2. Ollama (/api/tags + /api/ps)
    try:
        tags_resp = await client.get(f"{engine_url}/api/tags")
        if tags_resp.status_code == 200:
            tags_json = tags_resp.json()
            if isinstance(tags_json, dict) and isinstance(tags_json.get("models"), list):
                ps_json = None
                with contextlib.suppress(httpx.HTTPError, ValueError):
                    ps_resp = await client.get(f"{engine_url}/api/ps")
                    if ps_resp.status_code == 200:
                        ps_json = ps_resp.json()
                for item in tags_json.get("models") or []:
                    if isinstance(item, dict) and item.get("name"):
                        mname = str(item["name"])
                        if mname not in _OLLAMA_SHOW_CAP_CACHE:
                            with contextlib.suppress(httpx.HTTPError, ValueError):
                                sr = await client.post(
                                    f"{engine_url}/api/show",
                                    json={"model": mname},
                                )
                                if sr.status_code == 200:
                                    sbody = sr.json()
                                    raw_caps = sbody.get("capabilities") if isinstance(sbody, dict) else None
                                    _OLLAMA_SHOW_CAP_CACHE[mname] = (
                                        [str(c) for c in raw_caps if isinstance(c, str)]
                                        if isinstance(raw_caps, list)
                                        else []
                                    )
                return True, "ollama", _normalize_ollama_models(tags_json, ps_json, _OLLAMA_SHOW_CAP_CACHE), None, ""
    except (httpx.HTTPError, ValueError) as exc:
        logger.debug("ollama /api/tags probe skipped: %s", exc)

    # 3. Generic OpenAI-compatible server (LM Studio, vLLM, KoboldCpp, SGLang, MLX, Strata, llama-server)
    try:
        resp = await client.get(f"{engine_url}/v1/models")
        if resp.status_code == 200:
            body = resp.json()
            if isinstance(body, dict) and isinstance(body.get("data"), list):
                data_list = body.get("data") or []
                is_mlx = any(
                    isinstance(m, dict) and str(m.get("owned_by") or "").lower() == "mlx-lm"
                    for m in data_list
                )
                is_strata = any(
                    isinstance(m, dict)
                    and (
                        str(m.get("owned_by") or "").lower() == "strata"
                        or str(m.get("id") or "").lower() == "strata"
                        or str(m.get("id") or "").lower().startswith("strata-")
                    )
                    for m in data_list
                )
                kind: EngineKind = "mlx-lm" if is_mlx else ("strata" if is_strata else "openai")
                return True, kind, _normalize_models(body), None, ""
        elif resp.status_code >= 500 and not detected_llama_err:
            detected_llama_err = resp.text.strip()[:300]
    except (httpx.HTTPError, ValueError) as exc:
        logger.debug("openai /v1/models probe skipped: %s", exc)

    # Check if llama-server is alive (/props 200) even when /models returned 500 (e.g. macOS TCC EPERM)
    if detected_llama_err:
        with contextlib.suppress(httpx.HTTPError, ValueError):
            pr = await client.get(f"{engine_url}/props")
            if pr.status_code == 200:
                msg = detected_llama_err
                if "Operation not permitted" in msg and (
                    "/Volumes/" in msg or ".cache/huggingface" in msg
                ):
                    msg = f"{msg} (Grant Full Disk Access to llama-server in macOS Privacy & Security)"
                return False, "llama-server", [], None, msg

    return False, "unknown", [], None, detected_llama_err


async def _collect_engine_models(
    client: httpx.AsyncClient,
    *,
    engine_url: str,
    open_ports: set[int] | None = None,
) -> tuple[bool, EngineKind, list[LoadedModel], int | None]:
    healthy, kind, models, ctx_len, _err = await collect_engine_models_with_error(
        client, engine_url=engine_url, open_ports=open_ports
    )
    return healthy, kind, models, ctx_len


async def _probe_strata_sidecar(
    client: httpx.AsyncClient,
    *,
    strata_url: str,
    engine_url: str,
    open_ports: set[int] | None = None,
) -> tuple[bool, str, list[LoadedModel]]:
    """Probe the managed Strata sidecar (`127.0.0.1:8085`) without blocking hot paths."""
    from backend.shared.loopback import is_loopback_url_listening

    if strata_url == engine_url:
        return False, "", []
    if open_ports is not None and not is_loopback_url_listening(strata_url, open_ports):
        return False, "", []
    try:
        r = await client.get(f"{strata_url}/v1/models", timeout=1.0)
        if r.status_code == 200:
            body = r.json()
            if isinstance(body, dict) and isinstance(body.get("data"), list):
                models = _normalize_models(body)
                active = next((m.id for m in models if m.status == "loaded"), models[0].id if models else "")
                return True, active, models
    except (httpx.HTTPError, ValueError):
        pass
    try:
        hr = await client.get(f"{strata_url}/health", timeout=0.8)
        if hr.status_code == 200:
            hb = hr.json()
            active = str(hb.get("model") or hb.get("active_model") or "") if isinstance(hb, dict) else ""
            models = (
                [
                    LoadedModel(
                        id=active,
                        status="loaded",
                        capabilities=infer_model_capabilities(active),
                    )
                ]
                if active
                else []
            )
            return True, active, models
    except (httpx.HTTPError, ValueError):
        pass
    return False, "", []


def _scan_on_disk_mlx_loaded_models(storage_path: str) -> list[LoadedModel]:
    """Return on-disk managed MLX snapshots as unloaded `LoadedModel` entries."""
    from backend.agent.model_files import scan_local_mlx_models

    if not storage_path:
        return []
    mlx_root = Path(storage_path) / "mlx"
    out: list[LoadedModel] = []
    for cf in scan_local_mlx_models(storage_path):
        if cf.is_component or not cf.managed:
            continue
        model_id = cf.filename.replace("--", "/")
        mtime: float | None = None
        entry = mlx_root / cf.filename
        with contextlib.suppress(OSError):
            if entry.exists():
                mtime = entry.stat().st_mtime
        out.append(
            LoadedModel(
                id=model_id,
                status="unloaded",
                capabilities=list(cf.capabilities or ()),
                verified_capabilities=list(cf.verified_capabilities or ()),
                capability_source="verified" if cf.verified_capabilities else "discovered",
                size_bytes=int(cf.size_gb * (1024**3)) if cf.size_gb > 0 else None,
                params_b=cf.params_b,
                quant=cf.quant,
                model_kind=cf.model_kind,
                is_component=False,
                downloaded_at=mtime,
            )
        )
    return out


async def _probe_mlx_sidecar(
    client: httpx.AsyncClient,
    *,
    mlx_url: str,
    engine_url: str,
    engine_kind: EngineKind,
    storage_path: str,
    mlx_installed: bool,
    open_ports: set[int] | None = None,
) -> tuple[bool, str, list[LoadedModel]]:
    """Probe the concurrent Apple Silicon `mlx-lm` sidecar without blocking hot paths.

    When `mlx_installed=True` and the sidecar is idle, still returns on-disk managed MLX
    models as `status="unloaded"` so they remain visible in telemetry, Alias Editor, and
    Auto-Aliases and auto-launch on first request.
    """
    import sys

    from backend.shared.loopback import is_loopback_url_listening

    if mlx_url == engine_url or engine_kind == "mlx-lm":
        return False, "", []
    if sys.platform != "darwin" and not mlx_installed:
        return False, "", []

    on_disk = _scan_on_disk_mlx_loaded_models(storage_path) if mlx_installed else []
    if open_ports is not None and not is_loopback_url_listening(mlx_url, open_ports):
        return False, "", on_disk
    by_id: dict[str, LoadedModel] = {m.id: m for m in on_disk}
    by_id_norm: dict[str, LoadedModel] = {m.id.replace("/", "--"): m for m in on_disk}

    try:
        r = await client.get(f"{mlx_url}/v1/models", timeout=1.0)
        if r.status_code == 200:
            body = r.json()
            if isinstance(body, dict) and isinstance(body.get("data"), list):
                live = _normalize_models(body)
                merged: list[LoadedModel] = []
                seen: set[str] = set()
                for m in live:
                    seen.add(m.id)
                    disk = by_id.get(m.id) or by_id_norm.get(m.id.replace("/", "--"))
                    if disk is not None:
                        caps = list(dict.fromkeys([*(m.capabilities or ()), *(disk.capabilities or ())]))
                        m = m.model_copy(
                            update={
                                "size_bytes": m.size_bytes or disk.size_bytes,
                                "params_b": m.params_b if m.params_b is not None else disk.params_b,
                                "quant": m.quant or disk.quant,
                                "capabilities": caps,
                                "model_kind": disk.model_kind if m.model_kind == "llm" else m.model_kind,
                                "downloaded_at": m.downloaded_at or disk.downloaded_at,
                            }
                        )
                    merged.append(m)
                for d in on_disk:
                    if d.id not in seen:
                        merged.append(d)
                active = next(
                    (m.id for m in merged if m.status == "loaded"),
                    "",
                )
                return True, active, merged
    except (httpx.HTTPError, ValueError):
        pass

    return False, "", on_disk


async def _probe_single_media_url(
    client: httpx.AsyncClient, base: str
) -> tuple[bool, MediaEngineKind, list[str]]:
    # 1. ComfyUI (/system_stats + /object_info/CheckpointLoaderSimple)
    try:
        r = await client.get(f"{base}/system_stats", timeout=1.2)
        if r.status_code == 200:
            body = r.json()
            if isinstance(body, dict) and ("system" in body or "devices" in body):
                models: list[str] = []
                with contextlib.suppress(httpx.HTTPError, ValueError, TypeError):
                    obj = await client.get(f"{base}/object_info/CheckpointLoaderSimple", timeout=1.5)
                    if obj.status_code == 200:
                        req_inputs = (
                            obj.json()
                            .get("CheckpointLoaderSimple", {})
                            .get("input", {})
                            .get("required", {})
                        )
                        ckpts = req_inputs.get("ckpt_name", [[]])[0]
                        if isinstance(ckpts, list):
                            models.extend(str(c) for c in ckpts[:60])
                with contextlib.suppress(httpx.HTTPError, ValueError, TypeError):
                    uobj = await client.get(f"{base}/object_info/UNETLoader", timeout=1.5)
                    if uobj.status_code == 200:
                        req_inputs = (
                            uobj.json().get("UNETLoader", {}).get("input", {}).get("required", {})
                        )
                        unets = req_inputs.get("unet_name", [[]])[0]
                        if isinstance(unets, list):
                            for u in unets[:40]:
                                if str(u) not in models:
                                    models.append(str(u))
                return True, "comfyui", models
    except (httpx.HTTPError, ValueError):
        pass

    # 2. stable-diffusion.cpp `sd-server` (/sdapi/v1/sd-models or /v1/models or /health)
    try:
        r = await client.get(f"{base}/v1/models", timeout=1.2)
        if r.status_code == 200:
            body = r.json()
            if isinstance(body, dict) and isinstance(body.get("data"), list):
                m_ids = [str(m.get("id")) for m in body["data"] if isinstance(m, dict) and m.get("id")]
                # Distinguish sd-server vs generic OpenAI images server
                srv_hdr = (r.headers.get("server") or "").lower()
                is_sd = "sd" in srv_hdr or "stable-diffusion" in srv_hdr or base.endswith(":8082")
                return True, ("sd-server" if is_sd else "openai-images"), m_ids
    except (httpx.HTTPError, ValueError):
        pass

    try:
        r = await client.get(f"{base}/sdapi/v1/sd-models", timeout=1.2)
        if r.status_code == 200 and isinstance(r.json(), list):
            m_ids = [
                str(m.get("title") or m.get("model_name"))
                for m in r.json()
                if isinstance(m, dict) and (m.get("title") or m.get("model_name"))
            ]
            return True, "sd-server", m_ids[:60]
    except (httpx.HTTPError, ValueError):
        pass

    return False, "none", []


async def _collect_media_engine(
    client: httpx.AsyncClient,
    *,
    media_url: str,
    engine_url: str,
    open_ports: set[int] | None = None,
) -> tuple[bool, MediaEngineKind, str, list[str]]:
    import asyncio

    from backend.shared.loopback import is_loopback_url_listening, listening_loopback_ports

    candidates: list[str] = []
    if media_url:
        candidates.append(media_url)
    else:
        for default_url in ("http://127.0.0.1:8082", "http://127.0.0.1:8188"):
            if default_url != engine_url:
                candidates.append(default_url)

    resolved_ports = (
        open_ports
        if open_ports is not None
        else await asyncio.to_thread(listening_loopback_ports)
    )
    for base in candidates:
        if not is_loopback_url_listening(base, resolved_ports):
            continue
        ok, kind, models = await _probe_single_media_url(client, base)
        if ok:
            return True, kind, base, models
    return False, "none", media_url, []
