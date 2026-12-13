"""Tests for metadata-first GGUF KV header & directory probing (zero filename hints)."""

from __future__ import annotations

import json
import struct
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import httpx
import pytest

from backend.agent.main import _resolve_hf_hub_cache_dirs, _scan_local_mlx_models
from backend.agent.telemetry_poller import _collect_engine_models, _normalize_ollama_models
from backend.shared.model_metadata import read_dir_metadata, read_gguf_metadata


def _pack_gguf_str(s: str) -> bytes:
    b = s.encode("utf-8")
    return struct.pack("<Q", len(b)) + b


def _write_minimal_gguf(path: Path, kv: dict[str, object]) -> None:
    parts = [b"GGUF", struct.pack("<I", 3), struct.pack("<QQ", 0, len(kv))]
    for k, v in kv.items():
        parts.append(_pack_gguf_str(k))
        if isinstance(v, bool):
            parts.append(struct.pack("<I?", 7, v))
        elif isinstance(v, int):
            parts.append(struct.pack("<II", 4, v))
        elif isinstance(v, str):
            parts.append(struct.pack("<I", 8))
            parts.append(_pack_gguf_str(v))
        else:
            raise TypeError(f"Unsupported test GGUF KV type: {type(v)}")
    path.write_bytes(b"".join(parts))


def test_read_gguf_metadata_classifies_by_binary_kv_without_filename_hints(tmp_path: Path) -> None:
    # 1. MoE LLM with neutral filename "opaque-model-1.gguf"
    moe_path = tmp_path / "opaque-model-1.gguf"
    _write_minimal_gguf(
        moe_path,
        {
            "general.architecture": "qwen3moe",
            "general.size_label": "30B-A3B",
            "general.file_type": 15,  # Q4_K_M
            "qwen3moe.expert_count": 128,
            "qwen3moe.context_length": 32768,
        },
    )
    meta = read_gguf_metadata(moe_path)
    assert meta is not None
    assert meta.model_kind == "llm"
    assert meta.is_component is False
    assert "moe" in meta.capabilities
    assert meta.params_b == 30.0
    assert meta.quant == "Q4_K_M"
    assert meta.context_length == 32768

    # 2. Embed model with neutral filename
    emb_path = tmp_path / "opaque-model-2.gguf"
    _write_minimal_gguf(
        emb_path,
        {
            "general.architecture": "nomic-bert",
            "general.size_label": "137M",
            "general.file_type": 7,  # Q8_0
        },
    )
    emb_meta = read_gguf_metadata(emb_path)
    assert emb_meta is not None
    assert emb_meta.model_kind == "embed"
    assert "embed" in emb_meta.capabilities
    assert emb_meta.params_b == 0.137
    assert emb_meta.quant == "Q8_0"

    # 3. Vision projector component
    mmproj_path = tmp_path / "opaque-sidecar.gguf"
    _write_minimal_gguf(
        mmproj_path,
        {
            "general.architecture": "clip",
            "general.type": "mmproj",
            "clip.has_vision_encoder": True,
        },
    )
    mm_meta = read_gguf_metadata(mmproj_path)
    assert mm_meta is not None
    assert mm_meta.model_kind == "component"
    assert mm_meta.is_component is True
    assert "vision" in mm_meta.capabilities

    # 4. Image-gen architecture
    flux_path = tmp_path / "opaque-diffusion.gguf"
    _write_minimal_gguf(flux_path, {"general.architecture": "flux"})
    flux_meta = read_gguf_metadata(flux_path)
    assert flux_meta is not None
    assert flux_meta.model_kind == "image-gen"
    assert "image-gen" in flux_meta.capabilities

    # 5. Truncated/corrupt GGUF returns None safely
    bad_path = tmp_path / "bad.gguf"
    bad_path.write_bytes(b"GGUF\x03\x00\x00\x00trunc")
    assert read_gguf_metadata(bad_path) is None


