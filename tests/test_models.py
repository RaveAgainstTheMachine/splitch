"""Unit tests for shared models and agent download speed tracking."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest

from backend.agent import main as agent_mod
from backend.shared.models import DownloadJob


@contextmanager
def _loopback_hf_server(handler_cls: type[BaseHTTPRequestHandler]):
    """Run a real loopback HTTP server standing in for Hugging Face endpoints."""
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        host, port = srv.server_address
        yield f"http://{host}:{port}"
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)


def _patch_hf_redirect(monkeypatch: pytest.MonkeyPatch, base_url: str) -> None:
    """Redirect https://huggingface.co requests to the local loopback server."""
    orig_async_client = httpx.AsyncClient

    class _LoopbackAsyncClient(orig_async_client):
        def build_request(self, method: str, url: Any, *args: Any, **kwargs: Any) -> httpx.Request:
            url_str = str(url)
            if url_str.startswith("https://huggingface.co"):
                url = base_url + url_str.removeprefix("https://huggingface.co")
            return super().build_request(method, url, *args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _LoopbackAsyncClient)


def test_download_job_speed_default_and_roundtrip() -> None:
    job = DownloadJob(id="dl-1", node_id="n1", repo_id="org/repo", filename="model.gguf")
    assert job.speed_bytes_per_sec == 0.0
    assert job.protocol == ""

    updated = DownloadJob.model_validate(
        {**job.model_dump(), "speed_bytes_per_sec": 42_500.5, "protocol": "xet"}
    )
    assert updated.speed_bytes_per_sec == 42_500.5
    assert updated.protocol == "xet"

    http_job = DownloadJob.model_validate({**job.model_dump(), "protocol": "http"})
    assert http_job.protocol == "http"


def test_download_speed_tracker_updates_and_smooths() -> None:
    job = DownloadJob(id="dl-2", node_id="n1", repo_id="org/repo", filename="model.gguf")
    tracker = agent_mod._DownloadSpeedTracker()

    # Initial chunk before the 0.4s window still sets a positive initial speed.
    job.downloaded_bytes += 4096
    tracker.record(job, 4096)
    first_speed = job.speed_bytes_per_sec
    assert first_speed > 0.0

    # After >= 0.4s, speed is EMA-smoothed with the new window throughput.
    time.sleep(0.45)
    job.downloaded_bytes += 131_072
    tracker.record(job, 131_072)
    assert job.speed_bytes_per_sec > 0.0
    assert job.speed_bytes_per_sec != first_speed


async def test_run_hf_download_tracks_speed_and_resets_on_complete_and_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(agent_mod, "STORAGE_PATH", str(tmp_path))
    monkeypatch.setattr(agent_mod, "ENGINE_URL", "http://127.0.0.1:1")

    chunk_sent = threading.Event()
    allow_finish = threading.Event()
    mode = {"fail": False}

    class _HfHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if mode["fail"]:
                # Send >1 MiB chunk with larger Content-Length so aiter_bytes yields before EOF.
                self.send_response(200)
                self.send_header("Content-Length", str(2 * 1024 * 1024))
                self.end_headers()
                self.wfile.write(b"x" * (1024 * 1024))
                self.wfile.flush()
                chunk_sent.set()
                allow_finish.wait(timeout=2.0)
                return

            payload_a = b"a" * (1024 * 1024)
            payload_b = b"b" * 4096
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload_a) + len(payload_b)))
            self.end_headers()
            self.wfile.write(payload_a)
            self.wfile.flush()
            chunk_sent.set()
            allow_finish.wait(timeout=2.0)
            self.wfile.write(payload_b)
            self.wfile.flush()

        def log_message(self, format: str, *args: object) -> None:
            return

    with _loopback_hf_server(_HfHandler) as base_url:
        _patch_hf_redirect(monkeypatch, base_url)

        # Completion path
        job = DownloadJob(id="dl-ok", node_id="n1", repo_id="org/repo", filename="m.safetensors")
        task = asyncio.create_task(agent_mod._run_hf_download(job))
        await asyncio.to_thread(chunk_sent.wait, 2.0)
        for _ in range(100):
            if job.speed_bytes_per_sec > 0.0:
                break
            await asyncio.sleep(0.01)
        assert job.speed_bytes_per_sec > 0.0
        allow_finish.set()
        await task
        assert job.status == "completed"
        assert job.percent == 100.0
        assert job.speed_bytes_per_sec == 0.0
        assert (tmp_path / "m.safetensors").stat().st_size == 1024 * 1024 + 4096

        # Failure path
        mode["fail"] = True
        chunk_sent.clear()
        allow_finish.clear()
        fail_job = DownloadJob(
            id="dl-err", node_id="n1", repo_id="org/repo", filename="bad.safetensors"
        )
        fail_task = asyncio.create_task(agent_mod._run_hf_download(fail_job))
        await asyncio.to_thread(chunk_sent.wait, 2.0)
        for _ in range(100):
            if fail_job.speed_bytes_per_sec > 0.0:
                break
            await asyncio.sleep(0.01)
        assert fail_job.speed_bytes_per_sec > 0.0
        allow_finish.set()
        await fail_task
        assert fail_job.status == "failed"
        assert fail_job.speed_bytes_per_sec == 0.0


