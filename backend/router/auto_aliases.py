"""Capability-based multi-node automatic alias scoring and synchronization."""

from __future__ import annotations

import logging
import os
import time
from typing import Literal

from backend.shared.model_capabilities import (
    classify_model_kind,
    infer_model_capabilities,
    parse_param_billions,
    parse_quant_score,
)
from backend.shared.models.telemetry import AliasConfig, LoadedModel, NodeStatus

logger = logging.getLogger("splitch.router.aliases")

CANONICAL_AUTO_ROLES: tuple[str, ...] = (
    "fast",
    "heavy",
    "coder",
    "vision",
    "reasoning",
    "embed",
)

ROLE_TASK_KIND: dict[str, Literal["chat", "code", "fim", "embed", "vision", "image", "video"]] = {
    "fast": "chat",
    "heavy": "chat",
    "coder": "code",
    "vision": "vision",
    "reasoning": "chat",
    "embed": "embed",
}

HYSTERESIS_MARGIN = 5.0
DEFAULT_RECENT_DOWNLOAD_WINDOW_S = 900.0
RECENT_DOWNLOAD_TOLERANCE = 2.0
_SKIP_ID_TOKENS = ("mmproj", "imatrix")
_NON_LLM_KINDS = {"image-gen", "video-gen", "audio", "component"}


def _is_uncensored_or_abliterated(model_id: str, caps: set[str] | list[str] | tuple[str, ...]) -> bool:
    low = model_id.lower()
    return "uncen" in caps or "abliterated" in low or "uncensored" in low


def _iter_node_models(node: NodeStatus) -> list[LoadedModel]:
    t = node.telemetry
    if t is None:
        return []
    return [*t.models, *t.strata_models, *t.mlx_models]


def inventory_signature(
    nodes: dict[str, NodeStatus],
) -> tuple[tuple[str, bool, tuple[tuple[str, bool, tuple[str, ...]], ...]], ...]:
    """Build a lightweight deterministic signature of node online state + model inventories.

    Decouples from transient `loading` state flicker by keying on `m.status == "loaded"`.
    """
    sig: list[tuple[str, bool, tuple[tuple[str, bool, tuple[str, ...]], ...]]] = []
    for node_id in sorted(nodes):
        node = nodes[node_id]
        models_sig: tuple[tuple[str, bool, tuple[str, ...]], ...] = ()
        all_models = _iter_node_models(node)
        if node.online and all_models:
            models_sig = tuple(
                (m.id, m.status == "loaded", tuple(sorted(m.capabilities or ())))
                for m in sorted(all_models, key=lambda x: x.id)
            )
        sig.append((node_id, node.online, models_sig))
    return tuple(sig)


