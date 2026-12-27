"""Local model file scanning, GGUF/HF metadata caching, and single-flight inventory cache."""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import time
from pathlib import Path

from backend.shared.model_capabilities import (
    classify_model_kind,
    infer_model_capabilities,
    is_mmproj_filename,
)
from backend.shared.model_metadata import (
    ModelMetadata,
    read_dir_metadata,
    read_gguf_metadata,
)
from backend.shared.models import LocalModelFile, ModelShardInfo
from backend.shared.tasks import spawn_bg

GGUF_SHARD_RE = re.compile(
    r"^(?P<prefix>.+)-(?P<idx>\d{5})-of-(?P<total>\d{5})\.gguf$", re.IGNORECASE
)
_GGUF_META_CACHE: dict[tuple[str, int, int], ModelMetadata | None] = {}


def cached_gguf_metadata(path: Path) -> ModelMetadata | None:
    try:
        st = path.stat()
        key = (str(path), st.st_mtime_ns, st.st_size)
    except OSError:
        return None
    if key not in _GGUF_META_CACHE:
        if len(_GGUF_META_CACHE) > 512:
            _GGUF_META_CACHE.clear()
        _GGUF_META_CACHE[key] = read_gguf_metadata(path)
    return _GGUF_META_CACHE[key]


def collapse_gguf_shards(raw_entries: list[tuple[Path, float, bool]]) -> list[LocalModelFile]:
    files: list[LocalModelFile] = []
    mmproj_dirs = {
        str(entry.parent)
        for entry, _, _ in raw_entries
        if is_mmproj_filename(entry.name)
    }
    shard_groups: dict[tuple[str, str, int, bool], list[tuple[int, Path, float]]] = {}
    for entry, size_gb, managed in raw_entries:
        m = GGUF_SHARD_RE.match(entry.name)
        if m:
            total_shards = int(m.group("total"))
            idx = int(m.group("idx"))
            if total_shards > 1 and 1 <= idx <= total_shards:
                key = (str(entry.parent), m.group("prefix").lower(), total_shards, managed)
                shard_groups.setdefault(key, []).append((idx, entry, size_gb))
                continue
        meta = cached_gguf_metadata(entry) if entry.suffix.lower() == ".gguf" else None
        is_comp_hint = is_mmproj_filename(entry.name) or (meta.is_component if meta else False)
        has_mmproj = str(entry.parent) in mmproj_dirs and not is_comp_hint
        caps = infer_model_capabilities(
            entry.name,
            has_mmproj=has_mmproj,
            metadata=meta,
            allow_name_vision=has_mmproj or entry.suffix.lower() != ".gguf",
        )
        kind, is_comp = classify_model_kind(entry.name, capabilities=caps, metadata=meta)
        verified_caps: list[str] = []
        if has_mmproj and "vision" in caps:
            verified_caps.append("vision")
        if meta is not None:
            for mc in getattr(meta, "capabilities", ()) or ():
                if mc in ("vision", "embed") and mc not in verified_caps:
                    verified_caps.append(mc)
        files.append(
            LocalModelFile(
                filename=entry.name,
                path=str(entry),
                size_gb=size_gb,
                managed=managed,
                capabilities=caps,
                verified_capabilities=verified_caps,
                capability_source="verified" if verified_caps else "discovered",
                model_kind=kind,  # type: ignore[arg-type]
                is_component=is_comp,
                params_b=meta.params_b if meta else None,
                quant=meta.quant if meta else None,
                source_label=None if managed else "External Directory",
            )
        )
    for (_parent, _prefix_lo, total_shards, managed), parts in shard_groups.items():
        parts.sort(key=lambda item: item[0])
        primary = parts[0][1]
        has_first = parts[0][0] == 1
        present = len(parts)
        meta = cached_gguf_metadata(primary) if primary.suffix.lower() == ".gguf" else None
        has_mmproj = str(primary.parent) in mmproj_dirs
        caps = infer_model_capabilities(
            primary.name,
            has_mmproj=has_mmproj,
            metadata=meta,
            allow_name_vision=has_mmproj or primary.suffix.lower() != ".gguf",
        )
        kind, is_comp = classify_model_kind(primary.name, capabilities=caps, metadata=meta)
        verified_caps: list[str] = []
        if has_mmproj and "vision" in caps:
            verified_caps.append("vision")
        if meta is not None:
            for mc in getattr(meta, "capabilities", ()) or ():
                if mc in ("vision", "embed") and mc not in verified_caps:
                    verified_caps.append(mc)
        files.append(
            LocalModelFile(
                filename=primary.name,
                path=str(primary),
                size_gb=round(sum(sz for _, _, sz in parts), 2),
                managed=managed,
                shard_count=total_shards,
                shards_present=present,
                incomplete_shards=(present != total_shards or not has_first),
                shard_files=[p.name for _, p, _ in parts],
                shards=[ModelShardInfo(filename=p.name, size_gb=sz) for _, p, sz in parts],
                capabilities=caps,
                verified_capabilities=verified_caps,
                capability_source="verified" if verified_caps else "discovered",
                model_kind=kind,  # type: ignore[arg-type]
                is_component=is_comp,
                params_b=meta.params_b if meta else None,
                quant=meta.quant if meta else None,
                source_label=None if managed else "External Directory",
            )
        )
    files.sort(key=lambda f: f.filename.lower())
    return files