async def test_run_hf_mlx_download_tracks_speed_and_resets_on_complete_and_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(agent_mod, "STORAGE_PATH", str(tmp_path))
    monkeypatch.setattr(agent_mod, "ENGINE_URL", "http://127.0.0.1:1")

    chunk_sent = threading.Event()
    allow_finish = threading.Event()
    mode = {"fail_second": False}

    class _MlxHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path.startswith("/api/models/org/mlx-repo/tree/main"):
                tree = [
                    {"type": "file", "path": "model.safetensors", "size": 1024 * 1024 + 4096},
                    {"type": "file", "path": "config.json", "size": 12},
                ]
                body = json.dumps(tree).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if self.path.endswith("/model.safetensors"):
                self.send_response(200)
                self.send_header("Content-Length", str(1024 * 1024 + 4096))
                self.end_headers()
                self.wfile.write(b"w" * (1024 * 1024))
                self.wfile.flush()
                chunk_sent.set()
                allow_finish.wait(timeout=2.0)
                self.wfile.write(b"w" * 4096)
                self.wfile.flush()
                return

            if self.path.endswith("/config.json"):
                if mode["fail_second"]:
                    self.send_response(500)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                cfg_bytes = b'{"ok": true}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(cfg_bytes)))
                self.end_headers()
                self.wfile.write(cfg_bytes)
                return

            self.send_response(404)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            return

    with _loopback_hf_server(_MlxHandler) as base_url:
        _patch_hf_redirect(monkeypatch, base_url)

        # Completion path
        job = DownloadJob(id="mlx-ok", node_id="n1", repo_id="org/mlx-repo", filename="org--mlx")
        task = asyncio.create_task(agent_mod._run_hf_mlx_download(job))
        await asyncio.to_thread(chunk_sent.wait, 2.0)
        for _ in range(100):
            if job.speed_bytes_per_sec > 0.0:
                break
            await asyncio.sleep(0.01)
        assert job.speed_bytes_per_sec > 0.0
        allow_finish.set()
        await task
        assert job.status == "completed"
        assert job.percent == 100.0
        assert job.speed_bytes_per_sec == 0.0
        assert (tmp_path / "mlx" / "org--mlx-repo" / "model.safetensors").is_file()

        # Failure path (after weights streamed speed > 0.0, config.json returns 500)
        mode["fail_second"] = True
        chunk_sent.clear()
        allow_finish.clear()
        fail_job = DownloadJob(
            id="mlx-err", node_id="n1", repo_id="org/mlx-repo", filename="org--mlx"
        )
        fail_task = asyncio.create_task(agent_mod._run_hf_mlx_download(fail_job))
        await asyncio.to_thread(chunk_sent.wait, 2.0)
        for _ in range(100):
            if fail_job.speed_bytes_per_sec > 0.0:
                break
            await asyncio.sleep(0.01)
        assert fail_job.speed_bytes_per_sec > 0.0
        allow_finish.set()
        await fail_task
        assert fail_job.status == "failed"
        assert fail_job.speed_bytes_per_sec == 0.0


def test_resolve_hf_protocol(monkeypatch: pytest.MonkeyPatch) -> None:
    # Under pytest with env unset -> "http"
    monkeypatch.delenv("SPLITCH_HF_PROTOCOL", raising=False)
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "test_resolve_hf_protocol")
    assert agent_mod._resolve_hf_protocol() == "http"

    # Explicit overrides (including whitespace / mixed case)
    for raw, expected in [
        ("auto", "auto"),
        ("xet", "xet"),
        ("http", "http"),
        ("  XET ", "xet"),
        ("Auto", "auto"),
    ]:
        monkeypatch.setenv("SPLITCH_HF_PROTOCOL", raw)
        assert agent_mod._resolve_hf_protocol() == expected

    # Unrecognized value falls back to pytest/prod default
    monkeypatch.setenv("SPLITCH_HF_PROTOCOL", "ftp")
    assert agent_mod._resolve_hf_protocol() == "http"

    # Production environment (no PYTEST_CURRENT_TEST, unset env) -> "auto"
    monkeypatch.delenv("SPLITCH_HF_PROTOCOL", raising=False)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    assert agent_mod._resolve_hf_protocol() == "auto"

    monkeypatch.setenv("SPLITCH_HF_PROTOCOL", "invalid")
    assert agent_mod._resolve_hf_protocol() == "auto"


def test_make_job_tqdm_updates_bytes_percent_and_speed() -> None:
    job = DownloadJob(id="tqdm-1", node_id="n1", repo_id="org/repo", filename="m.gguf")
    tracker = agent_mod._DownloadSpeedTracker()
    tqdm_cls = agent_mod._make_job_tqdm(job, tracker, cap_99=False)

    bar = tqdm_cls(total=1000)
    assert job.total_bytes == 1000
    bar.update(250)
    assert job.downloaded_bytes == 250
    assert job.percent == 25.0
    assert job.speed_bytes_per_sec > 0.0

    bar.update(0)
    assert job.downloaded_bytes == 250

    bar.update(750)
    assert job.downloaded_bytes == 1000
    assert job.percent == 100.0
    bar.close()

    # cap_99=True caps percent at 99.9 even at 100% of total_bytes
    mlx_job = DownloadJob(id="tqdm-2", node_id="n1", repo_id="org/mlx", filename="org--mlx")
    mlx_tracker = agent_mod._DownloadSpeedTracker()
    mlx_tqdm_cls = agent_mod._make_job_tqdm(mlx_job, mlx_tracker, cap_99=True)
    mlx_bar = mlx_tqdm_cls(total=500)
    mlx_bar.update(500)
    assert mlx_job.total_bytes == 500
    assert mlx_job.downloaded_bytes == 500
    assert mlx_job.percent == 99.9
    mlx_bar.close()


