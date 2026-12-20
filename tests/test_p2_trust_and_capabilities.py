"""Independent verification tests for P2 Trust, Provenance, Verified Capabilities & Scheduler Feedback."""

from __future__ import annotations

import hashlib
import time
from pathlib import Path

import pytest

from backend.agent.model_files import scan_local_ggufs
from backend.agent.telemetry_poller import _normalize_models
from backend.router.auto_aliases import score_candidate
from backend.router.config import GuardConfig
from backend.router.policy import resolve_route
from backend.router.security_audit import audit_installed_binaries
from backend.router.trace_store import TraceStore
from backend.shared.engines import write_engine_meta
from backend.shared.models import (
    AliasConfig,
    ClusterEvent,
    ControlState,
    LoadedModel,
    NodeStatus,
    NodeTelemetry,
    TraceEntry,
)
from backend.shared.strata_manager import read_strata_engine_meta, write_strata_engine_meta


def _make_node(
    node_id: str,
    *,
    role: str = "gpu",
    vram_total_mb: float = 24576.0,
    vram_free_mb: float = 20480.0,
    models: list[LoadedModel] | None = None,
    online: bool = True,
) -> NodeStatus:
    return NodeStatus(
        node_id=node_id,
        display_name=node_id.upper(),
        role=role,  # type: ignore[arg-type]
        agent_url=f"http://{node_id}:8090",
        engine_url=f"http://{node_id}:8081",
        online=online,
        latency_ms=5.0,
        telemetry=NodeTelemetry(
            node_id=node_id,
            role=role,  # type: ignore[arg-type]
            platform="linux" if role == "gpu" else "darwin",
            timestamp=1700000000.0,
            online=online,
            engine="llama-server",
            engine_healthy=True,
            storage_mounted=True,
            vram_total_mb=vram_total_mb,
            vram_used_mb=max(0.0, vram_total_mb - vram_free_mb),
            vram_free_mb=vram_free_mb,
            models=models or [],
        )
        if online
        else None,
    )


def test_audit_installed_binaries_fail_closed_and_strata_meta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))

    # 1. Missing binary on disk -> medium finding
    missing_bin = tmp_path / "engines" / "llama.cpp" / "llama-server"
    write_engine_meta({"binary_path": str(missing_bin), "binary_sha256": "a" * 64})
    checked, findings = audit_installed_binaries()
    assert checked == 1
    assert len(findings) == 1
    assert findings[0].severity == "medium"
    assert findings[0].category == "binary"
    assert findings[0].target == "llama-server"

    # 2. Binary exists but binary_sha256 is empty -> high unverified finding
    bin_file = tmp_path / "engines" / "llama.cpp" / "llama-server"
    bin_file.parent.mkdir(parents=True, exist_ok=True)
    bin_bytes = b"real-llama-server-elf"
    bin_file.write_bytes(bin_bytes)
    real_sha = hashlib.sha256(bin_bytes).hexdigest()

    write_engine_meta({"binary_path": str(bin_file), "binary_sha256": ""})
    checked, findings = audit_installed_binaries()
    assert checked == 1
    assert len(findings) == 1
    assert findings[0].severity == "high"
    assert "unverified" in findings[0].title.lower()

    # 3. Binary exists with mismatched binary_sha256 -> critical drift finding
    write_engine_meta({"binary_path": str(bin_file), "binary_sha256": "0" * 64})
    checked, findings = audit_installed_binaries()
    assert checked == 1
    assert len(findings) == 1
    assert findings[0].severity == "critical"
    assert "drift" in findings[0].title.lower()

    # 4. Matching SHA-256 + verified_upstream_digest=False -> low informational finding only
    write_engine_meta(
        {
            "binary_path": str(bin_file),
            "binary_sha256": real_sha,
            "verified_upstream_digest": False,
        }
    )
    checked, findings = audit_installed_binaries()
    assert checked == 1
    assert len(findings) == 1
    assert findings[0].severity == "low"
    assert not any(f.severity in ("critical", "high", "medium") for f in findings)

    # 5. Matching SHA-256 + verified_upstream_digest=True -> 0 findings
    write_engine_meta(
        {
            "binary_path": str(bin_file),
            "binary_sha256": real_sha,
            "verified_upstream_digest": True,
        }
    )
    checked, findings = audit_installed_binaries()
    assert checked == 1
    assert findings == []

    # 6. Also cover strata_engine_meta.json via read_strata_engine_meta() & audit_installed_binaries()
    strata_bin = tmp_path / "engines" / "strata" / "strata-server"
    strata_bin.parent.mkdir(parents=True, exist_ok=True)
    strata_bytes = b"real-strata-binary"
    strata_bin.write_bytes(strata_bytes)
    strata_sha = hashlib.sha256(strata_bytes).hexdigest()

    write_strata_engine_meta(
        {
            "binary_path": str(strata_bin),
            "binary_sha256": strata_sha,
            "verified_upstream_digest": False,
        }
    )
    loaded_strata = read_strata_engine_meta()
    assert loaded_strata["binary_path"] == str(strata_bin)
    assert loaded_strata["binary_sha256"] == strata_sha

    checked, findings = audit_installed_binaries()
    assert checked == 2
    assert len(findings) == 1
    assert findings[0].target == "strata"
    assert findings[0].severity == "low"

    # Tamper strata binary on disk -> critical drift for strata
    strata_bin.write_bytes(b"tampered-strata-binary")
    checked, findings = audit_installed_binaries()
    assert checked == 2
    assert any(f.target == "strata" and f.severity == "critical" for f in findings)