def scan_local_ggufs(storage_path: str, extra_model_dirs: list[str]) -> list[LocalModelFile]:
    raw_entries: list[tuple[Path, float, bool]] = []
    seen_paths: set[str] = set()
    primary_root = Path(storage_path)
    if primary_root.exists():
        scan_roots = [primary_root]
        with contextlib.suppress(OSError):
            for sub in sorted(primary_root.iterdir()):
                if sub.is_dir() and sub.name != "mlx" and not sub.name.startswith("."):
                    scan_roots.append(sub)
        for sroot in scan_roots:
            for pat in ("*.gguf", "*.strata"):
                for entry in sorted(sroot.glob(pat)):
                    if not entry.is_file():
                        continue
                    try:
                        size_gb = round(entry.stat().st_size / (1024**3), 2)
                    except OSError:
                        continue
                    resolved = str(entry.resolve())
                    seen_paths.add(resolved)
                    raw_entries.append((entry, size_gb, True))

    for extra in extra_model_dirs:
        root = Path(extra)
        if not root.exists():
            continue
        for pat in ("*.gguf", "*.strata"):
            for entry in sorted(root.rglob(pat)):
                try:
                    if not entry.is_file():
                        continue
                    resolved = str(entry.resolve())
                    if resolved in seen_paths:
                        continue
                    size_bytes = entry.stat().st_size
                    seen_paths.add(resolved)
                    raw_entries.append((entry, round(size_bytes / (1024**3), 2), False))
                except OSError:
                    continue
    return collapse_gguf_shards(raw_entries)


def resolve_hf_hub_cache_dirs() -> list[Path]:
    """Return candidate HuggingFace Hub cache directories honoring standard env vars."""
    candidates: list[Path] = []
    if env_hub := os.getenv("HF_HUB_CACHE", "").strip():
        candidates.append(Path(env_hub))
    if env_home := os.getenv("HF_HOME", "").strip():
        candidates.append(Path(env_home) / "hub")
    if not os.getenv("PYTEST_CURRENT_TEST"):
        if xdg := os.getenv("XDG_CACHE_HOME", "").strip():
            candidates.append(Path(xdg) / "huggingface" / "hub")
        candidates.append(Path.home() / ".cache" / "huggingface" / "hub")
    out: list[Path] = []
    seen: set[str] = set()
    for p in candidates:
        key = str(p)
        if key not in seen and p.is_dir():
            seen.add(key)
            out.append(p)
    return out


def _shallow_dir_bytes(entry: Path) -> int:
    """Fast shallow directory size sum using os.scandir (avoids slow deep rglob walks)."""
    total = 0
    try:
        with os.scandir(entry) as it:
            for de in it:
                with contextlib.suppress(OSError):
                    if de.is_file(follow_symlinks=True):
                        total += de.stat(follow_symlinks=True).st_size
    except OSError:
        return 0
    return total


def scan_local_mlx_models(storage_path: str) -> list[LocalModelFile]:
    files: list[LocalModelFile] = []
    seen_names: set[str] = set()

    def _add_mlx_dir(entry: Path, display_name: str, *, managed: bool) -> None:
        if display_name.lower() in seen_names:
            return
        meta = read_dir_metadata(entry)
        has_weights = False
        try:
            with os.scandir(entry) as it:
                for de in it:
                    low = de.name.lower()
                    if (low.endswith((".safetensors", ".bin"))) and de.is_file(follow_symlinks=True):
                        has_weights = True
                        break
        except OSError:
            return
        if meta is None and not ((entry / "config.json").is_file() and has_weights):
            return
        if not has_weights and not (entry / "model_index.json").is_file():
            return
        total_bytes = _shallow_dir_bytes(entry)
        has_vision_cfg = (entry / "preprocessor_config.json").is_file() or (
            entry / "video_preprocessor_config.json"
        ).is_file()
        caps = infer_model_capabilities(display_name, has_mmproj=has_vision_cfg, metadata=meta)
        kind, is_comp = classify_model_kind(display_name, capabilities=caps, metadata=meta)
        verified_caps: list[str] = []
        if has_vision_cfg and "vision" in caps:
            verified_caps.append("vision")
        if meta is not None:
            for mc in getattr(meta, "capabilities", ()) or ():
                if mc in ("vision", "embed") and mc not in verified_caps:
                    verified_caps.append(mc)
        seen_names.add(display_name.lower())
        files.append(
            LocalModelFile(
                filename=display_name,
                path=str(entry),
                size_gb=round(total_bytes / (1024**3), 2),
                managed=managed,
                format="mlx",
                capabilities=caps,
                verified_capabilities=verified_caps,
                capability_source="verified" if verified_caps else "discovered",
                model_kind=kind,  # type: ignore[arg-type]
                is_component=is_comp,
                params_b=meta.params_b if meta else None,
                quant=meta.quant if meta else None,
                source_label=None if managed else "HF Cache (read-only)",
            )
        )

    mlx_root = Path(storage_path) / "mlx"
    if mlx_root.exists() and mlx_root.is_dir():
        for entry in sorted(mlx_root.iterdir()):
            if entry.is_dir():
                _add_mlx_dir(entry, entry.name, managed=True)

    for hf_hub in resolve_hf_hub_cache_dirs():
        for repo_dir in sorted(hf_hub.glob("models--*")):
            snaps = repo_dir / "snapshots"
            if not snaps.is_dir():
                continue
            repo_id = repo_dir.name[len("models--") :].replace("--", "/", 1)
            snap_target: Path | None = None
            ref_main = repo_dir / "refs" / "main"
            if ref_main.is_file():
                with contextlib.suppress(OSError):
                    rev = ref_main.read_text(encoding="utf-8").strip()
                    if rev and (snaps / rev).is_dir():
                        snap_target = snaps / rev
            if snap_target is None:
                for snap in sorted(snaps.iterdir()):
                    if snap.is_dir():
                        snap_target = snap
                        break
            if snap_target is not None:
                _add_mlx_dir(snap_target, repo_id, managed=False)

    return files