async def test_run_hf_download_xet_success_and_auto_fallback_to_http(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import huggingface_hub

    monkeypatch.setattr(agent_mod, "STORAGE_PATH", str(tmp_path))
    monkeypatch.setattr(agent_mod, "ENGINE_URL", "http://127.0.0.1:1")

    http_hits = {"count": 0}
    payload = b"fallback-http-weights-" * 64

    class _FallbackHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            http_hits["count"] += 1
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            self.wfile.flush()

        def log_message(self, format: str, *args: object) -> None:
            return

    # 1) Direct xet success
    def _ok_hf_hub_download(**kwargs: Any) -> str:
        local_dir = Path(kwargs["local_dir"])
        out_path = local_dir / kwargs["filename"]
        out_path.parent.mkdir(parents=True, exist_ok=True)
        data = b"xet-native-payload"
        out_path.write_bytes(data)
        bar = kwargs["tqdm_class"](total=len(data))
        bar.update(len(data))
        bar.close()
        return str(out_path)

    monkeypatch.setenv("SPLITCH_HF_PROTOCOL", "auto")
    monkeypatch.setattr(huggingface_hub, "hf_hub_download", _ok_hf_hub_download)  # allow-mock: external huggingface_hub boundary
    with _loopback_hf_server(_FallbackHandler) as base_url:
        _patch_hf_redirect(monkeypatch, base_url)
        xet_job = DownloadJob(
            id="dl-xet-ok", node_id="n1", repo_id="org/repo", filename="ok.safetensors"
        )
        await agent_mod._run_hf_download(xet_job)
        assert xet_job.protocol == "xet"
        assert xet_job.status == "completed"
        assert xet_job.percent == 100.0
        assert xet_job.speed_bytes_per_sec == 0.0
        assert xet_job.downloaded_bytes == len(b"xet-native-payload")
        assert (tmp_path / "ok.safetensors").read_bytes() == b"xet-native-payload"
        assert http_hits["count"] == 0

        # 2) Auto mode: xet fails after partial progress -> counters reset & falls back to HTTP
        def _failing_after_progress(**kwargs: Any) -> str:
            bar = kwargs["tqdm_class"](total=999_999)
            bar.update(12_345)
            bar.close()
            raise RuntimeError("simulated xet transport failure")

        monkeypatch.setattr(huggingface_hub, "hf_hub_download", _failing_after_progress)  # allow-mock: external huggingface_hub boundary
        fb_job = DownloadJob(
            id="dl-auto-fb", node_id="n1", repo_id="org/repo", filename="fb.safetensors"
        )
        await agent_mod._run_hf_download(fb_job)
        assert fb_job.protocol == "http"
        assert fb_job.status == "completed"
        assert fb_job.percent == 100.0
        assert fb_job.speed_bytes_per_sec == 0.0
        assert fb_job.total_bytes == len(payload)
        assert fb_job.downloaded_bytes == len(payload)
        assert (tmp_path / "fb.safetensors").read_bytes() == payload
        assert http_hits["count"] == 1

        # 3) Forced xet mode: xet fails -> marks failed without HTTP fallback
        monkeypatch.setenv("SPLITCH_HF_PROTOCOL", "xet")
        forced_job = DownloadJob(
            id="dl-xet-only-fail", node_id="n1", repo_id="org/repo", filename="fail.safetensors"
        )
        await agent_mod._run_hf_download(forced_job)
        assert forced_job.protocol == "xet"
        assert forced_job.status == "failed"
        assert forced_job.speed_bytes_per_sec == 0.0
        assert "simulated xet transport failure" in (forced_job.error or "")
        assert http_hits["count"] == 1
        assert not (tmp_path / "fail.safetensors").exists()


async def test_run_hf_mlx_download_xet_auto_fallback_and_forced_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import huggingface_hub

    monkeypatch.setattr(agent_mod, "STORAGE_PATH", str(tmp_path))
    monkeypatch.setattr(agent_mod, "ENGINE_URL", "http://127.0.0.1:1")

    http_hits = {"count": 0}
    weights = b"mlx-weights-" * 32
    cfg = b'{"model_type": "qwen2"}'

    class _MlxFallbackHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            http_hits["count"] += 1
            if self.path.startswith("/api/models/org/mlx-fb/tree/main"):
                tree = [
                    {"type": "file", "path": "model.safetensors", "size": len(weights)},
                    {"type": "file", "path": "config.json", "size": len(cfg)},
                ]
                body = json.dumps(tree).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path.endswith("/model.safetensors"):
                self.send_response(200)
                self.send_header("Content-Length", str(len(weights)))
                self.end_headers()
                self.wfile.write(weights)
                return
            if self.path.endswith("/config.json"):
                self.send_response(200)
                self.send_header("Content-Length", str(len(cfg)))
                self.end_headers()
                self.wfile.write(cfg)
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            return

    def _failing_snapshot(**kwargs: Any) -> str:
        bar = kwargs["tqdm_class"](total=888_888)
        bar.update(4_321)
        bar.close()
        raise RuntimeError("simulated xet snapshot failure")

    monkeypatch.setattr(huggingface_hub, "snapshot_download", _failing_snapshot)  # allow-mock: external huggingface_hub boundary
    with _loopback_hf_server(_MlxFallbackHandler) as base_url:
        _patch_hf_redirect(monkeypatch, base_url)

        monkeypatch.setenv("SPLITCH_HF_PROTOCOL", "auto")
        fb_job = DownloadJob(
            id="mlx-auto-fb", node_id="n1", repo_id="org/mlx-fb", filename="org--mlx-fb"
        )
        await agent_mod._run_hf_mlx_download(fb_job)
        assert fb_job.protocol == "http"
        assert fb_job.status == "completed"
        assert fb_job.percent == 100.0
        assert fb_job.speed_bytes_per_sec == 0.0
        assert fb_job.total_bytes == len(weights) + len(cfg)
        assert fb_job.downloaded_bytes == len(weights) + len(cfg)
        assert (tmp_path / "mlx" / "org--mlx-fb" / "model.safetensors").read_bytes() == weights
        assert http_hits["count"] == 3

        monkeypatch.setenv("SPLITCH_HF_PROTOCOL", "xet")
        forced_job = DownloadJob(
            id="mlx-xet-fail", node_id="n1", repo_id="org/mlx-fb", filename="org--mlx-fb"
        )
        await agent_mod._run_hf_mlx_download(forced_job)
        assert forced_job.protocol == "xet"
        assert forced_job.status == "failed"
        assert forced_job.speed_bytes_per_sec == 0.0
        assert "simulated xet snapshot failure" in (forced_job.error or "")
        assert http_hits["count"] == 3


def test_multipart_gguf_grouping_and_fit() -> None:
    from backend.router.config import SplitchConfig
    from backend.router.models_api import _build_gguf_file_list
    from backend.router.telemetry import ClusterState
    from backend.shared.models import GpuDevice, NodeStatus, NodeTelemetry

    cluster = ClusterState(SplitchConfig())
    cluster.nodes["pc"] = NodeStatus(
        node_id="pc",
        display_name="PC",
        role="gpu",
        agent_url="http://127.0.0.1:8090",
        engine_url="http://127.0.0.1:8081",
        online=True,
        telemetry=NodeTelemetry(
            node_id="pc",
            role="gpu",
            platform="linux",
            timestamp=1.0,
            vram_total_mb=24576.0,
            gpus=[GpuDevice(index=0, vendor="nvidia", name="RTX 4090", vram_total_mb=24576.0)],
        ),
    )

    gb = 1024**3
    entries = [
        {"type": "file", "path": "Qwen3.8-Flash-Next-UD-Q3_K_XL-00003-of-00003.gguf", "size": 10 * gb},
        {"type": "file", "path": "Qwen3.8-Flash-Next-UD-Q3_K_XL-00001-of-00003.gguf", "size": 10 * gb},
        {"type": "file", "path": "Qwen3.8-Flash-Next-UD-Q3_K_XL-00002-of-00003.gguf", "size": 10 * gb},
        {"type": "file", "path": "Qwen3.8-Small-Q4_K_M.gguf", "size": 12 * gb},
    ]
    files = _build_gguf_file_list(entries, cluster)
    assert len(files) == 2

    small, sharded = files[0], files[1]
    assert small.filename == "Qwen3.8-Small-Q4_K_M.gguf"
    assert small.shard_count == 1
    assert small.fits_nodes == ["pc"]

    assert sharded.filename == "Qwen3.8-Flash-Next-UD-Q3_K_XL-00001-of-00003.gguf"
    assert sharded.shard_count == 3
    assert len(sharded.shard_files) == 3
    assert sharded.size_gb == 30.0
    # 30 GB total must NOT fit on a 24 GB GPU even though each 10 GB shard < 24 GB
    assert sharded.fits_nodes == []


def test_multipart_gguf_pull_scan_and_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient

    monkeypatch.setattr(agent_mod, "STORAGE_PATH", str(tmp_path))
    monkeypatch.setattr(agent_mod, "AGENT_TOKEN", "")
    monkeypatch.setattr(agent_mod, "ROUTER_PUBLIC_KEY", None)
    monkeypatch.setenv("SPLITCH_HF_PROTOCOL", "http")

    shard_payloads = {
        "/org/repo/resolve/main/Qwen3.8-Next-00001-of-00003.gguf": b"SHARD1" * 100,
        "/org/repo/resolve/main/Qwen3.8-Next-00002-of-00003.gguf": b"SHARD2" * 100,
        "/org/repo/resolve/main/Qwen3.8-Next-00003-of-00003.gguf": b"SHARD3" * 100,
    }

    class _ShardHandler(BaseHTTPRequestHandler):
        def do_HEAD(self) -> None:
            data = shard_payloads.get(self.path)
            if data is None:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()

        def do_GET(self) -> None:
            data = shard_payloads.get(self.path)
            if data is None:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: object) -> None:
            return

    with _loopback_hf_server(_ShardHandler) as base_url:
        _patch_hf_redirect(monkeypatch, base_url)
        with TestClient(agent_mod.app) as tc:
            resp = tc.post(
                "/files/models/pull",
                json={
                    "node_id": "pc",
                    "repo_id": "org/repo",
                    "filename": "Qwen3.8-Next-00001-of-00003.gguf",
                    "shard_files": [
                        "Qwen3.8-Next-00001-of-00003.gguf",
                        "Qwen3.8-Next-00002-of-00003.gguf",
                        "Qwen3.8-Next-00003-of-00003.gguf",
                    ],
                },
            )
            assert resp.status_code == 200
            job_id = resp.json()["id"]

            deadline = time.monotonic() + 5.0
            status = "downloading"
            while time.monotonic() < deadline:
                inv = tc.get("/files/models").json()
                match = next((d for d in inv["downloads"] if d["id"] == job_id), None)
                if match and match["status"] != "downloading":
                    status = match["status"]
                    break
                time.sleep(0.05)
            assert status == "completed"

            inv = tc.get("/files/models").json()
            assert len(inv["files"]) == 1
            f0 = inv["files"][0]
            assert f0["filename"] == "Qwen3.8-Next-00001-of-00003.gguf"
            assert f0["shard_count"] == 3
            assert f0["shards_present"] == 3
            assert f0["incomplete_shards"] is False

            # Simulate missing shard 2 -> must flag incomplete_shards=True
            (tmp_path / "Qwen3.8-Next-00002-of-00003.gguf").unlink()
            inv2 = tc.get("/files/models").json()
            assert inv2["files"][0]["shards_present"] == 2
            assert inv2["files"][0]["incomplete_shards"] is True

            # Deleting via primary filename removes all remaining shards
            del_resp = tc.delete("/files/models/Qwen3.8-Next-00001-of-00003.gguf")
            assert del_resp.status_code == 200
            assert not list(tmp_path.glob("*.gguf"))