def test_discovered_vs_verified_capabilities_gguf_and_telemetry(tmp_path: Path) -> None:
    models_dir = tmp_path / "models"
    models_dir.mkdir()
    vl_gguf = models_dir / "qwen-vl-7b-q4.gguf"
    vl_gguf.write_bytes(b"not-a-real-gguf-header")

    # No companion mmproj -> vision NOT verified, capability_source == "discovered"
    scanned_no_mmproj = scan_local_ggufs(str(models_dir), [])
    assert len(scanned_no_mmproj) == 1
    m_unverified = scanned_no_mmproj[0]
    assert m_unverified.filename == "qwen-vl-7b-q4.gguf"
    assert "vision" not in m_unverified.verified_capabilities
    assert m_unverified.capability_source == "discovered"

    # Add companion mmproj-qwen-vl.gguf -> vision IS verified, capability_source == "verified"
    mmproj_gguf = models_dir / "mmproj-qwen-vl.gguf"
    mmproj_gguf.write_bytes(b"mmproj-weights")
    scanned_with_mmproj = scan_local_ggufs(str(models_dir), [])
    by_name = {m.filename: m for m in scanned_with_mmproj}
    m_verified = by_name["qwen-vl-7b-q4.gguf"]
    assert "vision" in m_verified.verified_capabilities
    assert "vision" in m_verified.capabilities
    assert m_verified.capability_source == "verified"
    assert by_name["mmproj-qwen-vl.gguf"].is_component is True

    # _normalize_models() marks vision verified from modalities.input=["image"], not filename alone
    norm_verified = _normalize_models(
        {
            "data": [
                {
                    "id": "qwen-vl-7b-q4.gguf",
                    "status": "loaded",
                    "modalities": {"input": ["text", "image"]},
                }
            ]
        }
    )
    assert len(norm_verified) == 1
    assert "vision" in norm_verified[0].verified_capabilities
    assert norm_verified[0].capability_source == "verified"

    norm_name_only = _normalize_models(
        {
            "data": [
                {
                    "id": "qwen-vl-7b-q4.gguf",
                    "status": "loaded",
                }
            ]
        }
    )
    assert len(norm_name_only) == 1
    assert "vision" not in norm_name_only[0].verified_capabilities
    assert norm_name_only[0].capability_source == "discovered"


