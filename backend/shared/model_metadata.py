"""Metadata-first model inspector for GGUF binary headers and HF/MLX config directories."""

from __future__ import annotations

import contextlib
import json
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO, Literal

ModelKind = Literal["llm", "embed", "image-gen", "video-gen", "audio", "component"]

_GGUF_MAGIC = b"GGUF"
_MAX_KV_SCAN = 256
_MAX_STR_BYTES = 8192
_MAX_ARRAY_DEPTH = 4

# GGUF value types
_GGUF_TYPE_UINT8 = 0
_GGUF_TYPE_INT8 = 1
_GGUF_TYPE_UINT16 = 2
_GGUF_TYPE_INT16 = 3
_GGUF_TYPE_UINT32 = 4
_GGUF_TYPE_INT32 = 5
_GGUF_TYPE_FLOAT32 = 6
_GGUF_TYPE_BOOL = 7
_GGUF_TYPE_STRING = 8
_GGUF_TYPE_ARRAY = 9
_GGUF_TYPE_UINT64 = 10
_GGUF_TYPE_INT64 = 11
_GGUF_TYPE_FLOAT64 = 12

_SCALAR_FMT: dict[int, tuple[str, int]] = {
    _GGUF_TYPE_UINT8: ("<B", 1),
    _GGUF_TYPE_INT8: ("<b", 1),
    _GGUF_TYPE_UINT16: ("<H", 2),
    _GGUF_TYPE_INT16: ("<h", 2),
    _GGUF_TYPE_UINT32: ("<I", 4),
    _GGUF_TYPE_INT32: ("<i", 4),
    _GGUF_TYPE_FLOAT32: ("<f", 4),
    _GGUF_TYPE_BOOL: ("<?", 1),
    _GGUF_TYPE_UINT64: ("<Q", 8),
    _GGUF_TYPE_INT64: ("<q", 8),
    _GGUF_TYPE_FLOAT64: ("<d", 8),
}

_GGUF_FILE_TYPE_TO_QUANT: dict[int, str] = {
    0: "F32",
    1: "F16",
    2: "Q4_0",
    3: "Q4_1",
    7: "Q8_0",
    8: "Q5_0",
    9: "Q5_1",
    10: "Q2_K",
    11: "Q3_K_S",
    12: "Q3_K_M",
    13: "Q3_K_L",
    14: "Q4_K_S",
    15: "Q4_K_M",
    16: "Q5_K_S",
    17: "Q5_K_M",
    18: "Q6_K",
    19: "IQ2_XXS",
    20: "IQ2_XS",
    21: "IQ3_XXS",
    22: "IQ1_S",
    23: "IQ4_NL",
    24: "IQ3_S",
    25: "IQ3_M",
    26: "IQ2_S",
    27: "IQ4_XS",
    30: "BF16",
}

_EMBED_ARCHS = {"bert", "nomic-bert", "jina-bert-v2", "bge", "e5", "roberta", "xlm-roberta"}
_IMAGE_GEN_ARCHS = {"flux", "sdxl", "sd3", "sd1", "sd2", "diffusion", "auraflow", "lumina"}
_VIDEO_GEN_ARCHS = {"wan", "ltx", "cogvideo", "hunyuan-video", "mochi"}
_AUDIO_ARCHS = {"whisper", "wav2vec2", "hubert", "bark", "kokoro"}
_COMPONENT_ARCHS = {"clip", "t5", "t5encoder", "umt5", "vae", "mmproj", "siglip"}
_VISION_MODEL_TYPES = {
    "qwen2_vl",
    "qwen2_5_vl",
    "qwen3_vl",
    "llava",
    "llava_next",
    "pixtral",
    "internvl_chat",
    "minicpmv",
    "mllama",
    "paligemma",
    "gemma3",
    "llama4",
    "smolvlm",
    "idefics2",
    "idefics3",
}


@dataclass
class ModelMetadata:
    model_kind: ModelKind = "llm"
    is_component: bool = False
    capabilities: list[str] = field(default_factory=list)
    params_b: float | None = None
    quant: str | None = None
    context_length: int | None = None
    architecture: str | None = None


def _read_exact(f: BinaryIO, n: int) -> bytes:
    buf = f.read(n)
    if len(buf) != n:
        raise EOFError("Unexpected EOF reading GGUF header")
    return buf