def test_router_pull_model_auto_expands_arbitrary_shard(tmp_path: Path) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from backend.router.config import SplitchConfig
    from backend.router.models_api import build_models_router
    from backend.router.telemetry import ClusterState
    from backend.shared.models import NodeStatus

    captured_payloads: list[dict[str, Any]] = []

    class _AgentPullCaptureHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            captured_payloads.append(payload)
            job = DownloadJob(
                id="job-expand",
                node_id=payload["node_id"],
                repo_id=payload["repo_id"],
                filename=payload["filename"],
                status="downloading",
            )
            body = job.model_dump_json().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return

    with _loopback_hf_server(_AgentPullCaptureHandler) as agent_url:
        cluster = ClusterState(SplitchConfig())
        cluster.nodes["pc"] = NodeStatus(
            node_id="pc",
            display_name="PC",
            role="gpu",
            agent_url=agent_url,
            engine_url="http://127.0.0.1:8081",
            online=True,
        )
        app = FastAPI()
        app.include_router(build_models_router(cluster, tmp_path))
        with TestClient(app) as tc:
            resp = tc.post(
                "/api/models/pull",
                json={
                    "node_id": "pc",
                    "repo_id": "org/repo",
                    "filename": "Qwen3.8-Next-00003-of-00004.gguf",
                    "format": "gguf",
                },
            )
            assert resp.status_code == 200
            assert len(captured_payloads) == 1
            sent = captured_payloads[0]
            assert sent["filename"] == "Qwen3.8-Next-00001-of-00004.gguf"
            assert sent["shard_files"] == [
                "Qwen3.8-Next-00001-of-00004.gguf",
                "Qwen3.8-Next-00002-of-00004.gguf",
                "Qwen3.8-Next-00003-of-00004.gguf",
                "Qwen3.8-Next-00004-of-00004.gguf",
            ]


