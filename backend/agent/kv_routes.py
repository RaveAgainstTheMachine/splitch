"""
Tiered KV-Prefix Paging & Instant Post-Eviction Resume routes for `splitch-agent`.

Wraps `llama-server`'s `/slots/{id}?action=save|restore` (`--slot-save-path`) with:
  - Strict key validation (no path traversal)
  - Model-affinity verification (never restore a KV file into a mismatched model)
  - Bounded LRU disk eviction (`SPLITCH_KV_BUDGET_BYTES`, default 16 GiB)
  - Automatic pre-eviction slot snapshotting before VRAM unload (Jeveration / Strata / gaming yield)
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import re
import shutil
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from backend.router.config import default_data_root
from backend.shared.models import (
    KvCacheEntry,
    KvCacheEntryKind,
    KvSlotActionResponse,
    KvSlotForkRequest,
    KvSlotRestoreRequest,
    KvSlotSaveRequest,
    NodeKvCacheStatus,
)

_KEY_RE = re.compile(r"^[a-zA-Z0-9._-]{1,128}$")
_SAFE_SLUG_RE = re.compile(r"[^a-zA-Z0-9._-]+")
DEFAULT_KV_BUDGET_BYTES = 16 * 1024 * 1024 * 1024


def kv_budget_bytes() -> int:
    raw = os.getenv("SPLITCH_KV_BUDGET_BYTES", "").strip()
    if raw:
        with contextlib.suppress(ValueError):
            return max(64 * 1024 * 1024, int(raw))
    return DEFAULT_KV_BUDGET_BYTES


def _configured_slot_save_path() -> str:
    cfg_file = default_data_root() / "engine_runtime.json"
    if not cfg_file.is_file():
        return ""
    with contextlib.suppress(OSError, ValueError):
        raw = json.loads(cfg_file.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            val = str(raw.get("slot_save_path") or "").strip()
            return "" if "\x00" in val else val
    return ""


def configured_kv_slots() -> int:
    """Return configured parallel KV slot count (1..64) from env or engine_runtime.json."""
    env_raw = os.getenv("SPLITCH_KV_SLOTS", "").strip()
    if env_raw:
        with contextlib.suppress(ValueError):
            return max(1, min(64, int(env_raw)))
    cfg_file = default_data_root() / "engine_runtime.json"
    if cfg_file.is_file():
        with contextlib.suppress(OSError, ValueError):
            raw = json.loads(cfg_file.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and raw.get("parallel") is not None:
                return max(1, min(64, int(raw["parallel"])))
    return 1


def detected_engine_build() -> str:
    """Return llama.cpp build/release tag for cross-node KV binary compatibility checks."""
    env_raw = os.getenv("SPLITCH_ENGINE_BUILD", "").strip()
    if env_raw:
        return env_raw[:64]
    meta_file = default_data_root() / "engines" / "llama_meta.json"
    if meta_file.is_file():
        with contextlib.suppress(OSError, ValueError):
            raw = json.loads(meta_file.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                tag = str(raw.get("version") or raw.get("tag") or "").strip()
                if tag:
                    return tag[:64]
    return ""


def kv_cache_dir(storage_root: Path) -> Path:
    override = os.getenv("SPLITCH_KV_CACHE_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    configured = _configured_slot_save_path()
    if configured:
        return Path(configured).expanduser()
    return storage_root / ".splitch_kv_cache"


def validate_kv_key(key: str) -> str:
    cleaned = key.strip()
    if not _KEY_RE.match(cleaned) or ".." in cleaned or cleaned.startswith("."):
        raise HTTPException(
            status_code=400,
            detail="Invalid KV cache key: must match [a-zA-Z0-9._-]{1,128} without '..'",
        )
    return cleaned


def safe_model_slug(model: str) -> str:
    slug = _SAFE_SLUG_RE.sub("_", model.strip()).strip("._")
    return (slug or "default")[:64]


def infer_kv_kind(key: str) -> KvCacheEntryKind:
    if key.startswith("pfx_"):
        return "prefix"
    if key.startswith("conv_"):
        return "conv"
    if key.startswith("branch_"):
        return "branch"
    if key.startswith("evict_"):
        return "evict"
    return "other"


def _index_path(cache_dir: Path) -> Path:
    return cache_dir / "kv_index.json"


def _load_index_sync(cache_dir: Path) -> dict[str, dict[str, Any]]:
    idx_file = _index_path(cache_dir)
    if not idx_file.is_file():
        return {}
    with contextlib.suppress(OSError, ValueError):
        raw = json.loads(idx_file.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return raw
    return {}


def _save_index_sync(cache_dir: Path, data: dict[str, dict[str, Any]]) -> None:
    cache_dir.mkdir(parents=True, exist_ok=True)
    idx_file = _index_path(cache_dir)
    tmp = idx_file.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    tmp.replace(idx_file)


def _scan_and_enforce_lru_sync(
    cache_dir: Path, budget_bytes: int
) -> tuple[list[KvCacheEntry], int]:
    """Scan `.kv` files on disk, reconcile index metadata, and evict oldest LRU if over budget."""
    if not cache_dir.is_dir():
        return [], 0

    meta = _load_index_sync(cache_dir)
    entries: list[KvCacheEntry] = []
    live_keys: set[str] = set()
    for p in cache_dir.iterdir():
        if p.is_symlink() or not p.is_file() or p.suffix != ".kv":
            continue
        if not p.resolve().is_relative_to(cache_dir.resolve()):
            continue
        key = p.stem
        live_keys.add(key)
        try:
            st = p.stat()
        except OSError:
            continue
        m = meta.get(key) if isinstance(meta.get(key), dict) else {}
        raw_kind = str(m.get("kind") or "").strip()
        kind: KvCacheEntryKind = (
            raw_kind
            if raw_kind in ("conv", "prefix", "branch", "evict", "other")
            else infer_kv_kind(key)
        )
        entries.append(
            KvCacheEntry(
                key=key,
                model=str(m.get("model") or ""),
                filename=p.name,
                size_bytes=int(st.st_size),
                n_tokens=int(m.get("n_tokens") or 0),
                updated_at=float(m.get("updated_at") or st.st_mtime),
                kind=kind,
                prefix_hash=str(m.get("prefix_hash") or ""),
            )
        )

    # Sort oldest first for LRU eviction
    entries.sort(key=lambda e: e.updated_at)
    total = sum(e.size_bytes for e in entries)
    evicted = False
    while total > budget_bytes and entries:
        victim = entries.pop(0)
        victim_path = cache_dir / victim.filename
        with contextlib.suppress(OSError):
            victim_path.unlink(missing_ok=True)
        meta.pop(victim.key, None)
        total = max(0, total - victim.size_bytes)
        evicted = True

    stale_keys = [k for k in meta if k not in live_keys]
    if stale_keys or evicted:
        for k in stale_keys:
            meta.pop(k, None)
        with contextlib.suppress(OSError):
            _save_index_sync(cache_dir, meta)

    # Return newest-first for UI display
    entries.sort(key=lambda e: e.updated_at, reverse=True)
    return entries, total


def _record_entry_sync(
    cache_dir: Path,
    key: str,
    model: str,
    n_tokens: int,
    budget_bytes: int,
    *,
    kind: KvCacheEntryKind | None = None,
    prefix_hash: str = "",
) -> int:
    cache_dir.mkdir(parents=True, exist_ok=True)
    kv_file = cache_dir / f"{key}.kv"
    size_bytes = kv_file.stat().st_size if kv_file.is_file() else 0
    meta = _load_index_sync(cache_dir)
    meta[key] = {
        "model": model,
        "n_tokens": n_tokens,
        "updated_at": time.time(),
        "kind": kind or infer_kv_kind(key),
        "prefix_hash": prefix_hash,
    }
    _save_index_sync(cache_dir, meta)
    _scan_and_enforce_lru_sync(cache_dir, budget_bytes)
    return size_bytes


def build_kv_status_snapshot(m: Any) -> NodeKvCacheStatus:
    st = m.state
    snap = getattr(st, "snapshot", None)
    cdir = kv_cache_dir(Path(m.STORAGE_PATH))
    budget = kv_budget_bytes()
    entries, total = _scan_and_enforce_lru_sync(cdir, budget)
    engine_name = str(getattr(snap, "engine", "") or "")
    engine_build = str(getattr(snap, "engine_build", "") or "") or detected_engine_build()
    ctx_len = int(getattr(snap, "context_length", 0) or 0)
    slots_total = max(1, int(getattr(snap, "kv_slots_total", 0) or configured_kv_slots()))
    mlx_pc = bool(getattr(snap, "mlx_installed", False) or getattr(snap, "mlx_healthy", False))
    strata_ok = bool(getattr(snap, "strata_healthy", False))
    return NodeKvCacheStatus(
        node_id=m.NODE_ID,
        enabled=True,
        engine=engine_name,
        engine_build=engine_build,
        context_length=ctx_len,
        slots_total=slots_total,
        mlx_prompt_cache=mlx_pc,
        strata_kv_supported=strata_ok,
        cache_dir=str(cdir),
        budget_bytes=budget,
        total_bytes=total,
        total_files=len(entries),
        hits=getattr(st, "kv_hits", 0),
        saves=getattr(st, "kv_saves", 0),
        restores=getattr(st, "kv_restores", 0),
        last_save_ms=getattr(st, "kv_last_save_ms", None),
        last_restore_ms=getattr(st, "kv_last_restore_ms", None),
        entries=entries,
    )


def _kv_slot_io_timeout_s(size_bytes: int = 0) -> float:
    """Dynamic I/O timeout for llama-server slot save/restore (60s..300s scaled by blob size)."""
    size_gib = max(0.0, float(size_bytes) / (1024.0**3))
    return round(max(60.0, min(300.0, 60.0 + size_gib * 25.0)), 1)


def _advise_cold_disk_sync(kv_file: Path) -> bool:
    """Evict `kv_file` from Linux OS page cache via POSIX_FADV_DONTNEED (no root required)."""
    if not kv_file.is_file() or kv_file.is_symlink():
        return False
    fadvise = getattr(os, "posix_fadvise", None)
    dontneed = getattr(os, "POSIX_FADV_DONTNEED", None)
    if fadvise is None or dontneed is None:
        return False
    try:
        fd = os.open(str(kv_file), os.O_RDONLY)
        try:
            with contextlib.suppress(OSError):
                os.fsync(fd)
            fadvise(fd, 0, 0, dontneed)
            return True
        finally:
            os.close(fd)
    except OSError:
        return False


async def save_slot_kv(
    m: Any,
    key: str,
    model: str = "",
    slot_id: int = 0,
    *,
    kind: KvCacheEntryKind | None = None,
    prefix_hash: str = "",
) -> KvSlotActionResponse:
    clean_key = validate_kv_key(key)
    st = m.state
    if not st.client or not st.snapshot.engine_healthy or st.snapshot.engine != "llama-server":
        return KvSlotActionResponse(
            ok=False,
            action="save",
            key=clean_key,
            model=model,
            detail="Primary llama-server is not healthy",
        )
    cdir = await asyncio.to_thread(kv_cache_dir, Path(m.STORAGE_PATH))
    await asyncio.to_thread(cdir.mkdir, parents=True, exist_ok=True)
    filename = f"{clean_key}.kv"
    params: dict[str, str] = {"action": "save"}
    payload: dict[str, Any] = {"filename": filename}
    if model:
        params["model"] = model
        payload["model"] = model

    t0 = time.perf_counter()
    try:
        resp = await st.client.post(
            f"{m.ENGINE_URL}/slots/{slot_id}",
            params=params,
            json=payload,
            timeout=180.0,
        )
    except httpx.HTTPError as exc:
        return KvSlotActionResponse(
            ok=False,
            action="save",
            key=clean_key,
            model=model,
            filename=filename,
            detail=f"llama-server slot save failed: {exc}",
        )
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    if resp.status_code >= 400:
        return KvSlotActionResponse(
            ok=False,
            action="save",
            key=clean_key,
            model=model,
            filename=filename,
            elapsed_ms=elapsed_ms,
            detail=resp.text[:300],
        )

    n_saved = 0
    with contextlib.suppress(ValueError):
        body = resp.json()
        if isinstance(body, dict):
            n_saved = int(body.get("n_saved") or 0)
            timings = body.get("timings")
            if isinstance(timings, dict) and timings.get("save_ms") is not None:
                elapsed_ms = round(float(timings["save_ms"]), 2)

    size_bytes = await asyncio.to_thread(
        _record_entry_sync,
        cdir,
        clean_key,
        model,
        n_saved,
        kv_budget_bytes(),
        kind=kind,
        prefix_hash=prefix_hash,
    )
    st.kv_saves = getattr(st, "kv_saves", 0) + 1
    st.kv_last_save_ms = elapsed_ms
    return KvSlotActionResponse(
        ok=True,
        action="save",
        key=clean_key,
        model=model,
        filename=filename,
        size_bytes=size_bytes,
        n_tokens=n_saved,
        elapsed_ms=elapsed_ms,
    )


async def restore_slot_kv(
    m: Any,
    key: str,
    model: str = "",
    slot_id: int = 0,
    *,
    cold_disk: bool = False,
) -> KvSlotActionResponse:
    clean_key = validate_kv_key(key)
    st = m.state
    cdir = await asyncio.to_thread(kv_cache_dir, Path(m.STORAGE_PATH))
    filename = f"{clean_key}.kv"
    kv_file = cdir / filename
    if not await asyncio.to_thread(kv_file.is_file):
        return KvSlotActionResponse(
            ok=False,
            action="restore",
            key=clean_key,
            model=model,
            filename=filename,
            detail="KV cache file not found",
        )

    meta = await asyncio.to_thread(_load_index_sync, cdir)
    entry_meta = meta.get(clean_key) if isinstance(meta.get(clean_key), dict) else {}
    stored_model = str(entry_meta.get("model") or "")
    if model and stored_model and stored_model != model:
        return KvSlotActionResponse(
            ok=False,
            action="restore",
            key=clean_key,
            model=model,
            filename=filename,
            detail=f"Model mismatch: cached for '{stored_model}', requested '{model}'",
        )

    if not st.client or not st.snapshot.engine_healthy or st.snapshot.engine != "llama-server":
        return KvSlotActionResponse(
            ok=False,
            action="restore",
            key=clean_key,
            model=model,
            filename=filename,
            detail="Primary llama-server is not healthy",
        )

    params: dict[str, str] = {"action": "restore"}
    payload: dict[str, Any] = {"filename": filename}
    if model:
        params["model"] = model
        payload["model"] = model

    size_bytes_pre = await asyncio.to_thread(
        lambda: kv_file.stat().st_size if kv_file.is_file() else 0
    )
    cold_disk_applied = False
    if cold_disk:
        cold_disk_applied = await asyncio.to_thread(_advise_cold_disk_sync, kv_file)

    t0 = time.perf_counter()
    try:
        resp = await st.client.post(
            f"{m.ENGINE_URL}/slots/{slot_id}",
            params=params,
            json=payload,
            timeout=_kv_slot_io_timeout_s(size_bytes_pre),
        )
    except httpx.HTTPError as exc:
        return KvSlotActionResponse(
            ok=False,
            action="restore",
            key=clean_key,
            model=model,
            filename=filename,
            detail=f"llama-server slot restore failed: {exc}",
        )
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    if resp.status_code >= 400:
        return KvSlotActionResponse(
            ok=False,
            action="restore",
            key=clean_key,
            model=model,
            filename=filename,
            elapsed_ms=elapsed_ms,
            detail=resp.text[:300],
        )

    n_restored = 0
    with contextlib.suppress(ValueError):
        body = resp.json()
        if isinstance(body, dict):
            n_restored = int(body.get("n_restored") or 0)
            timings = body.get("timings")
            if isinstance(timings, dict) and timings.get("restore_ms") is not None:
                elapsed_ms = round(float(timings["restore_ms"]), 2)

    size_bytes = await asyncio.to_thread(lambda: kv_file.stat().st_size if kv_file.is_file() else 0)
    st.kv_restores = getattr(st, "kv_restores", 0) + 1
    st.kv_hits = getattr(st, "kv_hits", 0) + 1
    st.kv_last_restore_ms = elapsed_ms
    return KvSlotActionResponse(
        ok=True,
        action="restore",
        key=clean_key,
        model=model or stored_model,
        filename=filename,
        size_bytes=size_bytes,
        n_tokens=n_restored,
        elapsed_ms=elapsed_ms,
        cold_disk_applied=cold_disk_applied,
    )


async def fork_slot_kv(
    m: Any,
    source_key: str,
    target_key: str,
    model: str = "",
    *,
    kind: KvCacheEntryKind = "branch",
) -> KvSlotActionResponse:
    """Fast hardlink (or atomic copy fallback) of an existing `.kv` snapshot under a new key."""
    clean_src = validate_kv_key(source_key)
    clean_dst = validate_kv_key(target_key)
    cdir = await asyncio.to_thread(kv_cache_dir, Path(m.STORAGE_PATH))
    src_file = cdir / f"{clean_src}.kv"
    dst_file = cdir / f"{clean_dst}.kv"
    t0 = time.perf_counter()

    def _fork_sync() -> tuple[bool, str, str, int, int]:
        if src_file.is_symlink() or not src_file.is_file() or not src_file.resolve().is_relative_to(cdir.resolve()):
            return False, f"Source KV snapshot '{clean_src}' not found", "", 0, 0
        meta = _load_index_sync(cdir)
        src_meta = meta.get(clean_src) if isinstance(meta.get(clean_src), dict) else {}
        stored_model = str(src_meta.get("model") or "")
        if model and stored_model and stored_model != model:
            return (
                False,
                f"Model mismatch: cached for '{stored_model}', requested '{model}'",
                stored_model,
                0,
                0,
            )
        n_tokens = int(src_meta.get("n_tokens") or 0)
        prefix_hash = str(src_meta.get("prefix_hash") or "")
        if clean_src != clean_dst:
            tmp_dst = cdir / f".{clean_dst}.kv.tmp"
            with contextlib.suppress(OSError):
                tmp_dst.unlink(missing_ok=True)
            try:
                os.link(src_file, tmp_dst)
            except OSError:
                shutil.copy2(src_file, tmp_dst)
            tmp_dst.replace(dst_file)
        effective_model = model or stored_model
        size_bytes = _record_entry_sync(
            cdir,
            clean_dst,
            effective_model,
            n_tokens,
            kv_budget_bytes(),
            kind=kind,
            prefix_hash=prefix_hash,
        )
        return True, "", effective_model, size_bytes, n_tokens

    ok, detail, eff_model, size_bytes, n_tokens = await asyncio.to_thread(_fork_sync)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    if not ok:
        return KvSlotActionResponse(
            ok=False,
            action="fork",
            key=clean_dst,
            model=model or eff_model,
            filename=f"{clean_dst}.kv",
            elapsed_ms=elapsed_ms,
            detail=detail,
        )
    return KvSlotActionResponse(
        ok=True,
        action="fork",
        key=clean_dst,
        model=eff_model,
        filename=f"{clean_dst}.kv",
        size_bytes=size_bytes,
        n_tokens=n_tokens,
        elapsed_ms=elapsed_ms,
    )


async def save_active_slots_before_eviction(m: Any, model_id: str) -> bool:
    """Best-effort KV snapshot of slot 0 right before unloading `model_id` from VRAM."""
    st = m.state
    if not st.client or st.snapshot.engine != "llama-server" or not st.snapshot.engine_healthy:
        return False
    key = f"evict_{safe_model_slug(model_id)}_slot0"
    res = await save_slot_kv(m, key=key, model=model_id, slot_id=0)
    return res.ok


def build_kv_agent_router(main_getter: Callable[[], Any]) -> APIRouter:
    """Build `/kv/*` prefix paging endpoints mounted on `splitch-agent`."""
    router = APIRouter()

    @router.get("/kv/status", response_model=NodeKvCacheStatus)
    async def kv_status() -> NodeKvCacheStatus:
        m = main_getter()
        return await asyncio.to_thread(build_kv_status_snapshot, m)

    @router.post("/kv/save", response_model=KvSlotActionResponse)
    async def kv_save(req: KvSlotSaveRequest) -> KvSlotActionResponse:
        m = main_getter()
        return await save_slot_kv(
            m,
            key=req.key,
            model=req.model,
            slot_id=req.slot_id,
            kind=req.kind,
            prefix_hash=req.prefix_hash,
        )

    @router.post("/kv/restore", response_model=KvSlotActionResponse)
    async def kv_restore(req: KvSlotRestoreRequest) -> KvSlotActionResponse:
        m = main_getter()
        return await restore_slot_kv(
            m,
            key=req.key,
            model=req.model,
            slot_id=req.slot_id,
            cold_disk=req.cold_disk,
        )

    @router.post("/kv/fork", response_model=KvSlotActionResponse)
    async def kv_fork(req: KvSlotForkRequest) -> KvSlotActionResponse:
        m = main_getter()
        return await fork_slot_kv(
            m,
            source_key=req.source_key,
            target_key=req.target_key,
            model=req.model,
            kind=req.kind,
        )

    @router.get("/kv/entries/{key}/blob")
    async def kv_export_blob(key: str) -> StreamingResponse:
        m = main_getter()
        clean_key = validate_kv_key(key)
        cdir = await asyncio.to_thread(kv_cache_dir, Path(m.STORAGE_PATH))
        kv_file = cdir / f"{clean_key}.kv"

        def _stat_and_hash_sync() -> tuple[int, dict[str, Any], str, str, int]:
            if kv_file.is_symlink():
                raise PermissionError(f"Symlink KV cache entry blocked: {clean_key}")
            if not kv_file.is_file():
                raise FileNotFoundError(clean_key)
            if not kv_file.resolve().is_relative_to(cdir.resolve()):
                raise PermissionError(f"KV cache entry escapes cache dir: {clean_key}")
            size = kv_file.stat().st_size
            hasher = hashlib.sha256()
            with kv_file.open("rb") as fh:
                while True:
                    chunk = fh.read(256 * 1024)
                    if not chunk:
                        break
                    hasher.update(chunk)
            sha = hasher.hexdigest()
            meta = _load_index_sync(cdir)
            entry_meta = meta.get(clean_key) if isinstance(meta.get(clean_key), dict) else {}
            snap = getattr(m.state, "snapshot", None)
            build = str(getattr(snap, "engine_build", "") or "") or detected_engine_build()
            ctx_len = int(getattr(snap, "context_length", 0) or 0)
            return size, entry_meta, sha, build, ctx_len

        try:
            size, entry_meta, sha, build, ctx_len = await asyncio.to_thread(_stat_and_hash_sync)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(
                status_code=404, detail=f"KV cache entry '{clean_key}' not found"
            ) from exc

        async def _iter_chunks() -> AsyncIterator[bytes]:
            fh = await asyncio.to_thread(kv_file.open, "rb")
            try:
                while True:
                    chunk = await asyncio.to_thread(fh.read, 256 * 1024)
                    if not chunk:
                        break
                    yield chunk
            finally:
                await asyncio.to_thread(fh.close)

        return StreamingResponse(
            _iter_chunks(),
            media_type="application/octet-stream",
            headers={
                "Content-Length": str(size),
                "X-Splitch-KV-Key": clean_key,
                "X-Splitch-KV-Model": str(entry_meta.get("model") or ""),
                "X-Splitch-KV-Kind": str(entry_meta.get("kind") or infer_kv_kind(clean_key)),
                "X-Splitch-KV-Tokens": str(int(entry_meta.get("n_tokens") or 0)),
                "X-Splitch-KV-Prefix-Hash": str(entry_meta.get("prefix_hash") or ""),
                "X-Splitch-KV-Build": build,
                "X-Splitch-KV-Context": str(ctx_len),
                "X-Splitch-KV-Sha256": sha,
            },
        )

    @router.post("/kv/import", response_model=KvSlotActionResponse)
    async def kv_import_blob(request: Request) -> KvSlotActionResponse:
        import secrets as _secrets

        m = main_getter()
        raw_key = (request.headers.get("x-splitch-kv-key") or "").strip()
        clean_key = validate_kv_key(raw_key)
        model = (request.headers.get("x-splitch-kv-model") or "").strip()
        raw_kind = (request.headers.get("x-splitch-kv-kind") or "").strip()
        kind: KvCacheEntryKind = (
            raw_kind
            if raw_kind in ("conv", "prefix", "branch", "evict", "other")
            else infer_kv_kind(clean_key)
        )
        prefix_hash = (request.headers.get("x-splitch-kv-prefix-hash") or "").strip()[:32]
        src_build = (request.headers.get("x-splitch-kv-build") or "").strip()
        expected_sha = (request.headers.get("x-splitch-kv-sha256") or "").strip().lower()
        try:
            n_tokens = max(0, int((request.headers.get("x-splitch-kv-tokens") or "0").strip()))
        except ValueError:
            n_tokens = 0
        try:
            src_ctx = max(0, int((request.headers.get("x-splitch-kv-context") or "0").strip()))
        except ValueError:
            src_ctx = 0

        t0 = time.perf_counter()
        budget = kv_budget_bytes()
        raw_cl = (request.headers.get("content-length") or "").strip()
        if raw_cl:
            try:
                cl_val = int(raw_cl)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail="Invalid Content-Length header") from exc
            if cl_val > budget:
                raise HTTPException(
                    status_code=413,
                    detail=f"KV snapshot ({cl_val} bytes) exceeds node KV budget ({budget} bytes)",
                )

        if not model:
            raise HTTPException(
                status_code=400, detail="Missing required X-Splitch-KV-Model header"
            )
        if (
            not expected_sha
            or len(expected_sha) != 64
            or any(c not in "0123456789abcdef" for c in expected_sha)
        ):
            raise HTTPException(
                status_code=400,
                detail="Missing or invalid X-Splitch-KV-Sha256 header (must be 64-char hex SHA-256)",
            )

        snap = getattr(m.state, "snapshot", None)
        local_build = str(getattr(snap, "engine_build", "") or "") or await asyncio.to_thread(
            detected_engine_build
        )
        local_ctx = int(getattr(snap, "context_length", 0) or 0)
        if not src_build or not local_build:
            return KvSlotActionResponse(
                ok=False,
                action="import",
                key=clean_key,
                model=model,
                filename=f"{clean_key}.kv",
                elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                detail=(
                    f"Missing engine build metadata: source='{src_build or 'missing'}', "
                    f"target='{local_build or 'missing'}'"
                ),
            )
        if src_build != local_build:
            return KvSlotActionResponse(
                ok=False,
                action="import",
                key=clean_key,
                model=model,
                filename=f"{clean_key}.kv",
                elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                detail=f"Engine build mismatch: source '{src_build}' != target '{local_build}'",
            )
        if src_ctx <= 0 or local_ctx <= 0:
            return KvSlotActionResponse(
                ok=False,
                action="import",
                key=clean_key,
                model=model,
                filename=f"{clean_key}.kv",
                elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                detail=(
                    f"Missing context length metadata: source={src_ctx}, target={local_ctx}"
                ),
            )
        if src_ctx != local_ctx:
            return KvSlotActionResponse(
                ok=False,
                action="import",
                key=clean_key,
                model=model,
                filename=f"{clean_key}.kv",
                elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                detail=f"Context length mismatch: source {src_ctx} != target {local_ctx}",
            )

        cdir = await asyncio.to_thread(kv_cache_dir, Path(m.STORAGE_PATH))

        def _open_tmp_sync() -> tuple[Path, Any]:
            cdir.mkdir(parents=True, exist_ok=True)
            tmp_path = cdir / f".{clean_key}.{_secrets.token_hex(6)}.kv.tmp"
            flags = (
                os.O_WRONLY
                | os.O_CREAT
                | os.O_EXCL
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_BINARY", 0)
            )
            fd = os.open(str(tmp_path), flags, 0o600)
            try:
                fh = os.fdopen(fd, "wb")
            except BaseException:
                with contextlib.suppress(OSError):
                    tmp_path.unlink(missing_ok=True)
                raise
            return tmp_path, fh

        tmp, fh = await asyncio.to_thread(_open_tmp_sync)
        hasher = hashlib.sha256()
        bytes_received = 0
        committed = False
        try:
            async for chunk in request.stream():
                if not chunk:
                    continue
                bytes_received += len(chunk)
                if bytes_received > budget:
                    raise HTTPException(
                        status_code=413,
                        detail=f"KV snapshot exceeded node KV budget ({budget} bytes)",
                    )
                hasher.update(chunk)
                await asyncio.to_thread(fh.write, chunk)
            await asyncio.to_thread(fh.close)

            if bytes_received == 0:
                raise HTTPException(status_code=400, detail="Empty KV snapshot payload")
            actual_sha = hasher.hexdigest()
            if actual_sha != expected_sha:
                raise HTTPException(
                    status_code=400,
                    detail=f"KV snapshot SHA-256 mismatch (expected {expected_sha[:12]}, got {actual_sha[:12]})",
                )

            def _commit_sync() -> int:
                dst = cdir / f"{clean_key}.kv"
                os.replace(tmp, dst)
                return _record_entry_sync(
                    cdir,
                    clean_key,
                    model,
                    n_tokens,
                    budget,
                    kind=kind,
                    prefix_hash=prefix_hash,
                )

            size_bytes = await asyncio.to_thread(_commit_sync)
            committed = True
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return KvSlotActionResponse(
                ok=True,
                action="import",
                key=clean_key,
                model=model,
                filename=f"{clean_key}.kv",
                size_bytes=size_bytes,
                n_tokens=n_tokens,
                elapsed_ms=elapsed_ms,
            )
        finally:
            if not fh.closed:
                with contextlib.suppress(OSError):
                    await asyncio.to_thread(fh.close)
            if not committed:
                with contextlib.suppress(OSError):
                    tmp.unlink(missing_ok=True)

    @router.delete("/kv/entries/{key}", response_model=KvSlotActionResponse)
    async def kv_delete_entry(key: str) -> KvSlotActionResponse:
        m = main_getter()
        clean_key = validate_kv_key(key)
        cdir = await asyncio.to_thread(kv_cache_dir, Path(m.STORAGE_PATH))

        def _delete_sync() -> tuple[bool, int]:
            kv_file = cdir / f"{clean_key}.kv"
            existed = kv_file.is_file()
            size = kv_file.stat().st_size if existed else 0
            with contextlib.suppress(OSError):
                kv_file.unlink(missing_ok=True)
            meta = _load_index_sync(cdir)
            if clean_key in meta:
                meta.pop(clean_key, None)
                with contextlib.suppress(OSError):
                    _save_index_sync(cdir, meta)
            return existed, size

        existed, size = await asyncio.to_thread(_delete_sync)
        if not existed:
            raise HTTPException(status_code=404, detail=f"KV cache entry '{clean_key}' not found")
        return KvSlotActionResponse(
            ok=True,
            action="delete",
            key=clean_key,
            filename=f"{clean_key}.kv",
            size_bytes=size,
        )

    @router.post("/kv/clear", response_model=KvSlotActionResponse)
    async def kv_clear() -> KvSlotActionResponse:
        m = main_getter()
        cdir = await asyncio.to_thread(kv_cache_dir, Path(m.STORAGE_PATH))

        def _clear_sync() -> int:
            removed_bytes = 0
            if cdir.is_dir():
                for p in cdir.iterdir():
                    if p.is_file() and p.suffix == ".kv":
                        with contextlib.suppress(OSError):
                            removed_bytes += p.stat().st_size
                            p.unlink(missing_ok=True)
                with contextlib.suppress(OSError):
                    _save_index_sync(cdir, {})
            return removed_bytes

        freed = await asyncio.to_thread(_clear_sync)
        return KvSlotActionResponse(
            ok=True,
            action="clear",
            size_bytes=freed,
            detail="Cleared all KV cache snapshots",
        )

    return router