def test_read_dir_metadata_config_and_diffusers(tmp_path: Path) -> None:
    vlm_dir = tmp_path / "opaque-vlm"
    vlm_dir.mkdir()
    (vlm_dir / "config.json").write_text(
        json.dumps(
            {
                "model_type": "qwen2_5_vl",
                "vision_config": {"hidden_size": 1280},
                "num_local_experts": 16,
                "max_position_embeddings": 65536,
                "quantization": {"bits": 4},
            }
        ),
        encoding="utf-8",
    )
    meta = read_dir_metadata(vlm_dir)
    assert meta is not None
    assert meta.model_kind == "llm"
    assert "vision" in meta.capabilities
    assert "moe" in meta.capabilities
    assert meta.quant == "4bit"
    assert meta.context_length == 65536

    diff_dir = tmp_path / "opaque-diffusers"
    diff_dir.mkdir()
    (diff_dir / "model_index.json").write_text(
        json.dumps({"_class_name": "FluxPipeline"}),
        encoding="utf-8",
    )
    dmeta = read_dir_metadata(diff_dir)
    assert dmeta is not None
    assert dmeta.model_kind == "image-gen"
    assert "image-gen" in dmeta.capabilities


def test_hf_hub_cache_env_and_refs_main_scan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hub = tmp_path / "custom-hf-hub"
    snap_old = hub / "models--org--opaque-vlm" / "snapshots" / "aaa111"
    snap_new = hub / "models--org--opaque-vlm" / "snapshots" / "bbb222"
    refs_dir = hub / "models--org--opaque-vlm" / "refs"
    snap_old.mkdir(parents=True)
    snap_new.mkdir(parents=True)
    refs_dir.mkdir(parents=True)
    (refs_dir / "main").write_text("bbb222\n", encoding="utf-8")
    (snap_new / "config.json").write_text(
        json.dumps({"model_type": "llava", "vision_config": {"hidden_size": 1024}}),
        encoding="utf-8",
    )
    (snap_new / "model.safetensors").write_bytes(b"weights")

    monkeypatch.setenv("HF_HUB_CACHE", str(hub))
    dirs = _resolve_hf_hub_cache_dirs()
    assert hub in dirs
    scanned = _scan_local_mlx_models()
    matched = [f for f in scanned if f.filename == "org/opaque-vlm"]
    assert len(matched) == 1
    assert matched[0].managed is False
    assert "vision" in matched[0].capabilities
    assert matched[0].source_label == "HF Cache (read-only)"