def test_agent_pull_rejects_shard_traversal_and_missing_shard1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi.testclient import TestClient

    monkeypatch.setattr(agent_mod, "STORAGE_PATH", str(tmp_path))
    monkeypatch.setattr(agent_mod, "AGENT_TOKEN", "")
    monkeypatch.setattr(agent_mod, "ROUTER_PUBLIC_KEY", None)

    with TestClient(agent_mod.app) as tc:
        bad_traversal = tc.post(
            "/files/models/pull",
            json={
                "node_id": "pc",
                "repo_id": "org/repo",
                "filename": "Model-00001-of-00002.gguf",
                "shard_files": ["Model-00001-of-00002.gguf", "../evil.gguf"],
            },
        )
        assert bad_traversal.status_code == 400

        bad_ext = tc.post(
            "/files/models/pull",
            json={
                "node_id": "pc",
                "repo_id": "org/repo",
                "filename": "Model-00001-of-00002.gguf",
                "shard_files": ["Model-00001-of-00002.gguf", "weights.bin"],
            },
        )
        assert bad_ext.status_code == 400

        # Missing shard 1 must still flag incomplete_shards=True
        (tmp_path / "Orphan-00002-of-00003.gguf").write_bytes(b"s2")
        (tmp_path / "Orphan-00003-of-00003.gguf").write_bytes(b"s3")
        inv = tc.get("/files/models").json()
        assert len(inv["files"]) == 1
        assert inv["files"][0]["shard_count"] == 3
        assert inv["files"][0]["shards_present"] == 2
        assert inv["files"][0]["incomplete_shards"] is True


def test_infer_model_capabilities_and_mmproj_collapse(tmp_path: Path) -> None:
    from backend.shared.model_capabilities import infer_model_capabilities

    assert "vision" in infer_model_capabilities("Qwen2.5-VL-7B-Instruct-Q4_K_M.gguf")
    assert set(infer_model_capabilities("Qwen3-Coder-30B-A3B-Instruct.gguf")) >= {"coder", "moe"}
    assert "reasoning" in infer_model_capabilities("DeepSeek-R1-Distill-Qwen-32B-Q4_K_M.gguf")
    assert "embed" in infer_model_capabilities("nomic-embed-text-v1.5.Q8_0.gguf")
    assert "uncen" in infer_model_capabilities("Llama-3-8B-abliterated-Q4_K_M.gguf")
    assert infer_model_capabilities("Plain-Model-7B-Q4_K_M.gguf") == []
    assert "vision" in infer_model_capabilities("Plain-Model-7B-Q4_K_M.gguf", has_mmproj=True)
    assert set(
        infer_model_capabilities("Custom-Model", extra_tags=["image-text-to-text", "thinking"])
    ) >= {"vision", "reasoning"}

    # Companion mmproj*.gguf in same directory grants "vision" to sibling & sharded GGUFs, but not across dirs
    vis_dir = tmp_path / "vis"
    vis_dir.mkdir()
    plain_dir = tmp_path / "plain"
    plain_dir.mkdir()
    raw = [
        (vis_dir / "Gemma2-9B-Q4_K_M.gguf", 5.0, True),
        (vis_dir / "mmproj-model-f16.gguf", 0.6, True),
        (vis_dir / "Sharded-00001-of-00002.gguf", 4.0, True),
        (vis_dir / "Sharded-00002-of-00002.gguf", 4.0, True),
        (plain_dir / "Gemma2-9B-Other-Q4_K_M.gguf", 5.0, True),
    ]
    collapsed = {f.filename: f for f in agent_mod._collapse_gguf_shards(raw)}
    assert "vision" in collapsed["Gemma2-9B-Q4_K_M.gguf"].capabilities
    assert "vision" in collapsed["Sharded-00001-of-00002.gguf"].capabilities
    assert "vision" not in collapsed["mmproj-model-f16.gguf"].capabilities
    assert "vision" not in collapsed["Gemma2-9B-Other-Q4_K_M.gguf"].capabilities