def _dir_mtime_sig(storage_path: str, extra_model_dirs: list[str]) -> tuple[int, ...]:
    """Cheap O(1) directory mtime fingerprint so external file adds/deletes auto-invalidate cache."""
    sig: list[int] = []
    for raw in (storage_path, *extra_model_dirs):
        try:
            sig.append(os.stat(raw).st_mtime_ns)
        except OSError:
            sig.append(0)
    with contextlib.suppress(OSError):
        p = Path(storage_path)
        if p.is_dir():
            for sub in sorted(p.iterdir()):
                if sub.is_dir() and sub.name != "mlx" and not sub.name.startswith("."):
                    with contextlib.suppress(OSError):
                        sig.append(sub.stat().st_mtime_ns)
    return tuple(sig)


class ModelInventoryCache:
    """Single-flight TTL cache for local model file scans so `/files/models` never stalls."""

    def __init__(self, ttl_s: float = 30.0) -> None:
        self.ttl_s = ttl_s
        self._files: list[LocalModelFile] = []
        self._updated_at: float = 0.0
        self._scope_key: tuple[str, tuple[str, ...], tuple[int, ...]] | None = None
        self._lock: asyncio.Lock | None = None
        self._bg_task: asyncio.Task[list[LocalModelFile]] | None = None
        self._generation: int = 0
        self.scan_count: int = 0

    def _get_lock(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    def invalidate(self) -> None:
        self._generation += 1
        self._updated_at = 0.0
        self._scope_key = None

    async def _do_scan(
        self, storage_path: str, extra_model_dirs: list[str], *, force: bool = False
    ) -> list[LocalModelFile]:
        async with self._get_lock():
            sig_before = _dir_mtime_sig(storage_path, extra_model_dirs)
            scope = (storage_path, tuple(extra_model_dirs), sig_before)
            now = time.monotonic()
            if (
                not force
                and self._scope_key == scope
                and self._updated_at > 0.0
                and (now - self._updated_at) < 1.0
            ):
                return list(self._files)
            gen_before = self._generation
            ggufs = await asyncio.to_thread(scan_local_ggufs, storage_path, extra_model_dirs)
            mlxs = await asyncio.to_thread(scan_local_mlx_models, storage_path)
            files = [*ggufs, *mlxs]
            self.scan_count += 1
            sig_after = _dir_mtime_sig(storage_path, extra_model_dirs)
            if self._generation == gen_before and sig_after == sig_before:
                self._files = files
                self._scope_key = (storage_path, tuple(extra_model_dirs), sig_after)
                self._updated_at = time.monotonic()
            else:
                # Directory mutated or cache was invalidated mid-scan; never poison cache with stale snapshot.
                self._files = files
                self._scope_key = None
                self._updated_at = 0.0
            return list(files)

    async def get(
        self,
        storage_path: str,
        extra_model_dirs: list[str],
        *,
        refresh: bool = False,
    ) -> list[LocalModelFile]:
        scope = (storage_path, tuple(extra_model_dirs), _dir_mtime_sig(storage_path, extra_model_dirs))
        now = time.monotonic()
        same_scope = self._scope_key == scope
        has_warm = same_scope and self._updated_at > 0.0
        is_fresh = has_warm and (now - self._updated_at) < self.ttl_s

        if not refresh and is_fresh:
            return list(self._files)

        if not refresh and has_warm:
            if self._bg_task is None or self._bg_task.done():
                self._bg_task = spawn_bg(self._do_scan(storage_path, extra_model_dirs))
            return list(self._files)

        return await self._do_scan(storage_path, extra_model_dirs, force=refresh)