@pytest.mark.asyncio
async def test_ollama_tags_and_show_capabilities_enrichment() -> None:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def do_GET(self) -> None:
            if self.path == "/api/tags":
                body = json.dumps(
                    {
                        "models": [
                            {
                                "name": "opaque-tag:latest",
                                "size": 5_368_709_120,
                                "details": {
                                    "parameter_size": "8B",
                                    "quantization_level": "Q4_K_M",
                                    "families": ["llama", "clip"],
                                },
                            }
                        ]
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path == "/api/ps":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"models":[{"name":"opaque-tag:latest"}]}')
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            if self.path == "/api/show":
                body = json.dumps({"capabilities": ["completion", "vision", "thinking"]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            ok, eng, models, _ = await _collect_engine_models(
                client, engine_url=f"http://127.0.0.1:{port}"
            )
        assert ok is True
        assert eng == "ollama"
        assert len(models) == 1
        m = models[0]
        assert m.status == "loaded"
        assert m.size_bytes == 5_368_709_120
        assert m.params_b == 8.0
        assert m.quant == "Q4_K_M"
        assert "vision" in m.capabilities
        assert "reasoning" in m.capabilities
    finally:
        server.shutdown()
        server.server_close()

    # Verify _normalize_ollama_models directly too
    direct = _normalize_ollama_models(
        {"models": [{"name": "nomic-embed:latest", "size": 274_000_000}]},
        show_caps={"nomic-embed:latest": ["embedding"]},
    )
    assert direct[0].model_kind == "embed"
    assert "embed" in direct[0].capabilities


def test_read_gguf_metadata_adversarial_lengths_and_kv_count(tmp_path: Path) -> None:
    # 1. Implausible string length (> 16 MiB) must return None without allocating/OOM
    bad_str = tmp_path / "adv-huge-str.gguf"
    bad_str.write_bytes(
        b"GGUF"
        + struct.pack("<IQQ", 3, 0, 1)
        + struct.pack("<Q", 1 << 40)
        + b"general.architecture"
    )
    assert read_gguf_metadata(bad_str) is None

    # 2. Implausible array element count (> 4_000_000) must return None without OOM/hang
    bad_arr = tmp_path / "adv-huge-arr.gguf"
    bad_arr.write_bytes(
        b"GGUF"
        + struct.pack("<IQQ", 3, 0, 1)
        + _pack_gguf_str("tokenizer.ggml.tokens")
        + struct.pack("<IIQ", 9, 4, 1 << 32)
    )
    assert read_gguf_metadata(bad_arr) is None

    # 3. Huge kv_count with truncated payload must return None cleanly
    huge_kv_trunc = tmp_path / "adv-huge-kv-trunc.gguf"
    huge_kv_trunc.write_bytes(
        b"GGUF"
        + struct.pack("<IQQ", 3, 0, (1 << 63) - 1)
        + _pack_gguf_str("general.architecture")
        + struct.pack("<I", 8)
        + _pack_gguf_str("llama")
    )
    assert read_gguf_metadata(huge_kv_trunc) is None

    # 4. Huge kv_count (> _MAX_KV_SCAN=256) with 260 valid KVs caps cleanly at 256
    parts = [
        b"GGUF",
        struct.pack("<IQQ", 3, 0, 1_000_000),
        _pack_gguf_str("general.architecture"),
        struct.pack("<I", 8),
        _pack_gguf_str("qwen3"),
    ]
    for i in range(260):
        parts.append(_pack_gguf_str(f"custom.pad.{i}"))
        parts.append(struct.pack("<II", 4, i))
    capped_kv = tmp_path / "adv-capped-kv.gguf"
    capped_kv.write_bytes(b"".join(parts))
    capped_meta = read_gguf_metadata(capped_kv)
    assert capped_meta is not None
    assert capped_meta.model_kind == "llm"
    assert capped_meta.architecture == "qwen3"

    # 5. Oversized skippable string (> _MAX_STR_BYTES=8192) + string array skipped before general.architecture
    skip_parts = [
        b"GGUF",
        struct.pack("<IQQ", 3, 0, 3),
        _pack_gguf_str("tokenizer.chat_template"),
        struct.pack("<I", 8),
        _pack_gguf_str("x" * 16384),
        _pack_gguf_str("tokenizer.ggml.tokens"),
        struct.pack("<IIQ", 9, 8, 2),
        _pack_gguf_str("tok0"),
        _pack_gguf_str("tok1"),
        _pack_gguf_str("general.architecture"),
        struct.pack("<I", 8),
        _pack_gguf_str("whisper"),
    ]
    skip_path = tmp_path / "adv-skip-large.gguf"
    skip_path.write_bytes(b"".join(skip_parts))
    skip_meta = read_gguf_metadata(skip_path)
    assert skip_meta is not None
    assert skip_meta.model_kind == "audio"
    assert "audio" in skip_meta.capabilities



def test_read_gguf_metadata_caps_nested_array_depth(tmp_path: Path) -> None:
    # Build a hostile GGUF with 10-deep nested GGUF_TYPE_ARRAY (exceeds _MAX_ARRAY_DEPTH=4)
    nested = tmp_path / "deep-nested-array.gguf"
    parts = [
        b"GGUF",
        struct.pack("<I", 3),
        struct.pack("<QQ", 0, 1),
        _pack_gguf_str("hostile.array"),
        struct.pack("<I", 9),  # outer ARRAY
    ]
    for _ in range(10):
        parts.append(struct.pack("<IQ", 9, 1))  # elem_type=ARRAY, count=1
    parts.append(struct.pack("<IQ", 4, 0))  # innermost UINT32[0]
    nested.write_bytes(b"".join(parts))
    assert read_gguf_metadata(nested) is None


@pytest.mark.asyncio
async def test_model_inventory_cache_single_flight_and_invalidation(tmp_path: Path) -> None:
    import asyncio

    from backend.agent.model_files import ModelInventoryCache

    (tmp_path / "model-a-Q4_K_M.gguf").write_bytes(b"a" * 64)
    cache = ModelInventoryCache(ttl_s=30.0)

    # 10 concurrent callers on cold cache must share a single scan
    results = await asyncio.gather(
        *(cache.get(str(tmp_path), []) for _ in range(10))
    )
    assert cache.scan_count == 1
    assert all(len(r) == 1 and r[0].filename == "model-a-Q4_K_M.gguf" for r in results)

    # Warm hit does not re-scan
    warm = await cache.get(str(tmp_path), [])
    assert cache.scan_count == 1
    assert len(warm) == 1

    # Add a second file + invalidate -> rescans cleanly
    (tmp_path / "model-b-Q8_0.gguf").write_bytes(b"b" * 64)
    cache.invalidate()
    refreshed = await cache.get(str(tmp_path), [])
    assert cache.scan_count == 2
    assert {f.filename for f in refreshed} == {"model-a-Q4_K_M.gguf", "model-b-Q8_0.gguf"}