def score_candidate(
    role: str,
    node: NodeStatus,
    model: LoadedModel,
    *,
    perf_stats: dict[tuple[str, str], dict[str, float]] | None = None,
    bench_profiles: dict[tuple[str, str], dict[str, float]] | None = None,
) -> tuple[float, str] | None:
    """Score a (node, model) candidate for a canonical alias role, or None if ineligible."""
    if not node.online or node.telemetry is None or not model.id:
        return None
    low_id = model.id.lower()
    if any(tok in low_id for tok in _SKIP_ID_TOKENS):
        return None

    caps = set(model.capabilities or ()) | set(infer_model_capabilities(model.id))
    kind, is_comp = classify_model_kind(model.id, capabilities=list(caps))
    if model.is_component or is_comp or model.model_kind in _NON_LLM_KINDS or kind in _NON_LLM_KINDS:
        return None

    params_b = model.params_b if model.params_b is not None else parse_param_billions(model.id)
    quant_str = model.quant or model.id
    quant = parse_quant_score(quant_str)
    is_loaded = model.status == "loaded"

    t = node.telemetry
    vram_gb = max(0.0, float(t.vram_total_mb or 0.0) / 1024.0)
    ram_gb = max(0.0, float(t.ram_total_mb or 0.0) / 1024.0)
    is_unified = node.role == "unified" or any(g.is_unified for g in t.gpus)
    is_accel = node.role in ("gpu", "unified") or is_unified
    mem_gb = max(vram_gb, ram_gb) if is_unified else (vram_gb if vram_gb > 0 else ram_gb * 0.5)
    quality_loaded_bonus = 4.0 if is_loaded else 0.0
    fast_loaded_bonus = 10.0 if is_loaded else 0.0

    est_gb: float | None = (
        (float(model.size_bytes) / (1024.0**3))
        if model.size_bytes and model.size_bytes > 0
        else (params_b * 0.6 if params_b is not None else None)
    )
    perf = (perf_stats or {}).get((node.node_id, model.id))
    if perf and float(perf.get("peak_vram_mb", 0.0)) > 0:
        peak_gb = float(perf["peak_vram_mb"]) / 1024.0
        if est_gb is None or peak_gb > est_gb:
            est_gb = peak_gb

    fit_bonus = 0.0
    fit_note = ""
    if est_gb is not None and mem_gb > 0 and is_accel:
        fit_ratio = 0.85 if is_unified else 0.92
        if est_gb <= mem_gb * fit_ratio:
            fit_bonus = 14.0
            fit_note = "; fits unified mem" if is_unified else "; fits VRAM"
        elif est_gb > mem_gb:
            fit_bonus = -22.0
            fit_note = "; exceeds unified mem" if is_unified else "; exceeds VRAM"

    err_penalty = 0.0
    tps_note = ""
    perf_weight = 0.0
    if perf and perf.get("sample_count", 0.0) >= 3.0:
        perf_weight = min(1.0, (float(perf["sample_count"]) - 2.0) / 6.0)
        err_penalty = 30.0 * float(perf.get("error_rate", 0.0)) * perf_weight

    bench_bonus = 0.0
    bprof = (bench_profiles or {}).get((node.node_id, model.id))
    if bprof:
        b_recall = float(bprof.get("recall_pct", 0.0))
        b_ctx = int(bprof.get("max_fit_ctx", 0))
        if b_recall >= 90.0 and b_ctx >= 65536 and role in ("coder", "heavy", "reasoning"):
            bench_bonus = 6.0
        elif 0.0 < b_recall < 50.0:
            bench_bonus = -12.0

    if role == "embed":
        if "embed" not in caps and model.model_kind != "embed" and kind != "embed":
            return None
        score = 50.0 + quality_loaded_bonus + quant * 10.0 + min(mem_gb, 32.0) * 0.2 - min(node.latency_ms, 200.0) * 0.02 - err_penalty
        reason = f"embed cap; {'loaded' if is_loaded else 'on-disk'}; q={quant:.2f}"
        return round(score, 2), reason

    if "embed" in caps or model.model_kind == "embed" or kind == "embed":
        return None

    if role == "vision":
        if "vision" not in caps:
            return None
        verified_caps = set(model.verified_capabilities or ())
        vision_verified = "vision" in verified_caps
        verified_bonus = 18.0 if vision_verified else 0.0
        v_note = "vision verified" if vision_verified else "vision unverified (no paired mmproj)"
        size_pts = min(params_b or 7.0, 100.0) * 0.6
        score = 40.0 + verified_bonus + size_pts + quant * 15.0 + quality_loaded_bonus + fit_bonus + (8.0 if is_accel else 0.0) + min(mem_gb, 128.0) * 0.15 - err_penalty
        reason = f"{v_note}; {params_b or '?'}B; {'loaded' if is_loaded else 'on-disk'}; mem={mem_gb:.0f}GB{fit_note}"
        return round(score, 2), reason

    if role == "reasoning":
        if "reasoning" not in caps:
            return None
        size_pts = min(params_b or 8.0, 120.0) * 0.65
        score = 40.0 + size_pts + quant * 15.0 + quality_loaded_bonus + fit_bonus + min(mem_gb, 128.0) * 0.15 - err_penalty
        reason = f"reasoning cap; {params_b or '?'}B; {'loaded' if is_loaded else 'on-disk'}{fit_note}"
        return round(score, 2), reason

    if role == "coder":
        if "coder" not in caps:
            return None
        size_pts = min(params_b or 14.0, 120.0) * 0.6
        score = 45.0 + size_pts + quant * 15.0 + quality_loaded_bonus + fit_bonus + bench_bonus + min(mem_gb, 128.0) * 0.15 - err_penalty
        reason = f"coder cap; {params_b or '?'}B; {'loaded' if is_loaded else 'on-disk'}{fit_note}"
        return round(score, 2), reason

    if role == "heavy":
        size_pts = min(params_b or 8.0, 120.0) * 0.9
        tiny_penalty = -15.0 if (params_b is not None and params_b <= 5.0) else 0.0
        spec_bonus = 6.0 if ("coder" in caps or "reasoning" in caps) else 0.0
        score = size_pts + tiny_penalty + quant * 20.0 + quality_loaded_bonus + fit_bonus + bench_bonus + (8.0 if is_accel else 0.0) + min(mem_gb, 128.0) * 0.25 + spec_bonus - err_penalty
        reason = f"{params_b or '?'}B; q={quant:.2f}; {'loaded' if is_loaded else 'on-disk'}; mem={mem_gb:.0f}GB{fit_note}"
        return round(score, 2), reason

    if role == "fast":
        is_moe = "moe" in caps
        if params_b is None:
            size_pts = 18.0
        elif params_b <= 9.0:
            size_pts = 34.0
        elif params_b <= 15.0:
            size_pts = 28.0
        elif params_b <= 35.0:
            size_pts = 16.0 if is_moe else 6.0
        else:
            size_pts = 10.0 if is_moe else -10.0
        moe_bonus = 20.0 if is_moe else 0.0
        perf_bonus = 0.0
        if perf and perf_weight > 0.0 and perf.get("median_tps", 0.0) > 0:
            med_tps = float(perf["median_tps"])
            ttft_ms = float(perf.get("ttft_p50_ms", 0.0))
            perf_bonus = (
                min(med_tps, 120.0) * 0.35 - min(ttft_ms, 5000.0) * 0.002
            ) * perf_weight
            tps_note = f"; {med_tps:.0f}tok/s"
        load_penalty = 0.0
        load_note = ""
        avg_load_ms = float(perf.get("avg_load_ms", 0.0)) if perf else 0.0
        if not is_loaded and avg_load_ms > 0.0:
            load_s = avg_load_ms / 1000.0
            load_penalty = min(load_s, 30.0) * 0.4
            load_note = f"; load={load_s:.1f}s"
        score = size_pts + moe_bonus + fast_loaded_bonus + (fit_bonus if fit_bonus > 0 else 0.0) + quant * 12.0 + min(mem_gb, 64.0) * 0.1 + perf_bonus - load_penalty - err_penalty
        reason = f"{params_b or '?'}B{' MoE' if is_moe else ''}; {'loaded' if is_loaded else 'on-disk'}{tps_note}{load_note}"
        return round(score, 2), reason

    return None


