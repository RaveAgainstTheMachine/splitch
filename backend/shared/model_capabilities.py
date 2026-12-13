"""Shared heuristic model capability classifier (vision, coder, reasoning, moe, embed, uncen)."""

from __future__ import annotations

import re

_VL_RE = re.compile(
    r"(?:^|[-_/\.])(?:vl|vision|multimodal|llava|pixtral|minicpm-v|internvl|qwen4|qwen3\.8|gemma-?3|llama-?3\.2-\d+b-vision|llama-?4)(?:$|[-_/\.])",
    re.IGNORECASE,
)
_CODER_RE = re.compile(
    r"(?:coder|codestral|devstral|starcoder|codegemma|codellama|opencode|swe)",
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
    if _UNCEN_RE.search(low):
        caps.append("uncen")
    return caps
