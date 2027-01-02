"""Pure deterministic N-node routing policy for Splitch."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Any

from backend.router.config import GuardConfig
from backend.shared.models import AliasConfig, ControlState, NodeStatus

_PARAM_BILLIONS_RE = re.compile(r"(?:^|[^a-z0-9])(\d+(?:\.\d+)?)b(?:-a\d+(?:\.\d+)?b)?(?:[^a-z0-9]|$)", re.IGNORECASE)
_QUANT_BITS_TABLE: tuple[tuple[str, float], ...] = (
    ("iq1", 1.75),
    ("iq2", 2.3),
    ("q2", 2.7),
    ("iq3", 3.3),
    ("q3", 3.6),
    ("iq4", 4.3),
    ("q4", 4.65),
    ("q5", 5.65),
    ("q6", 6.6),
    ("q8", 8.5),
    ("bf16", 16.0),
    ("f16", 16.0),
    ("fp16", 16.0),
)


def estimate_model_vram_mb(model_id: str) -> float | None:
    """
    Estimate minimum VRAM (MB) required to load `model_id` when parameter count (e.g. `32b`, `70b`)
    is present in the model identifier. Returns None when parameter count cannot be inferred.
    """
    m = _PARAM_BILLIONS_RE.search(model_id or "")
    if not m:
        return None
    try:
        params_b = float(m.group(1))
    except ValueError:
        return None
    if params_b <= 0 or params_b > 2000:
        return None
    lower = model_id.lower()
    bpw = 4.65  # default Q4_K_M assumption when no quant suffix is present
    for token, bits in _QUANT_BITS_TABLE:
        if token in lower:
            bpw = bits
            break
    weights_gb = (params_b * bpw) / 8.0
    # Add ~12% runtime + KV cache minimum overhead
    return round(weights_gb * 1.12 * 1024.0, 1)


@dataclass(frozen=True)
class RouteDecision:
    node: NodeStatus
    target_model: str
    requested_model: str
    fallback_reason: str | None = None
    use_strata_proxy: bool = False
    use_mlx_proxy: bool = False
    kv_affinity_hit: str | None = None


def _kv_affinity_rank(
    node: NodeStatus | None,
    target_model: str,
    kv_affinity_keys: tuple[str, ...] = (),
    hot_kv_by_node: dict[str, tuple[str, str]] | None = None,
) -> tuple[int, str | None]:
    """
    Score a node's KV-cache warmth for `kv_affinity_keys` on `target_model`.
    Lower rank is warmer:
      0 = hot in-RAM slot 0 for the active conversation + model
      1 = on-disk conversation/branch `.kv` snapshot on this node
      2 = on-disk shared static prefix (`pfx_*`) `.kv` snapshot on this node
      3 = cold (no KV match)
    """
    if node is None or not kv_affinity_keys:
        return 3, None
    if hot_kv_by_node:
        hot_entry = hot_kv_by_node.get(node.node_id)
        if hot_entry is not None and hot_entry[1] == target_model:
            hot_conv_key = f"conv_{hot_entry[0]}"
            if hot_conv_key in kv_affinity_keys:
                return 0, f"ram:{hot_conv_key}"
    t = node.telemetry
    if t is None or not t.kv_cache_keys:
        return 3, None
    known = set(t.kv_cache_keys)
    for key in kv_affinity_keys:
        if not key.startswith("pfx_") and key in known:
            return 1, f"disk:{key}"
    for key in kv_affinity_keys:
        if key.startswith("pfx_") and key in known:
            return 2, f"prefix:{key}"
    return 3, None


def _node_serves_strata_model(node: NodeStatus, target_model: str) -> bool:
    t = node.telemetry
    if t is None or not t.strata_healthy:
        return False
    return any(m.id == target_model for m in t.strata_models)


def _node_serves_mlx_model(node: NodeStatus, target_model: str) -> bool:
    t = node.telemetry
    if t is None or not (t.mlx_healthy or t.mlx_installed):
        return False
    if any(m.id == target_model for m in t.models):
        return False
    return any(m.id == target_model for m in t.mlx_models)


def _extract_text_len(value: Any) -> int:
    if isinstance(value, str):
        return len(value)
    if isinstance(value, list):
        total = 0
        for item in value:
            if isinstance(item, str):
                total += len(item)
            elif isinstance(item, dict):
                for field in ("text", "content", "input_text"):
                    if field in item:
                        total += _extract_text_len(item[field])
        return total
    return 0


def estimate_prompt_chars(body: dict[str, Any]) -> int:
    total = 0
    if "messages" in body and isinstance(body["messages"], list):
        for msg in body["messages"]:
            if isinstance(msg, dict):
                total += _extract_text_len(msg.get("content"))
    for key in ("system", "instructions", "prompt", "input_prefix", "input_suffix", "input"):
        if key in body:
            total += _extract_text_len(body.get(key))
    return total


def watched_gpu_metrics(node: NodeStatus) -> tuple[float, float, float, float]:
    """
    Compute `(non_llm_vram_mb, gpu_util_percent, vram_total_mb, vram_free_mb)` across the GPUs
    monitored for yield on `node`.
    If `node.yield_gpu_indices` is set (e.g. `[1]` for a dedicated compute GPU while GPU 0 is
    the gaming display card), gaming on GPU 0 does NOT force-yield the node.
    """
    t = node.telemetry
    if t is None:
        return 0.0, 0.0, 0.0, 0.0
    if t.gpus and node.yield_gpu_indices:
        idx_set = set(node.yield_gpu_indices)
        watched = [g for g in t.gpus if g.index in idx_set]
        if watched:
            return (
                round(sum(g.non_llm_vram_mb for g in watched), 1),
                round(max((g.util_percent for g in watched), default=0.0), 1),
                round(sum(g.vram_total_mb for g in watched), 1),
                round(sum(g.vram_free_mb for g in watched), 1),
            )
    return t.non_llm_vram_mb, t.gpu_util_percent, t.vram_total_mb, t.vram_free_mb


SPLITCH_POST_WORK_GRACE_S = 35.0


def is_splitch_recently_active(
    node: NodeStatus, grace_s: float = SPLITCH_POST_WORK_GRACE_S
) -> bool:
    """True while Splitch has in-flight work or within the post-job telemetry settle window."""
    if node.in_flight > 0:
        return True
    return node.last_splitch_work_ts > 0.0 and (time.time() - node.last_splitch_work_ts) < grace_s


def _lookup_bench_profile(
    bench_profiles: Any | None, node_id: str, target_model: str
) -> Any | None:
    if not bench_profiles:
        return None
    if isinstance(bench_profiles, dict):
        return bench_profiles.get((node_id, target_model))
    if isinstance(bench_profiles, (list, tuple)):
        for item in bench_profiles:
            nid = item.get("node_id") if isinstance(item, dict) else getattr(item, "node_id", "")
            mid = item.get("model") if isinstance(item, dict) else getattr(item, "model", "")
            if nid == node_id and mid == target_model:
                return item
    return None


def estimate_node_model_vram_mb(
    node: NodeStatus,
    target_model: str,
    *,
    est_prompt_tokens: int = 0,
    bench_profiles: Any | None = None,
) -> float:
    base_mb = 0.0
    if node.telemetry is not None:
        for m in (*node.telemetry.models, *node.telemetry.strata_models, *node.telemetry.mlx_models):
            if m.id == target_model and m.size_bytes and m.size_bytes > 0:
                base_mb = round((float(m.size_bytes) / (1024**2)) * 1.12, 1)
                break
    if base_mb <= 0.0:
        est = estimate_model_vram_mb(target_model)
        base_mb = float(est) if est is not None and est > 0 else 0.0

    kv_add_mb = 0.0
    if est_prompt_tokens > 0:
        kv_mb_per_1k = 0.0
        prof = _lookup_bench_profile(bench_profiles, node.node_id, target_model)
        if prof is not None:
            raw_rate = (
                prof.get("kv_mb_per_1k_tokens", 0.0)
                if isinstance(prof, dict)
                else getattr(prof, "kv_mb_per_1k_tokens", 0.0)
            )
            kv_mb_per_1k = max(0.0, float(raw_rate or 0.0))
        if kv_mb_per_1k <= 0.0:
            # Conservative default ~16 MB per 1k tokens (~1 GB at 64k) when unmeasured
            kv_mb_per_1k = 16.0
        kv_add_mb = round((float(est_prompt_tokens) / 1000.0) * kv_mb_per_1k, 1)

    return round(base_mb + kv_add_mb, 1)


def is_external_vram_busy(node: NodeStatus, guards: GuardConfig) -> bool:
    """Return True when external (non-LLM) VRAM usage should trigger Gaming-Mode yield.

    Triggers when either:
    1. Non-LLM VRAM reaches ``guards.non_llm_vram_threshold_mb`` (default 4096 MB), OR
    2. VRAM-pressure early-yield: ``yield_on_gaming`` is enabled, an LLM is currently
       loaded on the GPU, non-LLM VRAM exceeds desktop idle (>= min(threshold, 1536 MB)),
       and free VRAM has dropped below 2048 MB — evicting the LLM *before* a launching
       3D game spills its initial Vulkan/DX12 heaps over PCIe into system RAM.
    """
    if node.role != "gpu" or node.telemetry is None:
        return False
    non_llm_mb, _gpu_util, vram_total, vram_free = watched_gpu_metrics(node)
    if non_llm_mb >= guards.non_llm_vram_threshold_mb:
        return True
    if not node.yield_on_gaming or vram_total <= 0:
        return False
    t = node.telemetry
    has_loaded_llm = any(
        m.status == "loaded"
        for m in (*t.models, *t.strata_models, *t.mlx_models)
    )
    if not has_loaded_llm:
        return False
    early_non_llm_mb = min(float(guards.non_llm_vram_threshold_mb), 1536.0)
    return non_llm_mb >= early_non_llm_mb and vram_free < 2048.0


def check_node_eligibility(
    node: NodeStatus | None,
    target_model: str,
    control: ControlState,
    guards: GuardConfig,
    *,
    exclude_nodes: set[str] | None = None,
    reserved_vram_mb: dict[tuple[str, str], float] | None = None,
    active_model_slots: dict[tuple[str, str], int] | None = None,
    est_prompt_tokens: int = 0,
    bench_profiles: dict[tuple[str, str], Any] | None = None,
) -> str | None:
    """Returns None if eligible, or a concise machine-readable block reason."""
    if node is None:
        return "node_unknown"
    if exclude_nodes and node.node_id in exclude_nodes:
        return f"{node.node_id}_upstream_error"
    if not node.online or node.telemetry is None:
        return f"{node.node_id}_offline"
    has_mlx_capable = bool(node.telemetry.mlx_healthy or (node.telemetry.mlx_installed and node.telemetry.mlx_models))
    if not node.telemetry.engine_healthy and not node.telemetry.strata_healthy and not has_mlx_capable:
        return f"{node.node_id}_engine_down"
    if control.force_node != "auto" and node.node_id != control.force_node:
        return f"forced_{control.force_node}"
    if node.circuit_open_until > time.time() and control.force_node != node.node_id:
        return f"{node.node_id}_circuit_open"
    if control.gaming_mode and node.yield_on_gaming:
        return "gaming_mode"

    t = node.telemetry
    if est_prompt_tokens > 0:
        node_ctx = int(t.context_length or 0)
        if node_ctx > 0 and est_prompt_tokens > node_ctx:
            return f"{node.node_id}_ctx_exceeds_limit"
        prof = _lookup_bench_profile(bench_profiles, node.node_id, target_model)
        if prof is not None:
            oom_ctx = (
                prof.get("oom_ctx")
                if isinstance(prof, dict)
                else getattr(prof, "oom_ctx", None)
            )
            if oom_ctx and int(oom_ctx) > 0 and est_prompt_tokens >= int(oom_ctx):
                return f"{node.node_id}_ctx_exceeds_limit"

    model_loaded = any(
        m.id == target_model and m.status == "loaded"
        for m in (*t.models, *t.strata_models, *t.mlx_models)
    )
    model_reserved = bool(
        active_model_slots and active_model_slots.get((node.node_id, target_model), 0) > 0
    )

    if node.role == "gpu":
        _non_llm_mb, gpu_util, vram_total, vram_free = watched_gpu_metrics(node)
        if is_external_vram_busy(node, guards):
            return f"{node.node_id}_gpu_busy_app"
        if gpu_util >= guards.max_external_gpu_util_percent and not is_splitch_recently_active(node):
            return f"{node.node_id}_gpu_busy"
        if node.yield_on_gaming and node.yield_until_ts > time.time():
            return f"{node.node_id}_gpu_cooldown"
        if not model_loaded and not model_reserved and vram_total > 0:
            est_vram_mb = estimate_node_model_vram_mb(
                node,
                target_model,
                est_prompt_tokens=est_prompt_tokens,
                bench_profiles=bench_profiles,
            )
            pending_other = sum(
                v
                for (nid, mid), v in (reserved_vram_mb or {}).items()
                if nid == node.node_id and mid != target_model
            )
            other_slots_busy = any(
                cnt > 0
                for (nid, mid), cnt in (active_model_slots or {}).items()
                if nid == node.node_id and mid != target_model
            )
            reclaimable_llm_mb = (
                sum(float(p.vram_mb) for p in t.gpu_processes if p.is_llm)
                if (not other_slots_busy and t.engine in ("llama-server", "ollama", "mlx-lm"))
                else 0.0
            )
            effective_free = max(0.0, vram_free + reclaimable_llm_mb - pending_other)
            required_free_mb = max(float(guards.min_vram_free_mb), est_vram_mb)
            if effective_free < required_free_mb:
                return f"{node.node_id}_vram_low"

    if not t.storage_mounted:
        return f"{node.node_id}_storage_unmounted"

    return None


def _request_has_images(body: dict[str, Any]) -> bool:
    """Return True when the OpenAI chat payload contains any image content parts."""
    messages = body.get("messages")
    if not isinstance(messages, list):
        return False
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if isinstance(part, dict) and part.get("type") in (
                "image_url",
                "image",
                "input_image",
            ):
                return True
    return False


def _first_non_embed_alias(aliases: dict[str, AliasConfig], default: str) -> str:
    for name, cfg in aliases.items():
        if cfg.task_kind != "embed" and name != "embed":
            return name
    return next(iter(aliases), default)


def _select_auto_alias(
    endpoint: str,
    body: dict[str, Any],
    aliases: dict[str, AliasConfig],
    heavy_char_threshold: int,
) -> str:
    if endpoint == "/v1/embeddings":
        return "embed" if "embed" in aliases else next(iter(aliases), "embed")
    if endpoint == "/infill":
        if "fim" in aliases:
            return "fim"
        if "coder" in aliases:
            return "coder"
        return _first_non_embed_alias(aliases, "fast")

    if _request_has_images(body) and "vision" in aliases:
        return "vision"

    reasoning_effort = str(body.get("reasoning_effort") or "").strip().lower()
    if reasoning_effort and reasoning_effort not in ("off", "none") and "reasoning" in aliases:
        return "reasoning"

    has_tools = bool(body.get("tools") or body.get("functions"))
    if has_tools and "coder" in aliases:
        return "coder"

    prompt_chars = estimate_prompt_chars(body)
    if (has_tools or prompt_chars >= heavy_char_threshold) and "heavy" in aliases:
        return "heavy"
    return "fast" if "fast" in aliases else _first_non_embed_alias(aliases, "heavy")


def resolve_route(
    *,
    endpoint: str,
    requested_model: str,
    body: dict[str, Any],
    nodes: dict[str, NodeStatus],
    aliases: dict[str, AliasConfig],
    control: ControlState,
    guards: GuardConfig,
    heavy_char_threshold: int = 12000,
    exclude_nodes: set[str] | None = None,
    reserved_vram_mb: dict[tuple[str, str], float] | None = None,
    active_model_slots: dict[tuple[str, str], int] | None = None,
    kv_affinity_keys: tuple[str, ...] = (),
    hot_kv_by_node: dict[str, tuple[str, str]] | None = None,
    bench_profiles: dict[tuple[str, str], Any] | None = None,
) -> tuple[RouteDecision | None, list[str]]:
    """
    Resolve target (node, model) for an incoming OpenAI/infill request.
    Works across 1..N heterogeneous nodes.
    """
    reasons: list[str] = []
    req = (requested_model or "auto").strip()
    est_prompt_tokens = max(0, estimate_prompt_chars(body) // 4)

    # 1. Explicit node-prefixed model: "<node_id>/<model>"
    if "/" in req:
        prefix, real_model = req.split("/", 1)
        if prefix in nodes:
            node = nodes[prefix]
            block = check_node_eligibility(
                node,
                real_model,
                control,
                guards,
                exclude_nodes=exclude_nodes,
                reserved_vram_mb=reserved_vram_mb,
                active_model_slots=active_model_slots,
                est_prompt_tokens=est_prompt_tokens,
                bench_profiles=bench_profiles,
            )
            if block is None:
                _, kv_hit = _kv_affinity_rank(node, real_model, kv_affinity_keys, hot_kv_by_node)
                return RouteDecision(
                    node=node,
                    target_model=real_model,
                    requested_model=req,
                    use_strata_proxy=_node_serves_strata_model(node, real_model),
                    use_mlx_proxy=_node_serves_mlx_model(node, real_model),
                    kv_affinity_hit=kv_hit,
                ), reasons
            reasons.append(f"{prefix}:{block}")
            return None, reasons

    # 2. Automatic or alias resolution
    alias_key = (
        _select_auto_alias(endpoint, body, aliases, heavy_char_threshold)
        if req in ("auto", "splitch/auto", "")
        else req
    )
    alias_cfg = aliases.get(alias_key)

    if alias_cfg is not None:
        primary_node = nodes.get(alias_cfg.primary_node)
        primary_block = check_node_eligibility(
            primary_node,
            alias_cfg.primary_model,
            control,
            guards,
            exclude_nodes=exclude_nodes,
            reserved_vram_mb=reserved_vram_mb,
            active_model_slots=active_model_slots,
            est_prompt_tokens=est_prompt_tokens,
            bench_profiles=bench_profiles,
        )
        if primary_block is None and primary_node is not None:
            is_vision_req = _request_has_images(body)
            if is_vision_req and primary_node.telemetry is not None:
                p_models = [
                    *primary_node.telemetry.models,
                    *primary_node.telemetry.strata_models,
                    *primary_node.telemetry.mlx_models,
                ]
                p_match = next((m for m in p_models if m.id == alias_cfg.primary_model), None)
                if p_match is not None and "vision" not in (p_match.verified_capabilities or ()):
                    # Prefer verified-vision fallback node if one is eligible.
                    if alias_cfg.fallback_node and alias_cfg.fallback_model:
                        fb_node = nodes.get(alias_cfg.fallback_node)
                        fb_block = check_node_eligibility(
                            fb_node,
                            alias_cfg.fallback_model,
                            control,
                            guards,
                            exclude_nodes=exclude_nodes,
                            reserved_vram_mb=reserved_vram_mb,
                            active_model_slots=active_model_slots,
                        )
                        if fb_block is None and fb_node is not None and fb_node.telemetry is not None:
                            fb_models = [
                                *fb_node.telemetry.models,
                                *fb_node.telemetry.strata_models,
                                *fb_node.telemetry.mlx_models,
                            ]
                            fb_match = next((m for m in fb_models if m.id == alias_cfg.fallback_model), None)
                            if fb_match is not None and "vision" in (fb_match.verified_capabilities or ()):
                                reasons.append(
                                    f"{alias_cfg.primary_node}:vision unverified (no paired mmproj)"
                                )
                                return (
                                    RouteDecision(
                                        node=fb_node,
                                        target_model=alias_cfg.fallback_model,
                                        requested_model=req,
                                        fallback_reason="vision unverified (no paired mmproj)",
                                        use_strata_proxy=_node_serves_strata_model(
                                            fb_node, alias_cfg.fallback_model
                                        ),
                                        use_mlx_proxy=_node_serves_mlx_model(
                                            fb_node, alias_cfg.fallback_model
                                        ),
                                    ),
                                    reasons,
                                )
                    reasons.append(
                        f"{alias_cfg.primary_node}:vision unverified (no paired mmproj)"
                    )
            p_kv_rank, p_kv_hit = _kv_affinity_rank(
                primary_node, alias_cfg.primary_model, kv_affinity_keys, hot_kv_by_node
            )
            if (
                p_kv_rank == 3
                and kv_affinity_keys
                and alias_cfg.fallback_node
                and alias_cfg.fallback_model == alias_cfg.primary_model
                and not is_vision_req
            ):
                fb_node = nodes.get(alias_cfg.fallback_node)
                fb_block = check_node_eligibility(
                    fb_node,
                    alias_cfg.fallback_model,
                    control,
                    guards,
                    exclude_nodes=exclude_nodes,
                    reserved_vram_mb=reserved_vram_mb,
                    active_model_slots=active_model_slots,
                )
                if fb_block is None and fb_node is not None and fb_node.telemetry is not None:
                    fb_loaded = any(
                        m.id == alias_cfg.fallback_model and m.status == "loaded"
                        for m in (
                            *fb_node.telemetry.models,
                            *fb_node.telemetry.strata_models,
                            *fb_node.telemetry.mlx_models,
                        )
                    )
                    fb_kv_rank, fb_kv_hit = _kv_affinity_rank(
                        fb_node, alias_cfg.fallback_model, kv_affinity_keys, hot_kv_by_node
                    )
                    if fb_loaded and fb_kv_rank < p_kv_rank:
                        return (
                            RouteDecision(
                                node=fb_node,
                                target_model=alias_cfg.fallback_model,
                                requested_model=req,
                                use_strata_proxy=_node_serves_strata_model(
                                    fb_node, alias_cfg.fallback_model
                                ),
                                use_mlx_proxy=_node_serves_mlx_model(
                                    fb_node, alias_cfg.fallback_model
                                ),
                                kv_affinity_hit=fb_kv_hit,
                            ),
                            reasons,
                        )
            return (
                RouteDecision(
                    node=primary_node,
                    target_model=alias_cfg.primary_model,
                    requested_model=req,
                    use_strata_proxy=_node_serves_strata_model(
                        primary_node, alias_cfg.primary_model
                    ),
                    use_mlx_proxy=_node_serves_mlx_model(
                        primary_node, alias_cfg.primary_model
                    ),
                    kv_affinity_hit=p_kv_hit,
                ),
                reasons,
            )
        reasons.append(f"{alias_cfg.primary_node}:{primary_block}")

        if alias_cfg.fallback_node and alias_cfg.fallback_model:
            fb_node = nodes.get(alias_cfg.fallback_node)
            fb_block = check_node_eligibility(
                fb_node,
                alias_cfg.fallback_model,
                control,
                guards,
                exclude_nodes=exclude_nodes,
                reserved_vram_mb=reserved_vram_mb,
                active_model_slots=active_model_slots,
                est_prompt_tokens=est_prompt_tokens,
                bench_profiles=bench_profiles,
            )
            if fb_block is None and fb_node is not None:
                _, fb_kv_hit = _kv_affinity_rank(
                    fb_node, alias_cfg.fallback_model, kv_affinity_keys, hot_kv_by_node
                )
                return (
                    RouteDecision(
                        node=fb_node,
                        target_model=alias_cfg.fallback_model,
                        requested_model=req,
                        fallback_reason=primary_block,
                        use_strata_proxy=_node_serves_strata_model(
                            fb_node, alias_cfg.fallback_model
                        ),
                        use_mlx_proxy=_node_serves_mlx_model(
                            fb_node, alias_cfg.fallback_model
                        ),
                        kv_affinity_hit=fb_kv_hit,
                    ),
                    reasons,
                )
            reasons.append(f"{alias_cfg.fallback_node}:{fb_block}")
        return None, reasons

    # 3. Direct model ID lookup across online nodes (prefer loaded, warm KV, lowest in_flight)
    direct_candidates: list[tuple[int, int, int, NodeStatus, bool, bool, str | None]] = []
    for node in nodes.values():
        block = check_node_eligibility(
            node,
            req,
            control,
            guards,
            exclude_nodes=exclude_nodes,
            reserved_vram_mb=reserved_vram_mb,
            active_model_slots=active_model_slots,
            est_prompt_tokens=est_prompt_tokens,
            bench_profiles=bench_profiles,
        )
        if block is not None:
            reasons.append(f"{node.node_id}:{block}")
            continue
        assert node.telemetry is not None
        known_primary = [m for m in node.telemetry.models if m.id == req]
        known_strata = [m for m in node.telemetry.strata_models if m.id == req]
        known_mlx = [m for m in node.telemetry.mlx_models if m.id == req]
        is_reserved = bool(active_model_slots and active_model_slots.get((node.node_id, req), 0) > 0)
        kv_rank, kv_hit = _kv_affinity_rank(node, req, kv_affinity_keys, hot_kv_by_node)
        if known_primary:
            loaded_rank = 0 if (known_primary[0].status == "loaded" or is_reserved) else 1
            direct_candidates.append((loaded_rank, kv_rank, node.in_flight, node, False, False, kv_hit))
        elif known_strata:
            loaded_rank = 0 if (known_strata[0].status == "loaded" or is_reserved) else 1
            direct_candidates.append((loaded_rank, kv_rank, node.in_flight, node, True, False, kv_hit))
        elif known_mlx and (node.telemetry.mlx_healthy or node.telemetry.mlx_installed):
            loaded_rank = 0 if (known_mlx[0].status == "loaded" or is_reserved) else 1
            direct_candidates.append((loaded_rank, kv_rank, node.in_flight, node, False, True, kv_hit))

    if direct_candidates:
        direct_candidates.sort(key=lambda item: (item[0], item[1], item[2]))
        chosen = direct_candidates[0][3]
        use_strata = direct_candidates[0][4]
        use_mlx = direct_candidates[0][5]
        chosen_kv_hit = direct_candidates[0][6]
        return (
            RouteDecision(
                node=chosen,
                target_model=req,
                requested_model=req,
                use_strata_proxy=use_strata,
                use_mlx_proxy=use_mlx,
                kv_affinity_hit=chosen_kv_hit,
            ),
            reasons,
        )

    # 4. Zero-config / auto fallback when no aliases are configured: pick first loaded model on eligible node
    eligible_any = [
        n
        for n in nodes.values()
        if check_node_eligibility(
            n,
            req,
            control,
            guards,
            exclude_nodes=exclude_nodes,
            reserved_vram_mb=reserved_vram_mb,
            active_model_slots=active_model_slots,
            est_prompt_tokens=est_prompt_tokens,
            bench_profiles=bench_profiles,
        )
        is None
    ]
    if eligible_any:
        eligible_any.sort(key=lambda n: n.in_flight)
        chosen = eligible_any[0]
        if req in ("auto", "splitch/auto", "") and chosen.telemetry:
            from backend.shared.model_capabilities import classify_model_kind

            raw_models = [
                *chosen.telemetry.models,
                *chosen.telemetry.strata_models,
                *chosen.telemetry.mlx_models,
            ]
            eligible_models = []
            for m in raw_models:
                low = (m.id or "").lower()
                if m.is_component or "mmproj" in low or "imatrix" in low:
                    continue
                kind, is_comp = classify_model_kind(m.id, capabilities=m.capabilities)
                if is_comp or m.model_kind in ("image-gen", "video-gen", "audio", "component") or kind in ("image-gen", "video-gen", "audio", "component"):
                    continue
                is_embed = m.model_kind == "embed" or kind == "embed" or "embed" in (m.capabilities or ())
                if endpoint == "/v1/embeddings" and not is_embed:
                    continue
                if endpoint != "/v1/embeddings" and is_embed:
                    continue
                eligible_models.append(m)
            if eligible_models:
                loaded = next((m.id for m in eligible_models if m.status == "loaded"), None)
                chosen_model = loaded or eligible_models[0].id
                return (
                    RouteDecision(
                        node=chosen,
                        target_model=chosen_model,
                        requested_model=req,
                        use_strata_proxy=_node_serves_strata_model(chosen, chosen_model),
                        use_mlx_proxy=_node_serves_mlx_model(chosen, chosen_model),
                    ),
                    reasons,
                )
        return RouteDecision(node=chosen, target_model=req, requested_model=req), reasons

    return None, reasons


def skip_reasons_to_map(reasons: list[str]) -> dict[str, str]:
    """Convert `resolve_route` skip reason strings (`node:reason`) into a `{node: reason}` map."""
    out: dict[str, str] = {}
    for idx, item in enumerate(reasons):
        if ":" in item:
            k, v = item.split(":", 1)
            out[k.strip() or f"skip_{idx}"] = v.strip()
        else:
            out[f"skip_{idx}"] = item.strip()
    return out