def recompute_auto_aliases(
    nodes: dict[str, NodeStatus],
    aliases: dict[str, AliasConfig],
    *,
    perf_stats: dict[tuple[str, str], dict[str, float]] | None = None,
    suppressed_roles: set[str] | None = None,
    trigger: str = "sync",
    force: bool = False,
    now_ts: float | None = None,
) -> tuple[bool, list[str]]:
    """
    Recompute canonical auto-managed aliases across all online nodes.

    Manual aliases (`managed_by == "manual"`) and tombstoned roles in
    `suppressed_roles` are never overwritten or recreated.
    Prefers standard/non-abliterated models over `uncen`/`abliterated` variants on ties.
    Recently downloaded competitive models (within `SPLITCH_RECENT_DOWNLOAD_WINDOW_S`)
    bypass `HYSTERESIS_MARGIN` so fresh pulls surface in auto-aliases automatically.
    Returns `(changed, updated_alias_names)` where `changed` only reflects
    structural routing changes (not cosmetic `auto_score`/`auto_reason` drift).
    """
    changed = False
    updated: list[str] = []
    eff_now = time.time() if now_ts is None else now_ts
    try:
        recent_window_s = max(
            0.0,
            float(
                os.getenv(
                    "SPLITCH_RECENT_DOWNLOAD_WINDOW_S",
                    str(DEFAULT_RECENT_DOWNLOAD_WINDOW_S),
                )
            ),
        )
    except ValueError:
        recent_window_s = DEFAULT_RECENT_DOWNLOAD_WINDOW_S

    for role in CANONICAL_AUTO_ROLES:
        if suppressed_roles and role in suppressed_roles:
            continue
        existing = aliases.get(role)
        if existing is not None and existing.managed_by == "manual":
            continue

        # (score, reason, node_id, model_id, is_uncen, downloaded_at)
        candidates: list[tuple[float, str, str, str, bool, float]] = []
        seen_pairs: set[tuple[str, str]] = set()
        for node_id in sorted(nodes):
            node = nodes[node_id]
            if not node.online or node.telemetry is None:
                continue
            for m in _iter_node_models(node):
                pair = (node.node_id, m.id)
                if pair in seen_pairs:
                    continue
                scored = score_candidate(role, node, m, perf_stats=perf_stats)
                if scored is not None:
                    seen_pairs.add(pair)
                    caps = set(m.capabilities or ()) | set(infer_model_capabilities(m.id))
                    is_uncen = _is_uncensored_or_abliterated(m.id, caps)
                    dl_ts = float(m.downloaded_at) if m.downloaded_at else 0.0
                    candidates.append((scored[0], scored[1], node.node_id, m.id, is_uncen, dl_ts))

        if not candidates:
            if existing is not None and existing.managed_by == "auto":
                del aliases[role]
                changed = True
                updated.append(role)
            continue

        # Prefer higher score, then standard (non-abliterated/non-uncen), then deterministic ID.
        candidates.sort(key=lambda c: (-c[0], c[4], c[2], c[3]))
        best_score, best_reason, primary_node, primary_model, _, _ = candidates[0]

        if not force and existing is not None and existing.managed_by == "auto":
            existing_cand = next(
                (
                    c
                    for c in candidates
                    if c[2] == existing.primary_node and c[3] == existing.primary_model
                ),
                None,
            )
            if existing_cand is not None:
                ex_score, ex_reason, ex_nid, ex_mid, _, _ = existing_cand
                recent_promoted = None
                if recent_window_s > 0.0:
                    recent_cands = [
                        c
                        for c in candidates
                        if (c[2] != ex_nid or c[3] != ex_mid)
                        and c[5] > 0.0
                        and (eff_now - recent_window_s) <= c[5] <= (eff_now + 60.0)
                        and c[0] >= ex_score - RECENT_DOWNLOAD_TOLERANCE
                    ]
                    if recent_cands:
                        # Prefer highest score, then standard/non-abliterated, then most recent.
                        recent_cands.sort(key=lambda c: (-c[0], c[4], -c[5], c[2], c[3]))
                        recent_promoted = recent_cands[0]
                if recent_promoted is not None:
                    best_score, best_reason, primary_node, primary_model, _, _ = recent_promoted
                elif best_score - ex_score < HYSTERESIS_MARGIN:
                    best_score, best_reason, primary_node, primary_model = (
                        ex_score,
                        ex_reason,
                        ex_nid,
                        ex_mid,
                    )

        fallback_node: str | None = None
        fallback_model: str | None = None
        for _, _, c_nid, c_mid, _, _ in candidates:
            if c_nid != primary_node:
                fallback_node = c_nid
                fallback_model = c_mid
                break

        next_cfg = AliasConfig(
            alias=role,
            task_kind=ROLE_TASK_KIND[role],
            primary_node=primary_node,
            primary_model=primary_model,
            fallback_node=fallback_node,
            fallback_model=fallback_model,
            managed_by="auto",
            auto_score=best_score,
            auto_reason=best_reason,
        )

        structural_changed = (
            existing is None
            or existing.managed_by != "auto"
            or existing.task_kind != next_cfg.task_kind
            or existing.primary_node != next_cfg.primary_node
            or existing.primary_model != next_cfg.primary_model
            or existing.fallback_node != next_cfg.fallback_node
            or existing.fallback_model != next_cfg.fallback_model
        )
        if structural_changed:
            prev_target = (
                f"{existing.primary_node}/{existing.primary_model}"
                if existing is not None
                else "<none>"
            )
            prev_score = (
                existing.auto_score
                if existing is not None and existing.auto_score is not None
                else 0.0
            )
            logger.info(
                "auto-alias %s: %s -> %s/%s (trigger=%s, score %.2f -> %.2f)",
                role,
                prev_target,
                next_cfg.primary_node,
                next_cfg.primary_model,
                trigger,
                prev_score,
                best_score,
            )
            aliases[role] = next_cfg
            changed = True
            updated.append(role)
        elif existing is not None:
            # Update cosmetic score/reason in place without triggering persistence/events.
            existing.auto_score = best_score
            existing.auto_reason = best_reason

    return changed, updated