def _read_gguf_str(f: BinaryIO, *, skip_large: bool = True) -> str | None:
    (length,) = struct.unpack("<Q", _read_exact(f, 8))
    if length > 16_777_216:
        raise ValueError("Implausible GGUF string length")
    if skip_large and length > _MAX_STR_BYTES:
        f.seek(length, 1)
        return None
    raw = _read_exact(f, length)
    return raw.decode("utf-8", errors="replace")


def _skip_gguf_array(f: BinaryIO, depth: int = 0) -> None:
    if depth >= _MAX_ARRAY_DEPTH:
        raise ValueError("GGUF array nesting depth exceeded")
    elem_type, count = struct.unpack("<IQ", _read_exact(f, 12))
    if count > 4_000_000:
        raise ValueError("Implausible GGUF array length")
    if elem_type in _SCALAR_FMT:
        _, size = _SCALAR_FMT[elem_type]
        f.seek(size * count, 1)
        return
    if elem_type == _GGUF_TYPE_STRING:
        for _ in range(count):
            (slen,) = struct.unpack("<Q", _read_exact(f, 8))
            if slen > 16_777_216:
                raise ValueError("Implausible GGUF array string length")
            f.seek(slen, 1)
        return
    if elem_type == _GGUF_TYPE_ARRAY:
        for _ in range(count):
            _skip_gguf_array(f, depth + 1)
        return
    raise ValueError(f"Unknown GGUF array element type: {elem_type}")


def _read_gguf_value(f: BinaryIO, vtype: int) -> Any:
    if vtype in _SCALAR_FMT:
        fmt, size = _SCALAR_FMT[vtype]
        return struct.unpack(fmt, _read_exact(f, size))[0]
    if vtype == _GGUF_TYPE_STRING:
        return _read_gguf_str(f, skip_large=True)
    if vtype == _GGUF_TYPE_ARRAY:
        _skip_gguf_array(f)
        return None
    raise ValueError(f"Unknown GGUF value type: {vtype}")


def _parse_size_label(label: str) -> float | None:
    s = label.strip().upper().split("-", 1)[0]
    if not s:
        return None
    try:
        if s.endswith("B"):
            return float(s[:-1])
        if s.endswith("M"):
            return round(float(s[:-1]) / 1000.0, 3)
    except ValueError:
        return None
    return None


def _classify_from_arch(
    arch: str | None,
    *,
    gtype: str = "",
    has_vision: bool = False,
    is_moe: bool = False,
    is_reranker: bool = False,
) -> tuple[ModelKind, bool, list[str]]:
    a = (arch or "").strip().lower()
    gt = gtype.strip().lower()
    caps: list[str] = []

    if gt in ("mmproj", "imatrix", "adapter", "lora") or a in _COMPONENT_ARCHS:
        if has_vision or a in ("clip", "siglip", "mmproj"):
            caps.append("vision")
        return "component", True, caps

    if a in _EMBED_ARCHS and not is_reranker:
        caps.append("embed")
        return "embed", False, caps

    if a in _IMAGE_GEN_ARCHS:
        caps.append("image-gen")
        return "image-gen", False, caps

    if a in _VIDEO_GEN_ARCHS:
        caps.append("video-gen")
        return "video-gen", False, caps

    if a in _AUDIO_ARCHS:
        caps.append("audio")
        return "audio", False, caps

    if has_vision:
        caps.append("vision")
    if is_moe:
        caps.append("moe")
    return "llm", False, caps