def test_bulk_delete_models_router_and_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from backend.router.config import SplitchConfig
    from backend.router.models_api import build_models_router
    from backend.router.telemetry import ClusterState
    from backend.shared.models import NodeStatus

    monkeypatch.setattr(agent_mod, "STORAGE_PATH", str(tmp_path))
    monkeypatch.setattr(agent_mod, "AGENT_TOKEN", "")
    monkeypatch.setattr(agent_mod, "ROUTER_PUBLIC_KEY", None)

    (tmp_path / "alpha.gguf").write_bytes(b"a")
    (tmp_path / "beta.gguf").write_bytes(b"b")
    (tmp_path / "keep.gguf").write_bytes(b"k")
    (tmp_path / "shard-00001-of-00002.gguf").write_bytes(b"s1")
    (tmp_path / "shard-00002-of-00002.gguf").write_bytes(b"s2")
    mlx_dir = tmp_path / "mlx" / "qwen-mlx"
    mlx_dir.mkdir(parents=True)
    (mlx_dir / "config.json").write_text("{}", encoding="utf-8")

    # Route http://127.0.0.1:18090 directly to agent_mod.app via httpx.AsyncClient
    orig_async_client = httpx.AsyncClient

    class _AgentRoutingClient(orig_async_client):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self._agent_client = orig_async_client(
                transport=httpx.ASGITransport(app=agent_mod.app),
                base_url="http://127.0.0.1:18090",
            )

        async def post(self, url: Any, *args: Any, **kwargs: Any) -> httpx.Response:
            if str(url).startswith("http://127.0.0.1:18090"):
                path = str(url).removeprefix("http://127.0.0.1:18090")
                return await self._agent_client.post(path, *args, **kwargs)
            return await super().post(url, *args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _AgentRoutingClient)

    cluster = ClusterState(SplitchConfig())
    cluster.nodes["pc"] = NodeStatus(
        node_id="pc",
        display_name="PC",
        role="gpu",
        agent_url="http://127.0.0.1:18090",
        engine_url="http://127.0.0.1:8081",
        online=True,
    )
    router_app = FastAPI()
    router_app.include_router(build_models_router(cluster, tmp_path))

    with TestClient(router_app) as tc:
        # Empty filenames -> 400
        assert tc.post("/api/models/pc/bulk-delete", json={"filenames": []}).status_code == 400
        # Offline/unknown node -> 503
        assert (
            tc.post("/api/models/missing-node/bulk-delete", json={"filenames": ["alpha.gguf"]}).status_code
            == 503
        )

        # Partial multi-file delete: deletes existing files, reports missing & traversal errors
        r_partial = tc.post(
            "/api/models/pc/bulk-delete",
            json={
                "filenames": [
                    "alpha.gguf",
                    "beta.gguf",
                    "missing.gguf",
                    "../escape.gguf",
                ]
            },
        )
        assert r_partial.status_code == 200
        body = r_partial.json()
        assert body["ok"] is False
        assert set(body["deleted"]) == {"alpha.gguf", "beta.gguf"}
        assert "missing.gguf" in body["errors"]
        assert "../escape.gguf" in body["errors"]
        assert "Invalid model filename" in body["errors"]["../escape.gguf"]
        assert not (tmp_path / "alpha.gguf").exists()
        assert not (tmp_path / "beta.gguf").exists()
        assert (tmp_path / "keep.gguf").exists()

        # Clean multi-delete of sharded GGUF + MLX directory
        r_clean = tc.post(
            "/api/models/pc/bulk-delete",
            json={"filenames": ["shard-00001-of-00002.gguf", "qwen-mlx"]},
        )
        assert r_clean.status_code == 200
        clean_body = r_clean.json()
        assert clean_body["ok"] is True
        assert set(clean_body["deleted"]) == {"shard-00001-of-00002.gguf", "qwen-mlx"}
        assert clean_body["errors"] == {}
        assert not (tmp_path / "shard-00001-of-00002.gguf").exists()
        assert not (tmp_path / "shard-00002-of-00002.gguf").exists()
        assert not mlx_dir.exists()
        assert (tmp_path / "keep.gguf").exists()


def test_make_job_tqdm_ignores_xet_reconstruction_and_non_byte_bars() -> None:
    from backend.agent.downloads import DownloadSpeedTracker, make_job_tqdm
    from backend.shared.models import DownloadJob

    job = DownloadJob(
        id="dl-xet",
        node_id="pc",
        repo_id="org/repo",
        filename="model.gguf",
    )
    tracker = DownloadSpeedTracker()
    tqdm_cls = make_job_tqdm(job, tracker, cap_99=False, accumulate_total=False)

    transfer_bar = tqdm_cls(total=1000, desc="model.gguf: downloading bytes", unit="B")
    recon_bar = tqdm_cls(total=1000, desc="model.gguf: reconstructing file", unit="B")
    file_count_bar = tqdm_cls(total=3, desc="Fetching 3 files", unit="it")

    transfer_bar.update(400)
    recon_bar.update(400)
    file_count_bar.update(1)
    assert job.total_bytes == 1000
    assert job.downloaded_bytes == 400
    assert job.percent == 40.0

    transfer_bar.update(600)
    recon_bar.update(600)
    file_count_bar.update(2)
    assert job.total_bytes == 1000
    assert job.downloaded_bytes == 1000
    assert job.percent == 100.0