def test_score_candidate_and_resolve_route_vision_verification() -> None:
    node_a = _make_node(
        "gpu-a",
        models=[
            LoadedModel(
                id="qwen-vl-7b-q4",
                status="loaded",
                capabilities=["vision"],
                verified_capabilities=[],
                capability_source="discovered",
                params_b=7.0,
                quant="Q4_K_M",
            )
        ],
    )
    node_b = _make_node(
        "gpu-b",
        models=[
            LoadedModel(
                id="qwen-vl-7b-q4-verified",
                status="loaded",
                capabilities=["vision"],
                verified_capabilities=["vision"],
                capability_source="verified",
                params_b=7.0,
                quant="Q4_K_M",
            )
        ],
    )

    res_unverified = score_candidate("vision", node_a, node_a.telemetry.models[0])  # type: ignore[union-attr]
    res_verified = score_candidate("vision", node_b, node_b.telemetry.models[0])  # type: ignore[union-attr]
    assert res_unverified is not None and res_verified is not None
    score_u, reason_u = res_unverified
    score_v, reason_v = res_verified
    assert round(score_v - score_u, 2) == 18.0
    assert "vision verified" in reason_v
    assert "vision unverified (no paired mmproj)" in reason_u

    image_body = {
        "model": "vision",
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "What is in this image?"},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},
                ],
            }
        ],
    }
    aliases = {
        "vision": AliasConfig(
            alias="vision",
            task_kind="vision",
            primary_node="gpu-a",
            primary_model="qwen-vl-7b-q4",
            fallback_node="gpu-b",
            fallback_model="qwen-vl-7b-q4-verified",
        )
    }

    # Prefers verified-vision fallback over unverified-vision primary
    decision_fb, reasons_fb = resolve_route(
        endpoint="/v1/chat/completions",
        requested_model="vision",
        body=image_body,
        nodes={"gpu-a": node_a, "gpu-b": node_b},
        aliases=aliases,
        control=ControlState(),
        guards=GuardConfig(),
    )
    assert decision_fb is not None
    assert decision_fb.node.node_id == "gpu-b"
    assert decision_fb.target_model == "qwen-vl-7b-q4-verified"
    assert decision_fb.fallback_reason == "vision unverified (no paired mmproj)"
    assert "gpu-a:vision unverified (no paired mmproj)" in reasons_fb

    # Falls back to unverified primary when no verified fallback exists, still recording reason
    aliases_no_verified_fb = {
        "vision": AliasConfig(
            alias="vision",
            task_kind="vision",
            primary_node="gpu-a",
            primary_model="qwen-vl-7b-q4",
        )
    }
    decision_prim, reasons_prim = resolve_route(
        endpoint="/v1/chat/completions",
        requested_model="vision",
        body=image_body,
        nodes={"gpu-a": node_a},
        aliases=aliases_no_verified_fb,
        control=ControlState(),
        guards=GuardConfig(),
    )
    assert decision_prim is not None
    assert decision_prim.node.node_id == "gpu-a"
    assert decision_prim.target_model == "qwen-vl-7b-q4"
    assert "gpu-a:vision unverified (no paired mmproj)" in reasons_prim


async def test_empirical_scheduler_feedback_loop_load_penalty_and_vram(tmp_path: Path) -> None:
    store = TraceStore(tmp_path / "traces.db")
    now = time.time()

    await store.append_event(
        ClusterEvent(
            id="load-1",
            timestamp=now,
            kind="model_load",
            node_id="gpu-1",
            detail="fast.gguf (cold, 12000ms)",
        )
    )
    await store.append_trace(
        TraceEntry(
            id="tr-1",
            timestamp=now,
            endpoint="/v1/chat/completions",
            requested_model="heavy",
            resolved_node="gpu-1",
            resolved_model="heavy.gguf",
            status_code=200,
            ttft_ms=120.0,
            duration_ms=500.0,
            tokens_per_sec=45.0,
            est_vram_mb=8192.0,
        )
    )
    await store.append_trace(
        TraceEntry(
            id="tr-2",
            timestamp=now,
            endpoint="/v1/chat/completions",
            requested_model="heavy",
            resolved_node="gpu-1",
            resolved_model="heavy.gguf",
            status_code=200,
            ttft_ms=420.0,
            duration_ms=800.0,
            tokens_per_sec=40.0,
            est_vram_mb=10240.0,
        )
    )

    stats = await store.node_model_stats()
    fast_stats = stats[("gpu-1", "fast.gguf")]
    assert fast_stats["sample_count"] == 0.0
    assert fast_stats["avg_load_ms"] == 12000.0
    assert fast_stats["load_sample_count"] == 1.0

    heavy_stats = stats[("gpu-1", "heavy.gguf")]
    assert heavy_stats["peak_vram_mb"] == 10240.0
    assert heavy_stats["ttft_p95_ms"] > 120.0

    unloaded_fast = LoadedModel(
        id="fast.gguf",
        status="unloaded",
        params_b=7.0,
        quant="Q4_K_M",
    )
    node = _make_node("gpu-1", models=[unloaded_fast])

    baseline = score_candidate("fast", node, unloaded_fast)
    penalized = score_candidate("fast", node, unloaded_fast, perf_stats=stats)
    assert baseline is not None and penalized is not None
    base_score, _ = baseline
    pen_score, pen_reason = penalized
    assert pen_score < base_score
    assert round(base_score - pen_score, 2) == 4.8  # min(12.0, 30.0) * 0.4
    assert "; load=12.0s" in pen_reason
