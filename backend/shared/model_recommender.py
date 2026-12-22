"""
Hardware-aware Model & GGUF Quant Recommender for Splitch nodes.

Evaluates each node's real VRAM, unified RAM, GPU vendor, and backend (`cuda`, `rocm`, `metal`,
`vulkan`, `sycl`, `cpu`) to recommend optimal models and quantizations per role (`fast`, `coder`,
`heavy`, `vision`, `embed`).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, Field

from backend.shared.models import NodeStatus

FitTier = Literal["full_gpu", "unified_memory", "partial_offload", "cpu_only", "too_large"]

_QUANT_BPW: dict[str, float] = {
    "Q8_0": 8.5,
    "MLX-8bit": 8.5,
    "Q6_K": 6.6,
    "Q5_K_M": 5.65,
    "Q4_K_M": 4.65,
    "MLX-4bit": 4.5,
    "IQ4_XS": 4.25,
    "Q3_K_M": 3.6,
}


class ModelRecommendationItem(BaseModel):
    role: Literal["fast", "coder", "heavy", "vision", "embed"]
    name: str
    family: str
    hf_repo: str
    params_b: float
    recommended_quant: str
    est_vram_gb: float
    fit_tier: FitTier
    reason: str
    installed: bool = False


class NodeModelRecommendations(BaseModel):
    node_id: str
    display_name: str
    backend: str
    vram_total_gb: float
    ram_total_gb: float
    is_unified: bool = False
    recommendations: list[ModelRecommendationItem] = Field(default_factory=list)


@dataclass(frozen=True)
class _CatalogEntry:
    role: Literal["fast", "coder", "heavy", "vision", "embed"]
    name: str
    family: str
    hf_repo: str
    mlx_repo: str
    params_b: float
    match_tokens: tuple[str, ...]


_CURATED_CATALOG: tuple[_CatalogEntry, ...] = (
    # Fast / Everyday
    _CatalogEntry("fast", "Qwen3-8B", "qwen", "Qwen/Qwen3-8B-GGUF", "mlx-community/Qwen3-8B-4bit", 8.0, ("qwen3-8b", "qwen3_8b", "qwen3.5-9b")),
    _CatalogEntry("fast", "Gemma-3-4B-IT", "gemma", "bartowski/google_gemma-3-4b-it-GGUF", "mlx-community/gemma-3-4b-it-4bit", 4.0, ("gemma-3-4b", "gemma3-4b")),
    _CatalogEntry("fast", "Qwen3-4B", "qwen", "Qwen/Qwen3-4B-GGUF", "mlx-community/Qwen3-4B-4bit", 4.0, ("qwen3-4b",)),
    # Coder / Agent
    _CatalogEntry("coder", "Qwen3-Coder-30B-A3B", "qwen", "unsloth/Qwen3-Coder-30B-A3B-Instruct-GGUF", "mlx-community/Qwen3-Coder-30B-A3B-Instruct-4bit", 30.0, ("qwen3-coder-30b", "qwen3-30b")),
    _CatalogEntry("coder", "Qwen2.5-Coder-14B", "qwen", "Qwen/Qwen2.5-Coder-14B-Instruct-GGUF", "mlx-community/Qwen2.5-Coder-14B-Instruct-4bit", 14.0, ("qwen2.5-coder-14b",)),
    _CatalogEntry("coder", "Qwen2.5-Coder-7B", "qwen", "Qwen/Qwen2.5-Coder-7B-Instruct-GGUF", "mlx-community/Qwen2.5-Coder-7B-Instruct-4bit", 7.0, ("qwen2.5-coder-7b",)),
    # Heavy / Reasoning
    _CatalogEntry("heavy", "Qwen3-32B", "qwen", "Qwen/Qwen3-32B-GGUF", "mlx-community/Qwen3-32B-4bit", 32.0, ("qwen3-32b", "qwen3.5-27b")),
    _CatalogEntry("heavy", "DeepSeek-R1-Distill-Qwen-14B", "deepseek", "bartowski/DeepSeek-R1-Distill-Qwen-14B-GGUF", "mlx-community/DeepSeek-R1-Distill-Qwen-14B-4bit", 14.0, ("deepseek-r1-distill-qwen-14b",)),
    _CatalogEntry("heavy", "Llama-3.1-8B-Instruct", "llama", "bartowski/Meta-Llama-3.1-8B-Instruct-GGUF", "mlx-community/Meta-Llama-3.1-8B-Instruct-4bit", 8.0, ("llama-3.1-8b", "llama-3.2")),
    # Vision
    _CatalogEntry("vision", "Gemma-3-12B-IT (Vision)", "gemma", "bartowski/google_gemma-3-12b-it-GGUF", "mlx-community/gemma-3-12b-it-4bit", 12.0, ("gemma-3-12b", "gemma3-12b")),
    _CatalogEntry("vision", "Qwen2.5-VL-7B-Instruct", "qwen", "ggml-org/Qwen2.5-VL-7B-Instruct-GGUF", "mlx-community/Qwen2.5-VL-7B-Instruct-4bit", 7.0, ("qwen2.5-vl-7b", "qwen3-vl")),
    # Embeddings
    _CatalogEntry("embed", "Nomic-Embed-Text-v1.5", "other", "nomic-ai/nomic-embed-text-v1.5-GGUF", "nomic-ai/nomic-embed-text-v1.5-GGUF", 0.14, ("nomic-embed",)),
)


def estimate_gguf_fit(
    *,
    vram_mb: float,
    ram_mb: float,
    is_unified: bool,
    params_b: float,
    quant: str,
) -> tuple[FitTier, float]:
    """Return `(fit_tier, est_vram_gb)` for a `(params_b, quant)` model on given hardware."""
    bpw = _QUANT_BPW.get(quant, 4.65)
    # Weights + ~15% KV cache & runtime buffer
    est_mb = (params_b * bpw / 8.0) * 1024.0 * 1.15
    est_gb = round(est_mb / 1024.0, 2)

    if is_unified:
        if est_mb <= vram_mb * 0.85:
            return "unified_memory", est_gb
        if est_mb <= ram_mb * 0.75:
            return "cpu_only", est_gb
        return "too_large", est_gb

    if vram_mb > 0 and est_mb <= vram_mb * 0.90:
        return "full_gpu", est_gb
    if vram_mb >= 4096.0 and est_mb <= (vram_mb * 0.85 + ram_mb * 0.60):
        return "partial_offload", est_gb
    if est_mb <= ram_mb * 0.70:
        return "cpu_only", est_gb
    return "too_large", est_gb


def _pick_best_quant(
    *,
    vram_mb: float,
    ram_mb: float,
    is_unified: bool,
    prefer_mlx: bool,
    params_b: float,
) -> tuple[str, FitTier, float]:
    quants = ("MLX-8bit", "MLX-4bit") if prefer_mlx else ("Q8_0", "Q6_K", "Q5_K_M", "Q4_K_M", "IQ4_XS")
    best: tuple[str, FitTier, float] | None = None
    rank_order = {"full_gpu": 0, "unified_memory": 0, "partial_offload": 1, "cpu_only": 2, "too_large": 3}
    for q in quants:
        tier, est_gb = estimate_gguf_fit(
            vram_mb=vram_mb,
            ram_mb=ram_mb,
            is_unified=is_unified,
            params_b=params_b,
            quant=q,
        )
        if tier in ("full_gpu", "unified_memory"):
            return q, tier, est_gb
        if best is None or rank_order[tier] < rank_order[best[1]]:
            best = (q, tier, est_gb)
    assert best is not None
    return best


def recommend_models_for_node(node: NodeStatus) -> NodeModelRecommendations:
    """Compute hardware-matched model & quant recommendations per role for `node`."""
    t = node.telemetry
    if t is None:
        return NodeModelRecommendations(
            node_id=node.node_id,
            display_name=node.display_name,
            backend="cpu",
            vram_total_gb=0.0,
            ram_total_gb=0.0,
        )

    vram_mb = float(t.vram_total_mb or 0.0)
    ram_mb = float(t.ram_total_mb or 0.0)
    is_unified = bool(any(g.is_unified for g in (t.gpus or ()))) or t.recommended_backend == "metal"
    backend = str(t.recommended_backend or "cpu")
    prefer_mlx = backend == "metal" and bool(t.mlx_installed or t.mlx_healthy)

    installed_ids = {
        m.id.lower()
        for m in (*t.models, *t.strata_models, *t.mlx_models)
        if m.id
    }

    recs: list[ModelRecommendationItem] = []
    for role in ("fast", "coder", "heavy", "vision", "embed"):
        role_entries = [e for e in _CURATED_CATALOG if e.role == role]
        chosen_item: ModelRecommendationItem | None = None
        for entry in role_entries:
            use_mlx_for_entry = prefer_mlx and role != "embed" and entry.mlx_repo.startswith("mlx-community/")
            quant, tier, est_gb = _pick_best_quant(
                vram_mb=vram_mb,
                ram_mb=ram_mb,
                is_unified=is_unified,
                prefer_mlx=use_mlx_for_entry,
                params_b=entry.params_b,
            )
            if tier == "too_large":
                continue
            if tier == "cpu_only" and vram_mb >= 6144.0 and role != "embed":
                continue
            is_inst = any(
                any(tok in mid for tok in entry.match_tokens) for mid in installed_ids
            )
            reason = (
                f"Fits fully in {round(vram_mb / 1024.0, 1)} GB {'unified RAM' if is_unified else 'VRAM'} ({backend})"
                if tier in ("full_gpu", "unified_memory")
                else f"Fits via {tier.replace('_', ' ')} ({est_gb} GB est.)"
            )
            chosen_item = ModelRecommendationItem(
                role=entry.role,
                name=entry.name,
                family=entry.family,
                hf_repo=entry.mlx_repo if use_mlx_for_entry else entry.hf_repo,
                params_b=entry.params_b,
                recommended_quant=quant,
                est_vram_gb=est_gb,
                fit_tier=tier,
                reason=reason,
                installed=is_inst,
            )
            break
        if chosen_item is not None:
            recs.append(chosen_item)

    return NodeModelRecommendations(
        node_id=node.node_id,
        display_name=node.display_name,
        backend=backend,
        vram_total_gb=round(vram_mb / 1024.0, 1),
        ram_total_gb=round(ram_mb / 1024.0, 1),
        is_unified=is_unified,
        recommendations=recs,
    )
