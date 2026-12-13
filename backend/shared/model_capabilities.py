"""Shared heuristic model capability classifier (vision, coder, reasoning, moe, embed, image-gen, uncen)."""

from __future__ import annotations

import re

_VL_RE = re.compile(
    r"(?:^|[-_/\.])(?:vl|vision|multimodal|llava|pixtral|minicpm-v|internvl|qwen4|qwen3\.8|gemma-?3|llama-?3\.2-\d+b-vision|llama-?4)(?:$|[-_/\.])",
    re.IGNORECASE,
)
_CODER_RE = re.compile(
    r"(?:^|[-_/\.])(?:coder|codestral|devstral|starcoder|codegemma|codellama|opencode|swe)",
    re.IGNORECASE,
)
_REASONING_RE = re.compile(
    r"(?:^|[-_/\.])(?:r1|qwq|thinking|reasoning|think|o1|o3)(?:$|[-_/\.])",
    re.IGNORECASE,
)
_MOE_RE = re.compile(
    r"(?:^|[-_/\.])(?:a\d+b|moe|mixtral|\d+x\d+b|flash-next)(?:$|[-_/\.])",
    re.IGNORECASE,
)
_EMBED_RE = re.compile(
    r"(?:embed|bge-|e5-|nomic-embed|gte-)",
    re.IGNORECASE,
)
_IMAGE_GEN_RE = re.compile(
    r"(?:^|[-_/\.])(?:flux\d*|z-image|sdxl|sd-?3(?:\.\d)?|stable-diffusion|qwen-image|hidream|chroma|kolors|pixart|auraflow|omnigen|t5-v1_1-xxl-encoder)(?:$|[-_/\.])",
    re.IGNORECASE,
)
_UNCEN_RE = re.compile(
    r"(?:uncen|abliterat|heretic)",
    re.IGNORECASE,
)


def is_mmproj_filename(name: str) -> bool:
    """Return True when a GGUF filename is a multimodal vision projector sidecar."""
    low = name.strip().lower()
    return low.startswith("mmproj") or "-mmproj" in low or "_mmproj" in low


def infer_model_capabilities(
    name: str,
    *,
    has_mmproj: bool = False,
    extra_tags: list[str] | None = None,
) -> list[str]:
    """Infer normalized capability badges for a model name/repo/filename."""
    low = (name or "").strip().lower()
    tags_low = {t.strip().lower() for t in (extra_tags or []) if t.strip()}
    caps: list[str] = []

    if (
        has_mmproj
        or "vision" in tags_low
        or "multimodal" in tags_low
        or "image-text-to-text" in tags_low
        or _VL_RE.search(low)
    ):
        caps.append("vision")
    if "coder" in tags_low or "coding" in tags_low or _CODER_RE.search(low):
        caps.append("coder")
    if "reasoning" in tags_low or "thinking" in tags_low or _REASONING_RE.search(low):
        caps.append("reasoning")
    if "moe" in tags_low or _MOE_RE.search(low):
        caps.append("moe")
    if "embed" in tags_low or "feature-extraction" in tags_low or _EMBED_RE.search(low):
        caps.append("embed")
    if (
        "image-gen" in tags_low
        or "text-to-image" in tags_low
        or _IMAGE_GEN_RE.search(low)
    ):
        caps.append("image-gen")
    if _UNCEN_RE.search(low):
        caps.append("uncen")
    return caps


_MOE_TOTAL_ACTIVE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*b[-_ ]a(\d+(?:\.\d+)?)\s*b", re.IGNORECASE)
_MOE_MUL_RE = re.compile(r"(\d+)\s*x\s*(\d+(?:\.\d+)?)\s*b", re.IGNORECASE)
_PARAM_B_RE = re.compile(r"(?:^|[-_/:.\s])(\d+(?:\.\d+)?)\s*b(?:$|[-_/:.\s])", re.IGNORECASE)

_QUANT_SCORES: list[tuple[re.Pattern[str], float]] = [
    (re.compile(r"(?:^|[-_.])(?:fp16|bf16|f16)(?:$|[-_.])", re.IGNORECASE), 1.0),
    (re.compile(r"(?:^|[-_.])(?:q8_0|q8|8bit)(?:$|[-_.])", re.IGNORECASE), 0.95),
    (re.compile(r"(?:^|[-_.])(?:q6_k(?:_xl)?|6bit)(?:$|[-_.])", re.IGNORECASE), 0.88),
    (re.compile(r"(?:^|[-_.])(?:q5_k_[msl]|q5_0|5bit)(?:$|[-_.])", re.IGNORECASE), 0.82),
    (re.compile(r"(?:^|[-_.])(?:q4_k_[msl]|iq4_xs|q4_0|4bit)(?:$|[-_.])", re.IGNORECASE), 0.75),
    (re.compile(r"(?:^|[-_.])(?:q3_k_[msl]|3bit)(?:$|[-_.])", re.IGNORECASE), 0.55),
    (re.compile(r"(?:^|[-_.])(?:q2_k|iq2_xs|2bit)(?:$|[-_.])", re.IGNORECASE), 0.35),
]


def parse_param_billions(name: str) -> float | None:
    """Extract approximate parameter count in billions from a model ID or filename."""
    s = (name or "").strip()
    if not s:
        return None
    m = _MOE_TOTAL_ACTIVE_RE.search(s)
    if m:
        return float(m.group(1))
    m = _MOE_MUL_RE.search(s)
    if m:
        return float(m.group(1)) * float(m.group(2))
    m = _PARAM_B_RE.search(s)
    if m:
        val = float(m.group(1))
        if 0.1 <= val <= 1000.0:
            return val
    return None


def parse_quant_score(name: str) -> float:
    """Return a normalized quantization quality score in [0.35, 1.0]."""
    s = (name or "").strip()
    for pat, score in _QUANT_SCORES:
        if pat.search(s):
            return score
    return 0.72