def test_get_models_downloads_and_shard_sizes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from backend.router.config import SplitchConfig
    from backend.router.models_api import build_models_router
    from backend.router.telemetry import ClusterState
    from backend.shared.models import DownloadJob, NodeStatus

    monkeypatch.setattr(agent_mod, "STORAGE_PATH", str(tmp_path))
    monkeypatch.setattr(agent_mod, "AGENT_TOKEN", "")
    monkeypatch.setattr(agent_mod, "ROUTER_PUBLIC_KEY", None)

    (tmp_path / "split-00001-of-00002.gguf").write_bytes(b"a" * (1024 * 1024 * 11))
    (tmp_path / "split-00002-of-00002.gguf").write_bytes(b"b" * (1024 * 1024 * 22))
    inv_files = agent_mod._scan_local_ggufs_impl(str(tmp_path), [])
    assert len(inv_files) == 1
    assert inv_files[0].shard_count == 2
    assert len(inv_files[0].shards) == 2
    assert inv_files[0].shards[0].filename == "split-00001-of-00002.gguf"
    assert inv_files[0].shards[0].size_gb == 0.01
    assert inv_files[0].shards[1].size_gb == 0.02

    agent_mod.state.downloads.clear()
    agent_mod.state.downloads["job-1"] = DownloadJob(
        id="job-1",
        node_id="pc",
        repo_id="org/repo",
        filename="split-00001-of-00002.gguf",
        status="downloading",
        downloaded_bytes=500,
        total_bytes=1000,
        percent=50.0,
    )

    orig_async_client = httpx.AsyncClient

    class _AgentGetClient(orig_async_client):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self._agent_client = orig_async_client(
                transport=httpx.ASGITransport(app=agent_mod.app),
                base_url="http://127.0.0.1:18090",
            )

        async def get(self, url: Any, *args: Any, **kwargs: Any) -> httpx.Response:
            if str(url).startswith("http://127.0.0.1:18090"):
                path = str(url).removeprefix("http://127.0.0.1:18090")
                return await self._agent_client.get(path, *args, **kwargs)
            return await super().get(url, *args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _AgentGetClient)

    cluster = ClusterState(SplitchConfig())
    cluster.nodes["pc"] = NodeStatus(
        node_id="pc",
        display_name="PC",
        role="gpu",
        agent_url="http://127.0.0.1:18090",
        engine_url="http://127.0.0.1:8081",
        online=True,
    )
    router_app = FastAPI()
    router_app.include_router(build_models_router(cluster, tmp_path))
    try:
        with TestClient(router_app) as tc:
            r = tc.get("/api/models/downloads")
            assert r.status_code == 200
            jobs = r.json()
            assert len(jobs) == 1
            assert jobs[0]["id"] == "job-1"
            assert jobs[0]["percent"] == 50.0
    finally:
        agent_mod.state.downloads.clear()


def test_select_companion_mmproj_and_gguf_file_list(tmp_path: Path) -> None:
    from backend.router.config import SplitchConfig
    from backend.router.models_api import _build_gguf_file_list, _select_companion_mmproj
    from backend.router.telemetry import ClusterState

    mmprojs = [
        ("mmproj-Q8_0.gguf", 500_000_000),
        ("mmproj-F16.gguf", 900_000_000),
        ("mmproj-BF16.gguf", 950_000_000),
    ]
    picked = _select_companion_mmproj("Qwen2.5-VL-7B-Instruct-Q4_K_M.gguf", mmprojs)
    assert picked is not None and picked[0] == "mmproj-BF16.gguf"

    # When multiple size-specific mmprojs exist, prefer stem token overlap
    multi_mm = [
        ("Qwen2.5-VL-3B-mmproj-f16.gguf", 400_000_000),
        ("Qwen2.5-VL-7B-mmproj-f16.gguf", 800_000_000),
    ]
    picked_7b = _select_companion_mmproj("Qwen2.5-VL-7B-Instruct-Q4_K_M.gguf", multi_mm)
    assert picked_7b is not None and picked_7b[0] == "Qwen2.5-VL-7B-mmproj-f16.gguf"

    cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
    entries = [
        {"type": "file", "path": "Qwen2.5-VL-7B-Q4_K_M.gguf", "size": 4_500_000_000},
        {"type": "file", "path": "mmproj-BF16.gguf", "size": 1_073_741_824},
    ]
    files = _build_gguf_file_list(entries, cluster, format="gguf")
    by_name = {f.filename: f for f in files}
    assert by_name["Qwen2.5-VL-7B-Q4_K_M.gguf"].mmproj_filename == "mmproj-BF16.gguf"
    assert by_name["Qwen2.5-VL-7B-Q4_K_M.gguf"].mmproj_size_gb == 1.0
    assert by_name["mmproj-BF16.gguf"].mmproj_filename is None


