"""Tests for same-GPU multi-agent/multi-pane co-location, VRAM fit admission, and spillover."""

from __future__ import annotations

import time

from backend.router.config import GuardConfig, SplitchConfig
from backend.router.policy import estimate_node_model_vram_mb, resolve_route
from backend.router.telemetry import ClusterState
from backend.shared.models import (
    AliasConfig,
    ControlState,
    LoadedModel,
    NodeStatus,
    NodeTelemetry,
)


def _gpu_node(
    node_id: str,
    *,
    vram_total_mb: float = 24576.0,
    vram_free_mb: float = 16000.0,
    loaded_models: list[str] | None = None,
    unloaded_models: list[str] | None = None,
) -> NodeStatus:
    models = [LoadedModel(id=mid, status="loaded") for mid in (loaded_models or [])]
    models.extend(LoadedModel(id=mid, status="unloaded") for mid in (unloaded_models or []))
    return NodeStatus(
        node_id=node_id,
        display_name=node_id,
        role="gpu",
        agent_url="http://127.0.0.1:8090",
        engine_url="http://127.0.0.1:8081",
        online=True,
        telemetry=NodeTelemetry(
            node_id=node_id,
            platform="linux",
            timestamp=time.time(),
            engine_healthy=True,
            storage_mounted=True,
            vram_total_mb=vram_total_mb,
            vram_free_mb=vram_free_mb,
            models=models,
        ),
    )


def test_same_model_colocates_all_chats_on_same_gpu() -> None:
    cfg = SplitchConfig()
    cluster = ClusterState(cfg)
    # Tight free VRAM (only 2 GB free), but qwen3-14b is ALREADY loaded on gpu-0
    gpu0 = _gpu_node("gpu-0", vram_total_mb=24576.0, vram_free_mb=2048.0, loaded_models=["qwen3-14b"])
    cluster.nodes = {"gpu-0": gpu0}

    # Simulate 4 concurrent chats/agents all targeting the same loaded model on gpu-0
    for _ in range(4):
        dec, reasons = resolve_route(
            endpoint="/v1/chat/completions",
            requested_model="qwen3-14b",
            body={"messages": [{"role": "user", "content": "hi"}]},
            nodes=cluster.nodes,
            aliases={},
            control=ControlState(),
            guards=GuardConfig(min_vram_free_mb=4096),
            reserved_vram_mb=cluster.reserved_vram_mb,
            active_model_slots=cluster.active_model_slots,
        )
        assert dec is not None, reasons
        assert dec.node.node_id == "gpu-0"
        cluster.acquire_gpu_slot(gpu0, "qwen3-14b", estimate_node_model_vram_mb(gpu0, "qwen3-14b"))

    assert cluster.active_model_slots[("gpu-0", "qwen3-14b")] == 4
    assert gpu0.in_flight == 4
    assert ("gpu-0", "qwen3-14b") not in cluster.reserved_vram_mb  # already loaded -> 0 extra VRAM

    for _ in range(4):
        cluster.release_gpu_slot(gpu0, "qwen3-14b")
    assert gpu0.in_flight == 0
    assert cluster.active_model_slots == {}


def test_different_model_colocates_when_it_fits_and_spills_when_full() -> None:
    cfg = SplitchConfig()
    cluster = ClusterState(cfg)
    # 14b Q4_K_M ~ 9.5-10.5 GB estimated VRAM; gpu-0 has 14 GB free -> fits 1st 14b model,
    # remaining ~4 GB cannot fit 2nd 14b model -> spills to gpu-1
    gpu0 = _gpu_node(
        "gpu-0",
        vram_total_mb=24576.0,
        vram_free_mb=14336.0,
        unloaded_models=["model-a-14b", "model-b-14b"],
    )
    gpu1 = _gpu_node(
        "gpu-1",
        vram_total_mb=24576.0,
        vram_free_mb=20480.0,
        unloaded_models=["model-b-14b"],
    )
    cluster.nodes = {"gpu-0": gpu0, "gpu-1": gpu1}

    # 1st agent: model-a-14b fits on gpu-0
    dec_a, _ = resolve_route(
        endpoint="/v1/chat/completions",
        requested_model="model-a-14b",
        body={"messages": [{"role": "user", "content": "a"}]},
        nodes=cluster.nodes,
        aliases={},
        control=ControlState(),
        guards=GuardConfig(min_vram_free_mb=512),
        reserved_vram_mb=cluster.reserved_vram_mb,
        active_model_slots=cluster.active_model_slots,
    )
    assert dec_a is not None and dec_a.node.node_id == "gpu-0"
    cluster.acquire_gpu_slot(gpu0, "model-a-14b", estimate_node_model_vram_mb(gpu0, "model-a-14b"))

    # 2nd agent requesting model-a-14b ALSO co-locates on gpu-0
    dec_a2, _ = resolve_route(
        endpoint="/v1/chat/completions",
        requested_model="model-a-14b",
        body={"messages": [{"role": "user", "content": "a2"}]},
        nodes=cluster.nodes,
        aliases={},
        control=ControlState(),
        guards=GuardConfig(min_vram_free_mb=512),
        reserved_vram_mb=cluster.reserved_vram_mb,
        active_model_slots=cluster.active_model_slots,
    )
    assert dec_a2 is not None and dec_a2.node.node_id == "gpu-0"

    # 3rd agent requesting different model-b-14b: gpu-0 has insufficient remaining VRAM -> spills to gpu-1
    dec_b, reasons_b = resolve_route(
        endpoint="/v1/chat/completions",
        requested_model="model-b-14b",
        body={"messages": [{"role": "user", "content": "b"}]},
        nodes=cluster.nodes,
        aliases={},
        control=ControlState(),
        guards=GuardConfig(min_vram_free_mb=512),
        reserved_vram_mb=cluster.reserved_vram_mb,
        active_model_slots=cluster.active_model_slots,
    )
    assert dec_b is not None and dec_b.node.node_id == "gpu-1"
    assert "gpu-0:gpu-0_vram_low" in reasons_b

    cluster.release_gpu_slot(gpu0, "model-a-14b")
    cluster.release_gpu_slot(gpu0, "model-a-14b")


