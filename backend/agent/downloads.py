"""
Hugging Face model download helpers (`hf_xet` accelerated + async HTTP fallback)
with live chunked throughput tracking for `splitch-agent`.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import shutil
import threading
import time
from collections import deque
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx

from backend.shared.models import DownloadJob
from backend.shared.tasks import spawn_bg

logger = logging.getLogger("splitch.agent")


class DownloadSpeedTracker:
    """Compute smoothed bytes/sec across chunked downloads using a 3s sliding window."""

    def __init__(self, window_s: float = 3.0) -> None:
        now = time.monotonic()
        self._start = now
        self._last_sample = now
        self._window_s = max(0.5, window_s)
        self._pending_bytes = 0
        self._samples: deque[tuple[float, int]] = deque()

    def record(self, job: DownloadJob, chunk_len: int) -> None:
        self._pending_bytes += chunk_len
        now = time.monotonic()
        if (now - self._last_sample) >= 0.25:
            self._samples.append((now, self._pending_bytes))
            self._pending_bytes = 0
            self._last_sample = now
            cutoff = now - self._window_s
            while self._samples and self._samples[0][0] < cutoff:
                self._samples.popleft()
            if self._samples:
                total_bytes = sum(b for _, b in self._samples)
                span = max(0.4, now - max(self._start, self._samples[0][0] - 0.25))
                avg_rate = total_bytes / span
                job.speed_bytes_per_sec = round(
                    avg_rate
                    if job.speed_bytes_per_sec <= 0.0
                    else (job.speed_bytes_per_sec * 0.75 + avg_rate * 0.25),
                    1,
                )
        elif job.speed_bytes_per_sec <= 0.0:
            elapsed = max(0.1, now - self._start)
            job.speed_bytes_per_sec = round(job.downloaded_bytes / elapsed, 1)


_DownloadSpeedTracker = DownloadSpeedTracker


def resolve_hf_protocol() -> str:
    raw = os.getenv("SPLITCH_HF_PROTOCOL", "").strip().lower()
    if raw in ("auto", "xet", "http"):
        return raw
    if os.getenv("PYTEST_CURRENT_TEST"):
        return "http"
    return "auto"


def make_job_tqdm(
    job: DownloadJob,
    tracker: DownloadSpeedTracker,
    *,
    cap_99: bool = False,
    accumulate_total: bool = False,
    precomputed_total: bool = False,
):
    from tqdm import tqdm as _BaseTqdm

    lock = threading.Lock()

    class _JobTqdm(_BaseTqdm):  # type: ignore[misc]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs.setdefault("disable", True)
            super().__init__(*args, **kwargs)
            desc = str(kwargs.get("desc") or getattr(self, "desc", "") or "").lower()
            unit = str(kwargs.get("unit") or getattr(self, "unit", "") or "").strip().lower()
            is_reconstruction = "reconstruct" in desc
            is_non_byte_bar = bool(unit) and unit not in ("b", "byte", "bytes", "ib")
            self._counted = not is_reconstruction and not is_non_byte_bar
            tot = int(getattr(self, "total", 0) or 0)
            if self._counted and tot > 0:
                with lock:
                    if precomputed_total:
                        # Keep pre-fetched snapshot total locked so tiny metadata files
                        # (e.g. config.json) never overwrite total_bytes and spike to 99.9%.
                        if job.total_bytes <= 0:
                            job.total_bytes = tot
                    elif accumulate_total:
                        job.total_bytes += tot
                    elif cap_99:
                        if job.total_bytes == 0 or tot > job.total_bytes:
                            job.total_bytes = tot
                    else:
                        job.total_bytes = max(job.total_bytes, tot)

        def update(self, n: float = 1) -> bool | None:
            inc = int(n or 0)
            if self._counted and inc > 0:
                with lock:
                    job.downloaded_bytes += inc
                    if job.total_bytes > 0 and job.downloaded_bytes > job.total_bytes:
                        if precomputed_total:
                            job.total_bytes = job.downloaded_bytes
                        else:
                            job.downloaded_bytes = job.total_bytes
                    tracker.record(job, inc)
                    if job.total_bytes > 0:
                        pct = round((job.downloaded_bytes / job.total_bytes) * 100.0, 1)
                        job.percent = min(99.9, pct) if cap_99 else min(100.0, pct)
            return super().update(n)

    return _JobTqdm


_MLX_ALLOW_EXTS = (".safetensors", ".json", ".model", ".tiktoken", ".txt")


def _preflight_mlx_repo_total_bytes(repo_id: str, hf_token: str) -> int:
    """Resolve total download size across matching MLX files before snapshot_download."""
    from huggingface_hub import HfApi

    endpoint = os.getenv("HF_ENDPOINT", "").strip().rstrip("/") or None
    api = HfApi(endpoint=endpoint, token=hf_token or None)
    info = api.model_info(repo_id, files_metadata=True)
    siblings = getattr(info, "siblings", None) or []
    total = 0
    has_safetensors = False
    for sib in siblings:
        rfilename = str(getattr(sib, "rfilename", "") or "")
        low = rfilename.lower()
        if not low.endswith(_MLX_ALLOW_EXTS):
            continue
        if low.endswith(".safetensors"):
            has_safetensors = True
        total += int(getattr(sib, "size", 0) or 0)
    if siblings and not has_safetensors:
        raise ValueError("Repository does not contain MLX .safetensors weights")
    return total


def download_xet_single(
    job: DownloadJob,
    dest: Path,
    staging_dir: Path,
    hf_token: str,
    tracker: DownloadSpeedTracker,
    *,
    repo_filename: str | None = None,
    multi_shard: bool = False,
) -> None:
    from huggingface_hub import hf_hub_download

    if staging_dir.exists():
        shutil.rmtree(staging_dir)
    staging_dir.mkdir(parents=True, exist_ok=True)
    tqdm_cls = make_job_tqdm(
        job, tracker, cap_99=multi_shard, accumulate_total=multi_shard
    )
    try:
        downloaded = hf_hub_download(
            repo_id=job.repo_id,
            filename=repo_filename or job.filename,
            local_dir=str(staging_dir),
            token=hf_token or None,
            tqdm_class=tqdm_cls,
        )
        src = Path(downloaded)
        if not src.is_file():
            raise FileNotFoundError(f"hf_hub_download missing output: {src}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        src.replace(dest)
    finally:
        with contextlib.suppress(OSError):
            if staging_dir.exists():
                shutil.rmtree(staging_dir)


def download_xet_mlx(
    job: DownloadJob,
    dest_dir: Path,
    tmp_dir: Path,
    hf_token: str,
    tracker: DownloadSpeedTracker,
) -> None:
    from huggingface_hub import snapshot_download

    if tmp_dir.exists():
        shutil.rmtree(tmp_dir)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    pre_total = 0
    try:
        pre_total = _preflight_mlx_repo_total_bytes(job.repo_id, hf_token)
    except ValueError:
        raise
    except Exception as exc:  # noqa: BLE001 — fall back to tqdm accumulation if metadata probe fails
        logger.debug("MLX repo size preflight skipped for %s: %s", job.repo_id, exc)
    if pre_total > 0:
        job.total_bytes = pre_total
        job.percent = 0.0
    tqdm_cls = make_job_tqdm(
        job,
        tracker,
        cap_99=True,
        precomputed_total=pre_total > 0,
        accumulate_total=pre_total <= 0,
    )
    try:
        snapshot_download(
            repo_id=job.repo_id,
            local_dir=str(tmp_dir),
            allow_patterns=["*.safetensors", "*.json", "*.model", "*.tiktoken", "*.txt"],
            token=hf_token or None,
            tqdm_class=tqdm_cls,
        )
        if not any(tmp_dir.rglob("*.safetensors")):
            raise ValueError("Repository does not contain MLX .safetensors weights")
        if dest_dir.exists():
            shutil.rmtree(dest_dir)
        tmp_dir.replace(dest_dir)
    except Exception:
        with contextlib.suppress(OSError):
            if tmp_dir.exists():
                shutil.rmtree(tmp_dir)
        raise


def _reset_for_http_fallback(job: DownloadJob) -> None:
    job.downloaded_bytes = 0
    job.total_bytes = 0
    job.percent = 0.0
    job.speed_bytes_per_sec = 0.0


def _model_subdir_name(filename: str) -> str:
    stem = Path(filename).stem
    stem = re.sub(r"-\d{5}-of-\d{5}$", "", stem, flags=re.IGNORECASE)
    sanitized = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._")
    if not sanitized or sanitized.lower() == "mlx":
        return "mlx_model" if sanitized.lower() == "mlx" else "model"
    return sanitized


async def run_hf_download(
    job: DownloadJob,
    *,
    storage_path: str,
    refresh_engine_cb: Callable[[str], Awaitable[None]],
    poll_once_cb: Callable[[], Awaitable[None]],
    async_client_cls: type[httpx.AsyncClient] | None = None,
    hf_token_override: str = "",
    shard_files: list[str] | None = None,
    mmproj_filename: str | None = None,
    invalidate_cache_cb: Callable[[], None] | None = None,
) -> None:
    """Download a single or sharded GGUF/safetensors/Strata model via Xet with HTTP fallback."""
    root = Path(storage_path)
    root.mkdir(parents=True, exist_ok=True)
    targets = [t for t in (shard_files or []) if t] or [job.filename]
    first_safe_name = Path(targets[0]).name
    mmproj_clean = (mmproj_filename or "").strip()
    if mmproj_clean and mmproj_clean not in targets:
        dest_root = root / _model_subdir_name(first_safe_name)
        dest_root.mkdir(parents=True, exist_ok=True)
        targets.append(mmproj_clean)
    else:
        dest_root = root
    is_multi = len(targets) > 1
    first_dest = dest_root / first_safe_name
    hf_base = os.getenv("HF_ENDPOINT", "").strip().rstrip("/") or "https://huggingface.co"
    headers: dict[str, str] = {}
    hf_token = hf_token_override.strip() or os.getenv("HF_TOKEN", "").strip()
    if hf_token:
        headers["Authorization"] = f"Bearer {hf_token}"

    proto = resolve_hf_protocol()
    if proto in ("auto", "xet"):
        xet_tracker = DownloadSpeedTracker()
        job.protocol = "xet"
        try:
            for rel_target in targets:
                safe_name = Path(rel_target).name
                dest = dest_root / safe_name
                staging_dir = dest_root / f".{safe_name}.xet"
                await asyncio.to_thread(
                    download_xet_single,
                    job,
                    dest,
                    staging_dir,
                    hf_token,
                    xet_tracker,
                    repo_filename=rel_target,
                    multi_shard=is_multi,
                )
            if invalidate_cache_cb is not None:
                invalidate_cache_cb()
            job.percent = 100.0
            job.speed_bytes_per_sec = 0.0
            job.status = "completed"
            if first_safe_name.lower().endswith(".gguf"):
                spawn_bg(refresh_engine_cb(first_dest.stem))
            else:
                spawn_bg(poll_once_cb())
            return
        except Exception as exc:  # noqa: BLE001 — fall back to async httpx stream when xet fails
            if proto == "xet":
                job.speed_bytes_per_sec = 0.0
                job.status = "failed"
                job.error = str(exc)
                return
            logger.debug("hf_xet download failed (%s); falling back to HTTP", exc)
            _reset_for_http_fallback(job)

    client_factory = async_client_cls or httpx.AsyncClient
    job.protocol = "http"
    tracker = DownloadSpeedTracker()
    part_paths: list[Path] = []
    try:
        async with client_factory(
            follow_redirects=True,
            timeout=httpx.Timeout(connect=15.0, read=120.0, write=30.0, pool=15.0),
        ) as dl_client:
            known_totals = False
            if is_multi:
                total_sum = 0
                for rel_target in targets:
                    with contextlib.suppress(httpx.HTTPError, ValueError):
                        head_resp = await dl_client.head(
                            f"{hf_base}/{job.repo_id}/resolve/main/{rel_target}",
                            headers=headers,
                        )
                        if head_resp.status_code < 400:
                            total_sum += int(head_resp.headers.get("content-length") or 0)
                if total_sum > 0:
                    job.total_bytes = total_sum
                    known_totals = True

            for rel_target in targets:
                safe_name = Path(rel_target).name
                dest = dest_root / safe_name
                part = dest_root / f"{safe_name}.part"
                part_paths.append(part)
                url = f"{hf_base}/{job.repo_id}/resolve/main/{rel_target}"
                async with dl_client.stream("GET", url, headers=headers) as resp:
                    resp.raise_for_status()
                    shard_len = int(resp.headers.get("content-length") or 0)
                    if not known_totals and shard_len > 0:
                        job.total_bytes = (
                            (job.total_bytes + shard_len) if is_multi else shard_len
                        )
                    with part.open("wb") as f:
                        async for chunk in resp.aiter_bytes(chunk_size=1024 * 1024):
                            if not chunk:
                                continue
                            await asyncio.to_thread(f.write, chunk)
                            job.downloaded_bytes += len(chunk)
                            tracker.record(job, len(chunk))
                            if job.total_bytes > 0:
                                pct = round((job.downloaded_bytes / job.total_bytes) * 100.0, 1)
                                job.percent = min(99.9, pct) if is_multi else min(100.0, pct)
                part.replace(dest)
        if invalidate_cache_cb is not None:
            invalidate_cache_cb()
        job.percent = 100.0
        job.speed_bytes_per_sec = 0.0
        job.status = "completed"
        if first_safe_name.lower().endswith(".gguf"):
            spawn_bg(refresh_engine_cb(first_dest.stem))
        else:
            spawn_bg(poll_once_cb())
    except (httpx.HTTPError, OSError) as exc:
        job.speed_bytes_per_sec = 0.0
        job.status = "failed"
        job.error = str(exc)
        for part in part_paths:
            with contextlib.suppress(OSError):
                if part.exists():
                    part.unlink()


async def run_hf_mlx_download(
    job: DownloadJob,
    *,
    storage_path: str,
    poll_once_cb: Callable[[], Awaitable[None]],
    async_client_cls: type[httpx.AsyncClient] | None = None,
    hf_token_override: str = "",
    invalidate_cache_cb: Callable[[], None] | None = None,
) -> None:
    """Download an MLX safetensors snapshot directory via Xet with HTTP tree fallback."""
    mlx_root = Path(storage_path) / "mlx"
    mlx_root.mkdir(parents=True, exist_ok=True)
    slug = job.repo_id.replace("/", "--")
    dest_dir = mlx_root / slug
    tmp_dir = mlx_root / f".{slug}.part"
    headers: dict[str, str] = {}
    hf_token = hf_token_override.strip() or os.getenv("HF_TOKEN", "").strip()
    if hf_token:
        headers["Authorization"] = f"Bearer {hf_token}"

    proto = resolve_hf_protocol()
    if proto in ("auto", "xet"):
        xet_tracker = DownloadSpeedTracker()
        job.protocol = "xet"
        try:
            await asyncio.to_thread(
                download_xet_mlx, job, dest_dir, tmp_dir, hf_token, xet_tracker
            )
            if invalidate_cache_cb is not None:
                invalidate_cache_cb()
            job.percent = 100.0
            job.speed_bytes_per_sec = 0.0
            job.status = "completed"
            spawn_bg(poll_once_cb())
            return
        except Exception as exc:  # noqa: BLE001 — fall back to async httpx stream when xet fails
            if proto == "xet":
                job.speed_bytes_per_sec = 0.0
                job.status = "failed"
                job.error = str(exc)
                return
            logger.debug("hf_xet MLX snapshot download failed (%s); falling back to HTTP", exc)
            _reset_for_http_fallback(job)

    client_factory = async_client_cls or httpx.AsyncClient
    job.protocol = "http"
    tracker = DownloadSpeedTracker()
    hf_base = os.getenv("HF_ENDPOINT", "").strip().rstrip("/") or "https://huggingface.co"
    try:
        async with client_factory(
            follow_redirects=True,
            timeout=httpx.Timeout(connect=15.0, read=120.0, write=30.0, pool=15.0),
        ) as dl_client:
            tree_resp = await dl_client.get(
                f"{hf_base}/api/models/{job.repo_id}/tree/main",
                params={"recursive": "true"},
                headers=headers,
            )
            tree_resp.raise_for_status()
            entries = tree_resp.json()
            if not isinstance(entries, list):
                raise TypeError("Unexpected HF tree response")

            wanted: list[tuple[str, int]] = []
            for item in entries:
                if not isinstance(item, dict) or item.get("type") != "file":
                    continue
                path_str = str(item.get("path") or "")
                if not path_str or ".." in path_str or path_str.startswith("."):
                    continue
                lo = path_str.lower()
                if lo.endswith((".safetensors", ".json", ".model", ".tiktoken", ".txt")):
                    size_b = int(
                        (item.get("lfs") or {}).get("size") or item.get("size") or 0
                    )
                    wanted.append((path_str, size_b))

            if not any(p.lower().endswith(".safetensors") for p, _ in wanted):
                raise ValueError("Repository does not contain MLX .safetensors weights")

            job.total_bytes = sum(sz for _, sz in wanted)
            if tmp_dir.exists():
                await asyncio.to_thread(shutil.rmtree, tmp_dir)
            tmp_dir.mkdir(parents=True, exist_ok=True)

            for rel_path, _ in wanted:
                out_file = (tmp_dir / rel_path).resolve()
                if not out_file.is_relative_to(tmp_dir.resolve()):
                    continue
                out_file.parent.mkdir(parents=True, exist_ok=True)
                url = f"{hf_base}/{job.repo_id}/resolve/main/{rel_path}"
                async with dl_client.stream("GET", url, headers=headers) as resp:
                    resp.raise_for_status()
                    with out_file.open("wb") as f:
                        async for chunk in resp.aiter_bytes(chunk_size=1024 * 1024):
                            if not chunk:
                                continue
                            await asyncio.to_thread(f.write, chunk)
                            job.downloaded_bytes += len(chunk)
                            tracker.record(job, len(chunk))
                            if job.total_bytes > 0:
                                job.percent = min(
                                    99.9,
                                    round((job.downloaded_bytes / job.total_bytes) * 100.0, 1),
                                )

        if dest_dir.exists():
            await asyncio.to_thread(shutil.rmtree, dest_dir)
        tmp_dir.replace(dest_dir)
        if invalidate_cache_cb is not None:
            invalidate_cache_cb()
        job.percent = 100.0
        job.speed_bytes_per_sec = 0.0
        job.status = "completed"
        spawn_bg(poll_once_cb())
    except (httpx.HTTPError, OSError, TypeError, ValueError) as exc:
        job.speed_bytes_per_sec = 0.0
        job.status = "failed"
        job.error = str(exc)
        with contextlib.suppress(OSError):
            if tmp_dir.exists():
                shutil.rmtree(tmp_dir)