async def test_run_hf_download_with_mmproj_pairs_in_subdir_and_deletes_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from backend.agent.model_files import scan_local_ggufs

    monkeypatch.setattr(agent_mod, "STORAGE_PATH", str(tmp_path))
    monkeypatch.setattr(agent_mod, "ENGINE_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("SPLITCH_HF_PROTOCOL", "http")

    class _VlHfHandler(BaseHTTPRequestHandler):
        def do_HEAD(self) -> None:
            self.send_response(200)
            self.send_header("Content-Length", "16")
            self.end_headers()

        def do_GET(self) -> None:
            payload = b"MMPROJ" if "mmproj" in self.path else b"WEIGHTS"
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: Any) -> None:
            return

    # Flat text-only GGUF sitting in storage root must NOT inherit vision from a subdir mmproj
    (tmp_path / "Llama-3-8B-Q4_K_M.gguf").write_bytes(b"FLAT")

    with _loopback_hf_server(_VlHfHandler) as base_url:
        _patch_hf_redirect(monkeypatch, base_url)
        job = DownloadJob(
            id="dl-vl-1",
            node_id="pc",
            repo_id="org/Qwen2.5-VL-7B-GGUF",
            filename="Qwen2.5-VL-7B-Q4_K_M.gguf",
            status="downloading",
        )
        async def _noop_refresh(_stem: str) -> None:
            return

        async def _noop_poll() -> None:
            return

        await agent_mod._run_hf_download_impl(
            job,
            storage_path=str(tmp_path),
            refresh_engine_cb=_noop_refresh,
            poll_once_cb=_noop_poll,
            async_client_cls=httpx.AsyncClient,
            mmproj_filename="mmproj-BF16.gguf",
        )
        assert job.status == "completed"
        assert job.percent == 100.0

    subdir = tmp_path / "Qwen2.5-VL-7B-Q4_K_M"
    assert (subdir / "Qwen2.5-VL-7B-Q4_K_M.gguf").is_file()
    assert (subdir / "mmproj-BF16.gguf").is_file()

    scanned = {f.filename: f for f in scan_local_ggufs(str(tmp_path), [])}
    assert "Qwen2.5-VL-7B-Q4_K_M.gguf" in scanned
    assert "vision" in scanned["Qwen2.5-VL-7B-Q4_K_M.gguf"].capabilities
    assert "vision" not in scanned["Llama-3-8B-Q4_K_M.gguf"].capabilities

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=agent_mod.app), base_url="http://testserver"
    ) as ac:
        del_res = await ac.delete("/files/models/Qwen2.5-VL-7B-Q4_K_M.gguf")
        assert del_res.status_code == 200
        assert not (subdir / "Qwen2.5-VL-7B-Q4_K_M.gguf").exists()
        assert not (subdir / "mmproj-BF16.gguf").exists()
        assert not subdir.exists()


async def test_router_pull_model_auto_attaches_companion_mmproj(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi import FastAPI

    from backend.router.config import SplitchConfig
    from backend.router.models_api import build_models_router
    from backend.router.telemetry import ClusterState
    from backend.shared.models import NodeStatus

    captured_payloads: list[dict[str, Any]] = []

    class _HfAndAgentHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if "/api/models/" in self.path and "/tree/main" in self.path:
                body = json.dumps(
                    [
                        {"type": "file", "path": "Qwen2.5-VL-7B-Q4_K_M.gguf", "size": 4_000_000_000},
                        {"type": "file", "path": "mmproj-F16.gguf", "size": 800_000_000},
                    ]
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            length = int(self.headers.get("content-length") or 0)
            raw = self.rfile.read(length)
            payload = json.loads(raw.decode())
            captured_payloads.append(payload)
            resp = json.dumps(
                {
                    "id": "dl-auto-mm",
                    "node_id": "pc",
                    "repo_id": payload["repo_id"],
                    "filename": payload["filename"],
                    "status": "downloading",
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

        def log_message(self, format: str, *args: Any) -> None:
            return

    with _loopback_hf_server(_HfAndAgentHandler) as base_url:
        monkeypatch.setenv("HF_ENDPOINT", base_url)
        cluster = ClusterState(SplitchConfig(), data_dir=tmp_path)
        cluster.nodes["pc"] = NodeStatus(
            node_id="pc",
            display_name="PC",
            role="gpu",
            agent_url=base_url,
            engine_url="http://127.0.0.1:8081",
            online=True,
        )
        router_app = FastAPI()
        router_app.include_router(build_models_router(cluster, tmp_path))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=router_app), base_url="http://testserver"
        ) as ac:
            r = await ac.post(
                "/api/models/pull",
                json={
                    "node_id": "pc",
                    "repo_id": "org/Qwen2.5-VL-7B-GGUF",
                    "filename": "Qwen2.5-VL-7B-Q4_K_M.gguf",
                    "format": "gguf",
                },
            )
            assert r.status_code == 200
            assert len(captured_payloads) == 1
            assert captured_payloads[0]["mmproj_filename"] == "mmproj-F16.gguf"


def test_make_job_tqdm_precomputed_total_locks_large_total_across_tiny_metadata_file() -> None:
    from backend.agent.downloads import DownloadSpeedTracker, make_job_tqdm

    ten_gb = 10 * 1024**3
    job = DownloadJob(
        id="dl-mlx-precomp",
        node_id="mac",
        repo_id="mlx-community/Qwen3-14B-4bit",
        filename="mlx-community--Qwen3-14B-4bit",
        total_bytes=ten_gb,
        downloaded_bytes=0,
        percent=0.0,
    )
    tracker = DownloadSpeedTracker()
    tqdm_cls = make_job_tqdm(job, tracker, cap_99=True, precomputed_total=True)

    # A 1 KB config.json bar completing must NOT overwrite the 10 GB precomputed total or spike to 99.9%.
    with tqdm_cls(total=1024, desc="config.json", unit="B") as bar:
        bar.update(1024)

    assert job.total_bytes == ten_gb
    assert job.downloaded_bytes == 1024
    assert job.percent == 0.0
    assert job.percent < 1.0