def read_gguf_metadata(path: Path) -> ModelMetadata | None:
    """Read GGUF v2/v3 KV header metadata in <1ms without external dependencies."""
    try:
        if not path.is_file() or path.stat().st_size < 24:
            return None
        with path.open("rb") as f:
            magic = _read_exact(f, 4)
            if magic != _GGUF_MAGIC:
                return None
            (version,) = struct.unpack("<I", _read_exact(f, 4))
            if version not in (2, 3):
                return None
            _tensor_count, kv_count = struct.unpack("<QQ", _read_exact(f, 16))
            kv: dict[str, Any] = {}
            limit = min(kv_count, _MAX_KV_SCAN)
            for _ in range(limit):
                key = _read_gguf_str(f, skip_large=True)
                (vtype,) = struct.unpack("<I", _read_exact(f, 4))
                val = _read_gguf_value(f, vtype)
                if (
                    key is not None
                    and val is not None
                    and (
                        key.startswith("general.")
                        or key.endswith((".expert_count", ".context_length", ".has_vision_encoder"))
                        or key == "clip.vision.image_size"
                    )
                ):
                    kv[key] = val
    except (OSError, EOFError, ValueError, struct.error):
        return None

    arch = str(kv.get("general.architecture") or "").strip().lower()
    gtype = str(kv.get("general.type") or "").strip().lower()
    gname = str(kv.get("general.name") or "").strip().lower()
    is_reranker = "rerank" in gname

    expert_count = 0
    ctx_len: int | None = None
    has_vision = bool(kv.get("clip.has_vision_encoder") or kv.get("clip.vision.image_size"))
    for k, v in kv.items():
        if k.endswith(".expert_count") and isinstance(v, int):
            expert_count = max(expert_count, v)
        elif k.endswith(".context_length") and isinstance(v, int) and v > 0:
            ctx_len = v

    params_b: float | None = None
    if isinstance(kv.get("general.parameter_count"), int) and kv["general.parameter_count"] > 0:
        params_b = round(kv["general.parameter_count"] / 1e9, 3)
    elif isinstance(kv.get("general.size_label"), str):
        params_b = _parse_size_label(kv["general.size_label"])

    quant: str | None = None
    ftype = kv.get("general.file_type")
    if isinstance(ftype, int):
        quant = _GGUF_FILE_TYPE_TO_QUANT.get(ftype)

    kind, is_comp, caps = _classify_from_arch(
        arch,
        gtype=gtype,
        has_vision=has_vision,
        is_moe=expert_count > 1,
        is_reranker=is_reranker,
    )
    return ModelMetadata(
        model_kind=kind,
        is_component=is_comp,
        capabilities=caps,
        params_b=params_b,
        quant=quant,
        context_length=ctx_len,
        architecture=arch or None,
    )


def read_dir_metadata(entry: Path) -> ModelMetadata | None:
    """Read metadata from a HF/MLX/Diffusers directory (`config.json` / `model_index.json`)."""
    if not entry.is_dir():
        return None

    model_index = entry / "model_index.json"
    if model_index.is_file():
        with contextlib.suppress(OSError, ValueError):
            data = json.loads(model_index.read_text(encoding="utf-8"))
            cls_name = str(data.get("_class_name") or "").lower()
            is_video = any(tok in cls_name for tok in ("video", "wan", "ltx", "cogvideo", "mochi"))
            kind: ModelKind = "video-gen" if is_video else "image-gen"
            return ModelMetadata(
                model_kind=kind,
                is_component=False,
                capabilities=[kind],
                architecture=cls_name or None,
            )

    cfg_path = entry / "config.json"
    if not cfg_path.is_file():
        return None
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(cfg, dict):
        return None

    def _safe_int(val: Any) -> int:
        return int(val) if isinstance(val, (int, float)) and not isinstance(val, bool) else 0

    mtype = str(cfg.get("model_type") or "").strip().lower()
    archs = [str(a).lower() for a in (cfg.get("architectures") or []) if isinstance(a, str)]
    has_vision = (
        bool(cfg.get("vision_config"))
        or bool(cfg.get("visual"))
        or mtype in _VISION_MODEL_TYPES
        or (entry / "preprocessor_config.json").is_file()
        or (entry / "video_preprocessor_config.json").is_file()
    )
    num_experts = max(
        _safe_int(cfg.get("num_local_experts")),
        _safe_int(cfg.get("n_routed_experts")),
        _safe_int(cfg.get("num_experts")),
    )
    ctx_len = cfg.get("max_position_embeddings")
    if not isinstance(ctx_len, int) or ctx_len <= 0:
        ctx_len = None

    quant: str | None = None
    qcfg = cfg.get("quantization") or cfg.get("quantization_config")
    if isinstance(qcfg, dict) and isinstance(qcfg.get("bits"), int):
        quant = f"{qcfg['bits']}bit"

    is_reranker = any("sequenceclassification" in a for a in archs)
    kind, is_comp, caps = _classify_from_arch(
        mtype,
        has_vision=has_vision,
        is_moe=num_experts > 1,
        is_reranker=is_reranker,
    )
    return ModelMetadata(
        model_kind=kind,
        is_component=is_comp,
        capabilities=caps,
        quant=quant,
        context_length=ctx_len,
        architecture=mtype or (archs[0] if archs else None),
    )