def test_different_small_models_colocate_on_same_gpu_when_both_fit() -> None:
    cfg = SplitchConfig()
    cluster = ClusterState(cfg)
    gpu0 = _gpu_node(
        "gpu-0",
        vram_total_mb=24576.0,
        vram_free_mb=16384.0,
        unloaded_models=["small-a-3b", "small-b-3b"],
    )
    cluster.nodes = {"gpu-0": gpu0}

    dec_a, _ = resolve_route(
        endpoint="/v1/chat/completions",
        requested_model="small-a-3b",
        body={"messages": []},
        nodes=cluster.nodes,
        aliases={},
        control=ControlState(),
        guards=GuardConfig(min_vram_free_mb=512),
        reserved_vram_mb=cluster.reserved_vram_mb,
        active_model_slots=cluster.active_model_slots,
    )
    assert dec_a is not None and dec_a.node.node_id == "gpu-0"
    cluster.acquire_gpu_slot(gpu0, "small-a-3b", estimate_node_model_vram_mb(gpu0, "small-a-3b"))

    dec_b, reasons_b = resolve_route(
        endpoint="/v1/chat/completions",
        requested_model="small-b-3b",
        body={"messages": []},
        nodes=cluster.nodes,
        aliases={},
        control=ControlState(),
        guards=GuardConfig(min_vram_free_mb=512),
        reserved_vram_mb=cluster.reserved_vram_mb,
        active_model_slots=cluster.active_model_slots,
    )
    assert dec_b is not None, reasons_b
    assert dec_b.node.node_id == "gpu-0"
    cluster.release_gpu_slot(gpu0, "small-a-3b")


def test_release_gpu_slot_idempotent_and_retains_reservation_until_last_release() -> None:
    cfg = SplitchConfig()
    cluster = ClusterState(cfg)
    gpu0 = _gpu_node(
        "gpu-0",
        vram_total_mb=24576.0,
        vram_free_mb=14336.0,
        unloaded_models=["model-a-14b"],
    )
    cluster.nodes = {"gpu-0": gpu0}

    # Releasing when no slot is active must not underflow
    cluster.release_gpu_slot(gpu0, "model-a-14b")
    assert gpu0.in_flight == 0
    assert cluster.active_model_slots == {}
    assert cluster.reserved_vram_mb == {}

    est_vram = estimate_node_model_vram_mb(gpu0, "model-a-14b")
    assert est_vram > 0

    cluster.acquire_gpu_slot(gpu0, "model-a-14b", est_vram)
    cluster.acquire_gpu_slot(gpu0, "model-a-14b", est_vram)
    assert cluster.active_model_slots[("gpu-0", "model-a-14b")] == 2
    assert gpu0.in_flight == 2
    assert cluster.reserved_vram_mb[("gpu-0", "model-a-14b")] == est_vram

    # Partial release keeps reserved_vram_mb until the last concurrent user finishes
    cluster.release_gpu_slot(gpu0, "model-a-14b")
    assert cluster.active_model_slots[("gpu-0", "model-a-14b")] == 1
    assert gpu0.in_flight == 1
    assert cluster.reserved_vram_mb[("gpu-0", "model-a-14b")] == est_vram

    # Final release clears both active slot and VRAM reservation
    cluster.release_gpu_slot(gpu0, "model-a-14b")
    assert ("gpu-0", "model-a-14b") not in cluster.active_model_slots
    assert ("gpu-0", "model-a-14b") not in cluster.reserved_vram_mb
    assert gpu0.in_flight == 0

    # Extra redundant release remains idempotent
    cluster.release_gpu_slot(gpu0, "model-a-14b")
    assert gpu0.in_flight == 0
    assert cluster.active_model_slots == {}
    assert cluster.reserved_vram_mb == {}


def test_releasing_slots_frees_reserved_vram_for_previously_spilled_model() -> None:
    cfg = SplitchConfig()
    cluster = ClusterState(cfg)
    gpu0 = _gpu_node(
        "gpu-0",
        vram_total_mb=24576.0,
        vram_free_mb=14336.0,
        unloaded_models=["model-a-14b", "model-b-14b"],
    )
    gpu1 = _gpu_node(
        "gpu-1",
        vram_total_mb=24576.0,
        vram_free_mb=20480.0,
        unloaded_models=["model-b-14b"],
    )
    cluster.nodes = {"gpu-0": gpu0, "gpu-1": gpu1}

    est_a = estimate_node_model_vram_mb(gpu0, "model-a-14b")
    # Two concurrent acquisitions reserve VRAM only once (not 2x)
    cluster.acquire_gpu_slot(gpu0, "model-a-14b", est_a)
    cluster.acquire_gpu_slot(gpu0, "model-a-14b", est_a)
    assert cluster.reserved_vram_mb == {("gpu-0", "model-a-14b"): est_a}

    # While model-a-14b holds reservation, model-b-14b spills to gpu-1
    dec_spill, reasons_spill = resolve_route(
        endpoint="/v1/chat/completions",
        requested_model="model-b-14b",
        body={"messages": [{"role": "user", "content": "b"}]},
        nodes=cluster.nodes,
        aliases={},
        control=ControlState(),
        guards=GuardConfig(min_vram_free_mb=512),
        reserved_vram_mb=cluster.reserved_vram_mb,
        active_model_slots=cluster.active_model_slots,
    )
    assert dec_spill is not None and dec_spill.node.node_id == "gpu-1"
    assert "gpu-0:gpu-0_vram_low" in reasons_spill

    # Partial release keeps reservation, so model-b-14b still spills
    cluster.release_gpu_slot(gpu0, "model-a-14b")
    dec_still_spill, _ = resolve_route(
        endpoint="/v1/chat/completions",
        requested_model="model-b-14b",
        body={"messages": [{"role": "user", "content": "b2"}]},
        nodes=cluster.nodes,
        aliases={},
        control=ControlState(),
        guards=GuardConfig(min_vram_free_mb=512),
        reserved_vram_mb=cluster.reserved_vram_mb,
        active_model_slots=cluster.active_model_slots,
    )
    assert dec_still_spill is not None and dec_still_spill.node.node_id == "gpu-1"

    # Releasing the final slot frees reserved_vram_mb so model-b-14b now fits on gpu-0
    cluster.release_gpu_slot(gpu0, "model-a-14b")
    assert cluster.reserved_vram_mb == {}

    dec_fit, reasons_fit = resolve_route(
        endpoint="/v1/chat/completions",
        requested_model="model-b-14b",
        body={"messages": [{"role": "user", "content": "b3"}]},
        nodes=cluster.nodes,
        aliases={},
        control=ControlState(),
        guards=GuardConfig(min_vram_free_mb=512),
        reserved_vram_mb=cluster.reserved_vram_mb,
        active_model_slots=cluster.active_model_slots,
    )
    assert dec_fit is not None, reasons_fit
    assert dec_fit.node.node_id == "gpu-0"


def test_alias_spills_to_fallback_when_primary_vram_reserved() -> None:
    cfg = SplitchConfig()
    cluster = ClusterState(cfg)
    gpu0 = _gpu_node(
        "gpu-0",
        vram_total_mb=24576.0,
        vram_free_mb=14336.0,
        unloaded_models=["model-a-14b", "model-b-14b"],
    )
    gpu1 = _gpu_node(
        "gpu-1",
        vram_total_mb=24576.0,
        vram_free_mb=20480.0,
        unloaded_models=["model-b-14b"],
    )
    cluster.nodes = {"gpu-0": gpu0, "gpu-1": gpu1}
    aliases = {
        "heavy": AliasConfig(
            alias="heavy",
            task_kind="chat",
            primary_node="gpu-0",
            primary_model="model-b-14b",
            fallback_node="gpu-1",
            fallback_model="model-b-14b",
        )
    }

    cluster.acquire_gpu_slot(gpu0, "model-a-14b", estimate_node_model_vram_mb(gpu0, "model-a-14b"))

    dec, reasons = resolve_route(
        endpoint="/v1/chat/completions",
        requested_model="heavy",
        body={"messages": [{"role": "user", "content": "complex"}]},
        nodes=cluster.nodes,
        aliases=aliases,
        control=ControlState(),
        guards=GuardConfig(min_vram_free_mb=512),
        reserved_vram_mb=cluster.reserved_vram_mb,
        active_model_slots=cluster.active_model_slots,
    )
    assert dec is not None
    assert dec.node.node_id == "gpu-1"
    assert dec.target_model == "model-b-14b"
    assert dec.fallback_reason == "gpu-0_vram_low"
    assert "gpu-0:gpu-0_vram_low" in reasons

    cluster.release_gpu_slot(gpu0, "model-a-14b")
