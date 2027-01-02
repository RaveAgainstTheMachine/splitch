"""
Unified Long-Context (8k-1M), KV Compression & Anti-Cheat Benchmark Engine.

Works across any Splitch cluster node and engine (`llama-server`, `mlx-lm`, `ollama`, `strata`):
  1. Injects a fresh cryptographic `run_nonce` at token #1 to defeat silent RAM prefix reuse.
  2. Generates non-repeating seeded haystacks with 3 randomized depth needles (10%, 50%, 90%)
     plus an unloaded no-KV negative control.
  3. Verifies exact engine tokenizer count (`usage.prompt_tokens`) and flags silent truncation.
  4. On KV-paging-capable nodes (`llama-server`), saves `.kv` to NVMe, explicitly unloads the
     model to prove VRAM eviction (recording `vram_peak_mb -> vram_floor_mb`), reloads clean,
     restores with optional Linux `POSIX_FADV_DONTNEED` (`cold_disk`), and measures true
     wall-clock speedup (`cold_ttft_ms / (kv_restore_ms + warm_ttft_ms)`).
  5. Synthesizes empirical `KvBenchProfileSummary` rows for Splitch routing & auto-aliases.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import random
import secrets
import time
import uuid
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx

from backend.shared.models.telemetry import (
    EngineRuntimeConfig,
    KvBenchProfileSummary,
    KvBenchReport,
    KvBenchRequest,
    KvBenchRungResult,
    KvNeedleCheck,
    KvRecipeSpec,
    KvVramSample,
)

_NEEDLE_PREFIXES = ("ALPHA", "DELTA", "OMEGA", "SIGMA", "KAPPA")
_DEFAULT_DEPTHS = (10, 50, 90)
_OOM_MARKERS = (
    "out of memory",
    "cuda error",
    "cuda_error_out_of_memory",
    "failed to allocate",
    "hip out of memory",
    "metal out of memory",
    "vk::outofdevicememoryerror",
    "cannot allocate",
    "oom",
)
_CTX_LIMIT_MARKERS = (
    "exceed_context_size",
    "maximum context length",
    "prompt is too long",
    "exceeds the available context size",
    "n_ctx",
)
_NOUNS = (
    "scheduler",
    "allocator",
    "router",
    "pipeline",
    "gateway",
    "telemetry",
    "snapshot",
    "watchdog",
    "broker",
    "compactor",
    "ingress",
    "manifest",
    "indexer",
    "sandbox",
    "balancer",
    "verifier",
)
_REGIONS = ("rack-a", "rack-b", "rack-c", "rack-d", "zone-west", "zone-east", "lab-01", "lab-02")


def build_niah_haystack(
    target_tokens: int,
    run_nonce: str,
    seed: int = 0,
    *,
    needles_per_rung: int = 3,
    chars_per_token: float = 4.0,
) -> tuple[str, list[tuple[int, str]]]:
    """Build a non-repeating seeded haystack with `run_nonce` at token #1 and depth needles."""
    rng = random.Random(seed)
    n_needles = max(1, min(5, int(needles_per_rung)))
    if n_needles == 3:
        depths = list(_DEFAULT_DEPTHS)
    elif n_needles == 1:
        depths = [50]
    else:
        step = 80 // max(1, n_needles - 1)
        depths = [10 + i * step for i in range(n_needles)]

    needles: list[tuple[int, str]] = []
    used_codes: set[str] = set()
    for idx, depth in enumerate(depths):
        prefix = _NEEDLE_PREFIXES[idx % len(_NEEDLE_PREFIXES)]
        while True:
            code = f"{prefix}-{rng.randint(1000, 9999)}"
            if code not in used_codes:
                used_codes.add(code)
                break
        needles.append((depth, code))

    header = (
        f"[RUN_NONCE={run_nonce}]\n"
        "You are auditing a cluster telemetry archive. Memorize every AUDIT_CODE entry verbatim.\n\n"
    )
    footer = "\nEnd of archive. Reply with OK in one word."
    budget_chars = max(256, int(target_tokens * max(1.5, chars_per_token)) - len(header) - len(footer))

    _ADJS = (
        "primary", "secondary", "regional", "distributed", "cached", "buffered",
        "scheduled", "verified", "isolated", "balanced", "adaptive", "persistent",
        "standby", "active", "compact", "indexed", "streaming", "parallel",
    )
    _ACTIONS = (
        "checkpoint rotation", "memory compaction", "queue rebalancing",
        "thermal inspection", "socket verification", "context archival",
        "tensor alignment", "prefix validation", "cache warming",
        "snapshot indexing", "stream recovery", "scheduler handoff",
    )
    lines: list[str] = []
    total_chars = 0
    seq = 0
    while total_chars < budget_chars:
        adj = _ADJS[rng.randrange(len(_ADJS))]
        noun = _NOUNS[rng.randrange(len(_NOUNS))]
        region = _REGIONS[rng.randrange(len(_REGIONS))]
        action = _ACTIONS[rng.randrange(len(_ACTIONS))]
        word_tag = _ADJS[(seq + rng.randrange(len(_ADJS))) % len(_ADJS)]
        slot_idx = rng.randint(0, 7)
        ln = (
            f"Entry {seq} in {region}: {adj} {noun} ran {word_tag} {action} "
            f"on slot {slot_idx} with steady load and nominal heat.\n"
        )
        lines.append(ln)
        total_chars += len(ln)
        seq += 1

    # Insert needles at requested fractional line depths (descending so indices stay exact).
    if not lines:
        lines.append("seq=000000 region=lab-01 comp=router hash=000000000000 lat_ms=10 mem_mb=1024\n")
    for depth, code in sorted(needles, key=lambda x: x[0], reverse=True):
        pos = max(0, min(len(lines) - 1, round((depth / 100.0) * len(lines))))
        lines.insert(pos, f"CRITICAL AUDIT_CODE (depth={depth}%): {code}\n")

    return header + "".join(lines) + footer, needles


def default_compression_recipes(engine: str) -> list[KvRecipeSpec]:
    """Return the built-in KV Compression Shootout recipe ladder for an engine."""
    if engine == "mlx-lm":
        return [
            KvRecipeSpec(label="mlx-fp16", mlx_kv_bits=0),
            KvRecipeSpec(label="mlx-8bit", mlx_kv_bits=8),
            KvRecipeSpec(label="mlx-4bit", mlx_kv_bits=4),
        ]
    return [
        KvRecipeSpec(label="f16/f16", cache_type_k="f16", cache_type_v="f16", kv_offload="vram"),
        KvRecipeSpec(label="q8_0/q8_0", cache_type_k="q8_0", cache_type_v="q8_0", kv_offload="vram"),
        KvRecipeSpec(label="q8_0/iq4_nl", cache_type_k="q8_0", cache_type_v="iq4_nl", kv_offload="vram"),
        KvRecipeSpec(label="iq4_nl/iq4_nl", cache_type_k="iq4_nl", cache_type_v="iq4_nl", kv_offload="vram"),
        KvRecipeSpec(label="iq4_nl+ram-kv", cache_type_k="iq4_nl", cache_type_v="iq4_nl", kv_offload="ram"),
    ]


def _classify_error_status(status_code: int, body_text: str) -> str:
    low = (body_text or "").lower()
    if any(m in low for m in _OOM_MARKERS):
        return "oom"
    if status_code == 400 and any(m in low for m in _CTX_LIMIT_MARKERS):
        return "skipped_ctx_limit"
    if status_code in (500, 503) and ("alloc" in low or "memory" in low or "oom" in low):
        return "oom"
    if status_code == 500:
        return "oom"
    return "error"


def synthesize_profiles(
    rungs: list[KvBenchRungResult],
) -> tuple[list[KvBenchProfileSummary], str]:
    """Aggregate per-rung results into empirical per-(node, engine, model, recipe) profiles."""
    grouped: dict[tuple[str, str, str, str], list[KvBenchRungResult]] = {}
    for r in rungs:
        grouped.setdefault((r.node_id, r.engine, r.model, r.recipe_label), []).append(r)

    now = time.time()
    profiles: list[KvBenchProfileSummary] = []
    for (node_id, engine, model, recipe), items in grouped.items():
        items_sorted = sorted(items, key=lambda x: x.target_ctx)
        max_fit_ctx = 0
        spill_ctx: int | None = None
        oom_ctx: int | None = None
        break_even_ctx: int | None = None
        kv_rates: list[float] = []
        pp_vals: list[float] = []
        tg_vals: list[float] = []
        vram_peaks: list[float] = []
        recall_hits = 0
        recall_total = 0

        for it in items_sorted:
            if it.vram_peak_mb > 0:
                vram_peaks.append(it.vram_peak_mb)
            if it.pp_tok_s and it.pp_tok_s > 0:
                pp_vals.append(it.pp_tok_s)
            if it.tg_tok_s and it.tg_tok_s > 0:
                tg_vals.append(it.tg_tok_s)
            if it.needles_total > 0:
                recall_hits += it.needles_passed
                recall_total += it.needles_total
            if it.kv_blob_bytes > 0 and it.exact_prompt_tokens > 0:
                mb_per_1k = (it.kv_blob_bytes / (1024.0**2)) / (it.exact_prompt_tokens / 1000.0)
                kv_rates.append(mb_per_1k)

            if it.status == "oom" and oom_ctx is None:
                oom_ctx = it.target_ctx
            elif it.status == "spill" and spill_ctx is None:
                spill_ctx = it.target_ctx
            elif it.status == "ok":
                rec_ok = it.needles_total == 0 or (it.needles_passed / it.needles_total) >= 0.9
                if rec_ok:
                    max_fit_ctx = max(max_fit_ctx, it.target_ctx)
                if (
                    break_even_ctx is None
                    and it.speedup_x is not None
                    and it.speedup_x > 1.15
                    and rec_ok
                ):
                    break_even_ctx = it.target_ctx

        recall_pct = round((recall_hits / recall_total) * 100.0, 1) if recall_total > 0 else 0.0
        profiles.append(
            KvBenchProfileSummary(
                node_id=node_id,
                engine=engine,
                model=model,
                recipe_label=recipe,
                max_fit_ctx=max_fit_ctx,
                spill_ctx=spill_ctx,
                oom_ctx=oom_ctx,
                kv_mb_per_1k_tokens=round(sum(kv_rates) / len(kv_rates), 2) if kv_rates else 0.0,
                break_even_ctx=break_even_ctx,
                pp_tok_s=round(sum(pp_vals) / len(pp_vals), 1) if pp_vals else 0.0,
                tg_tok_s=round(sum(tg_vals) / len(tg_vals), 1) if tg_vals else 0.0,
                peak_vram_mb=round(max(vram_peaks), 1) if vram_peaks else 0.0,
                recall_pct=recall_pct,
                updated_at=now,
            )
        )

    recommended = ""
    passing = [p for p in profiles if p.max_fit_ctx > 0 and p.recall_pct >= 90.0]
    if passing:
        winner = max(passing, key=lambda p: (p.max_fit_ctx, p.tg_tok_s, p.pp_tok_s))
        recommended = f"{winner.model} ({winner.recipe_label})" if winner.recipe_label else winner.model
    elif profiles:
        winner = max(profiles, key=lambda p: (p.max_fit_ctx, p.recall_pct, p.tg_tok_s))
        recommended = f"{winner.model} ({winner.recipe_label})" if winner.recipe_label else winner.model

    return profiles, recommended


async def _stream_completion(
    client: httpx.AsyncClient,
    base_url: str,
    headers: dict[str, str],
    model: str,
    messages: list[dict[str, str]],
    *,
    max_tokens: int = 64,
    slot_id: int | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": 0.0,
        "stream": True,
        "stream_options": {"include_usage": True},
        "chat_template_kwargs": {"enable_thinking": False},
    }
    if slot_id is not None:
        payload["id_slot"] = slot_id
        payload["cache_prompt"] = True

    t0 = time.perf_counter()
    ttft_ms: float | None = None
    content_parts: list[str] = []
    prompt_tokens = 0
    completion_tokens = 0
    chunk_tokens = 0
    timings_pp_s: float | None = None
    timings_tg_s: float | None = None

    try:
        async with client.stream(
            "POST",
            f"{base_url.rstrip('/')}/v1/chat/completions",
            json=payload,
            headers=headers,
        ) as resp:
            if resp.status_code >= 400:
                err_body = (await resp.aread()).decode("utf-8", errors="replace")[:400]
                return {
                    "ok": False,
                    "status_code": resp.status_code,
                    "error": err_body,
                    "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                }
            async for raw_line in resp.aiter_lines():
                line = raw_line.strip()
                if not line or not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    chunk = json.loads(data)
                except ValueError:
                    continue
                usage = chunk.get("usage")
                if isinstance(usage, dict):
                    if isinstance(usage.get("prompt_tokens"), int) and usage["prompt_tokens"] > 0:
                        prompt_tokens = int(usage["prompt_tokens"])
                    if isinstance(usage.get("completion_tokens"), int) and usage["completion_tokens"] > 0:
                        completion_tokens = int(usage["completion_tokens"])
                timings = chunk.get("timings")
                if isinstance(timings, dict):
                    if isinstance(timings.get("prompt_per_second"), (int, float)) and timings["prompt_per_second"] > 0:
                        timings_pp_s = float(timings["prompt_per_second"])
                    if isinstance(timings.get("predicted_per_second"), (int, float)) and timings["predicted_per_second"] > 0:
                        timings_tg_s = float(timings["predicted_per_second"])
                choices = chunk.get("choices") or []
                if choices and isinstance(choices[0], dict):
                    delta = choices[0].get("delta") or {}
                    piece = delta.get("content") or delta.get("reasoning_content") or ""
                    if piece:
                        if ttft_ms is None:
                            ttft_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                        content_parts.append(str(piece))
                        chunk_tokens += 1
    except httpx.HTTPError as exc:
        return {
            "ok": False,
            "status_code": 502,
            "error": str(exc)[:300],
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        }

    dur_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    if ttft_ms is None:
        ttft_ms = dur_ms
    final_comp = completion_tokens if completion_tokens > 0 else max(1, chunk_tokens)
    return {
        "ok": True,
        "status_code": 200,
        "text": "".join(content_parts),
        "ttft_ms": ttft_ms,
        "duration_ms": dur_ms,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": final_comp,
        "timings_pp_s": timings_pp_s,
        "timings_tg_s": timings_tg_s,
    }


def _evaluate_needles(reply_text: str, needles: list[tuple[int, str]]) -> list[KvNeedleCheck]:
    upper = (reply_text or "").upper()
    return [
        KvNeedleCheck(depth_pct=depth, expected=code, matched=code.upper() in upper)
        for depth, code in needles
    ]


async def run_kv_bench_stream(
    req: KvBenchRequest,
    *,
    router_url: str,
    client: httpx.AsyncClient,
    headers: dict[str, str],
    node_info_getter: Callable[[str], dict[str, Any]],
    cancel_event: asyncio.Event | None = None,
    splitch_version: str = "",
) -> AsyncIterator[dict[str, Any]]:
    """
    Execute the Long-Context & KV benchmark sweep and yield typed SSE event dicts.
    Terminates with a `done` event containing the full `KvBenchReport`.
    """
    run_id = f"kvb_{uuid.uuid4().hex[:10]}"
    run_nonce = secrets.token_hex(6)
    run_t0 = time.perf_counter()
    base = router_url.rstrip("/")
    info = node_info_getter(req.node_id)
    engine = str(info.get("engine") or "llama-server")
    engine_build = str(info.get("engine_build") or "")
    gpu_name = str(info.get("gpu_name") or "")
    node_ctx_len = int(info.get("context_length") or 0)
    kv_supported = engine == "llama-server"

    models = [m.strip() for m in req.models if m.strip()]
    if not models:
        avail = info.get("models") or []
        models = [str(avail[0])] if avail else ["auto"]

    if req.kv_recipes:
        recipes = list(req.kv_recipes)
    elif req.preset == "compression-shootout":
        recipes = default_compression_recipes(engine)
    else:
        recipes = [KvRecipeSpec(label=info.get("current_recipe") or "current")]

    contexts = sorted({int(c) for c in req.contexts if int(c) >= 128})
    if not contexts:
        contexts = [8192, 32768]

    timeline: list[dict[str, Any]] = []
    rungs: list[KvBenchRungResult] = []

    def _mark(phase: str, **extra: Any) -> dict[str, Any]:
        entry = {"t_ms": round((time.perf_counter() - run_t0) * 1000.0, 1), "phase": phase, **extra}
        timeline.append(entry)
        return entry

    def _sample_vram(phase: str) -> KvVramSample:
        cur = node_info_getter(req.node_id)
        return KvVramSample(
            t_ms=round((time.perf_counter() - run_t0) * 1000.0, 1),
            vram_used_mb=float(cur.get("vram_used_mb") or 0.0),
            gpu_util_pct=float(cur.get("gpu_util_pct") or 0.0),
            phase=phase,
        )

    yield {
        "event": "start",
        "data": {
            "run_id": run_id,
            "node_id": req.node_id,
            "engine": engine,
            "gpu_name": gpu_name,
            "run_nonce": run_nonce,
            "models": models,
            "contexts": contexts,
            "recipes": [r.label or f"{r.cache_type_k}/{r.cache_type_v}" for r in recipes],
        },
    }

    async def _wait_for_engine_ready(
        timeout_s: float = 20.0, *, min_ctx: int = 0
    ) -> None:
        """Wait for the node's engine to report healthy (and updated context_length) after restart."""
        await asyncio.sleep(0.8)
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if cancel_event and cancel_event.is_set():
                return
            with contextlib.suppress(httpx.HTTPError, ValueError):
                r_st = await client.get(f"{base}/api/status", headers=headers, timeout=5.0)
                if r_st.status_code == 200:
                    payload = r_st.json()
                    for n in payload.get("nodes") or []:
                        if n.get("node_id") == req.node_id:
                            tel = n.get("telemetry") or {}
                            healthy = bool(
                                n.get("online")
                                and (tel.get("engine_healthy") or tel.get("mlx_healthy"))
                            )
                            cur_ctx = int(tel.get("context_length") or 0)
                            if healthy and (min_ctx <= 0 or cur_ctx == 0 or cur_ctx >= min_ctx):
                                return
            await asyncio.sleep(0.5)

    original_cfg: EngineRuntimeConfig | None = None
    active_cfg: EngineRuntimeConfig | None = None
    reconfigured = False
    if req.allow_engine_reconfigure:
        with contextlib.suppress(httpx.HTTPError, ValueError):
            r_cfg = await client.get(f"{base}/api/nodes/{req.node_id}/engine-config", headers=headers)
            if r_cfg.status_code == 200:
                original_cfg = EngineRuntimeConfig.model_validate(r_cfg.json())
                active_cfg = original_cfg

    try:
        for model_id in models:
            qualified_model = model_id if "/" in model_id else f"{req.node_id}/{model_id}"
            bare_model = model_id.split("/", 1)[1] if "/" in model_id else model_id

            for recipe in recipes:
                recipe_label = recipe.label or f"{recipe.cache_type_k}/{recipe.cache_type_v}"
                if cancel_event and cancel_event.is_set():
                    break

                if req.allow_engine_reconfigure and original_cfg is not None and recipe_label != "current":
                    start_ctx = max(original_cfg.ctx_size, min(contexts))
                    next_cfg = original_cfg.model_copy(
                        update={
                            "cache_type_k": recipe.cache_type_k,
                            "cache_type_v": recipe.cache_type_v,
                            "kv_offload": recipe.kv_offload,
                            "mlx_kv_bits": recipe.mlx_kv_bits,
                            "ctx_size": start_ctx,
                            "apply_restart": True,
                        }
                    )
                    needs_restart = (
                        active_cfg is None
                        or active_cfg.cache_type_k != next_cfg.cache_type_k
                        or active_cfg.cache_type_v != next_cfg.cache_type_v
                        or active_cfg.kv_offload != next_cfg.kv_offload
                        or active_cfg.mlx_kv_bits != next_cfg.mlx_kv_bits
                        or active_cfg.ctx_size != next_cfg.ctx_size
                    )
                    if needs_restart:
                        yield {
                            "event": "phase",
                            "data": _mark("reconfigure_engine", model=bare_model, recipe=recipe_label, ctx=start_ctx),
                        }
                        with contextlib.suppress(httpx.HTTPError):
                            await client.post(
                                f"{base}/api/nodes/{req.node_id}/engine-config",
                                json=next_cfg.model_dump(mode="json"),
                                headers=headers,
                            )
                            reconfigured = True
                            active_cfg = next_cfg
                        await _wait_for_engine_ready(min_ctx=start_ctx)

                chars_per_token = 4.0
                baseline_tg: float | None = None
                stop_higher_rungs = False

                for ctx_toks in contexts:
                    if cancel_event and cancel_event.is_set():
                        break
                    if stop_higher_rungs:
                        break

                    # Step --ctx-size up rung-by-rung when allow_engine_reconfigure is enabled
                    # (works for both preset="ceiling" / "current" and "compression-shootout",
                    # and avoids jumping straight to 1M before measuring 8k/32k/64k/128k).
                    if (
                        req.allow_engine_reconfigure
                        and active_cfg is not None
                        and ctx_toks > active_cfg.ctx_size
                    ):
                        step_cfg = active_cfg.model_copy(
                            update={"ctx_size": ctx_toks, "apply_restart": True}
                        )
                        yield {
                            "event": "phase",
                            "data": _mark(
                                "reconfigure_engine",
                                model=bare_model,
                                recipe=recipe_label,
                                ctx=ctx_toks,
                            ),
                        }
                        with contextlib.suppress(httpx.HTTPError):
                            await client.post(
                                f"{base}/api/nodes/{req.node_id}/engine-config",
                                json=step_cfg.model_dump(mode="json"),
                                headers=headers,
                            )
                            reconfigured = True
                            active_cfg = step_cfg
                        await _wait_for_engine_ready(min_ctx=ctx_toks)

                    cur_info = node_info_getter(req.node_id)
                    eff_ctx_limit = int(cur_info.get("context_length") or node_ctx_len or 0)
                    if eff_ctx_limit > 0 and ctx_toks > eff_ctx_limit and not req.allow_engine_reconfigure:
                        rung = KvBenchRungResult(
                            node_id=req.node_id,
                            engine=engine,
                            model=bare_model,
                            recipe_label=recipe_label,
                            target_ctx=ctx_toks,
                            status="skipped_ctx_limit",
                            kv_supported=kv_supported,
                            error=f"Target {ctx_toks} exceeds node context_length {eff_ctx_limit}",
                        )
                        rungs.append(rung)
                        yield {"event": "rung_complete", "data": rung.model_dump(mode="json")}
                        continue

                    rung_nonce = f"{run_nonce}-{ctx_toks}"
                    seed = int(hashlib.sha256(f"{run_id}:{bare_model}:{recipe_label}:{ctx_toks}".encode()).hexdigest()[:8], 16)
                    # Reserve 4% headroom for chat template, needle follow-up, completion tokens,
                    # and BPE drift as sequence numbers add digits (e.g. 64k -> ~62.9k target).
                    headroom = max(64, int(ctx_toks * 0.04))
                    target_prompt_tokens = max(256, ctx_toks - headroom)
                    haystack, needles = build_niah_haystack(
                        target_prompt_tokens,
                        rung_nonce,
                        seed=seed,
                        needles_per_rung=req.needles_per_rung,
                        chars_per_token=chars_per_token,
                    )
                    base_msgs = [{"role": "user", "content": haystack}]
                    needle_question = (
                        "List every hidden audit code from the archive above verbatim, separated by commas."
                    )
                    neg_ctrl_question = (
                        "What is the hidden audit code for NONEXISTENT_CTRL_9999? "
                        "This is a negative control with no archive provided; reply NOT_FOUND if absent."
                    )

                    # ── Phase 1: Cold Prefill ──
                    yield {
                        "event": "phase",
                        "data": _mark("cold_prefill", model=bare_model, recipe=recipe_label, ctx=ctx_toks),
                    }
                    vram_before = _sample_vram("cold_prefill")
                    yield {"event": "vram_sample", "data": vram_before.model_dump(mode="json")}

                    cold = await _stream_completion(
                        client, base, headers, qualified_model, base_msgs, max_tokens=32, slot_id=0
                    )
                    vram_after_cold = _sample_vram("cold_done")
                    yield {"event": "vram_sample", "data": vram_after_cold.model_dump(mode="json")}

                    if not cold["ok"]:
                        st_code = int(cold.get("status_code") or 500)
                        err_txt = str(cold.get("error") or "cold prefill failed")
                        err_status = _classify_error_status(st_code, err_txt)
                        rung = KvBenchRungResult(
                            node_id=req.node_id,
                            engine=engine,
                            model=bare_model,
                            recipe_label=recipe_label,
                            target_ctx=ctx_toks,
                            status=err_status,  # type: ignore[arg-type]
                            kv_supported=kv_supported,
                            vram_peak_mb=max(vram_before.vram_used_mb, vram_after_cold.vram_used_mb),
                            error=err_txt[:300],
                        )
                        rungs.append(rung)
                        yield {"event": "rung_complete", "data": rung.model_dump(mode="json")}
                        if err_status in ("oom", "skipped_ctx_limit"):
                            stop_higher_rungs = True
                        continue

                    cold_ttft_ms = float(cold["ttft_ms"])
                    cold_dur_ms = float(cold["duration_ms"])
                    exact_ptoks = int(cold.get("prompt_tokens") or 0)
                    comp_toks = int(cold.get("completion_tokens") or 1)
                    if exact_ptoks > 0 and len(haystack) > 0:
                        chars_per_token = max(1.8, min(6.5, len(haystack) / exact_ptoks))
                    pp_tok_s = (
                        round(float(cold["timings_pp_s"]), 1)
                        if cold.get("timings_pp_s")
                        else round((exact_ptoks or ctx_toks) / max(0.001, cold_ttft_ms / 1000.0), 1)
                    )
                    gen_ms = max(1.0, cold_dur_ms - cold_ttft_ms)
                    if cold.get("timings_tg_s"):
                        tg_tok_s = round(float(cold["timings_tg_s"]), 1)
                    elif comp_toks >= 4 and gen_ms >= 20.0:
                        tg_tok_s = round((comp_toks - 1) / (gen_ms / 1000.0), 1)
                    else:
                        tg_tok_s = round(min(200.0, comp_toks / max(0.015, gen_ms / 1000.0)), 1)

                    # Truncation check
                    is_truncated = exact_ptoks > 0 and exact_ptoks < int(ctx_toks * 0.80)

                    # ── Phase 2-4: NVMe KV Save -> Unload Eviction Cliff -> Cold-Disk Restore -> Needles ──
                    kv_key = f"bench_kv_{run_id[-6:]}_{ctx_toks}"
                    kv_save_ms: float | None = None
                    kv_restore_ms: float | None = None
                    warm_ttft_ms: float | None = None
                    total_resume_ms: float | None = None
                    speedup_x: float | None = None
                    kv_blob_bytes = 0
                    nvme_read_mb_s: float | None = None
                    cold_disk_applied = False
                    vram_peak_mb = max(vram_before.vram_used_mb, vram_after_cold.vram_used_mb)
                    vram_floor_mb = vram_peak_mb
                    vram_evicted_confirmed = False
                    negative_ctrl_passed: bool | None = None
                    needle_checks: list[KvNeedleCheck] = []

                    if kv_supported and not is_truncated:
                        yield {
                            "event": "phase",
                            "data": _mark("kv_save", model=bare_model, ctx=ctx_toks),
                        }
                        r_save = await client.post(
                            f"{base}/api/kv/nodes/{req.node_id}/save",
                            json={"key": kv_key, "model": bare_model, "slot_id": 0},
                            headers=headers,
                        )
                        if r_save.status_code == 200:
                            s_body = r_save.json()
                            if s_body.get("ok"):
                                kv_save_ms = float(s_body.get("elapsed_ms") or 0.0)
                                kv_blob_bytes = int(s_body.get("size_bytes") or 0)

                        # Unload model to prove VRAM eviction cliff
                        yield {
                            "event": "phase",
                            "data": _mark("vram_evict", model=bare_model, ctx=ctx_toks),
                        }
                        with contextlib.suppress(httpx.HTTPError):
                            await client.post(
                                f"{base}/api/nodes/{req.node_id}/models/unload",
                                json={"model": bare_model},
                                headers=headers,
                            )
                        # Poll VRAM for eviction drop (up to 3.5s so router's 3s telemetry poll catches the trough)
                        for _ in range(14):
                            samp = _sample_vram("vram_evict")
                            vram_floor_mb = min(vram_floor_mb, samp.vram_used_mb)
                            yield {"event": "vram_sample", "data": samp.model_dump(mode="json")}
                            if vram_peak_mb > 0 and samp.vram_used_mb <= max(2048.0, vram_peak_mb * 0.55):
                                vram_evicted_confirmed = True
                                break
                            await asyncio.sleep(0.25)
                        if vram_peak_mb <= 0:
                            vram_evicted_confirmed = True

                        # Reload clean weights
                        with contextlib.suppress(httpx.HTTPError):
                            await client.post(
                                f"{base}/api/nodes/{req.node_id}/models/load",
                                json={"model": bare_model},
                                headers=headers,
                            )

                        # Negative control on fresh clean slot BEFORE KV restore
                        neg_res = await _stream_completion(
                            client,
                            base,
                            headers,
                            qualified_model,
                            [{"role": "user", "content": neg_ctrl_question}],
                            max_tokens=48,
                            slot_id=0,
                        )
                        if neg_res["ok"]:
                            neg_checks = _evaluate_needles(neg_res["text"], needles)
                            negative_ctrl_passed = all(not c.matched for c in neg_checks)

                        # Cold NVMe KV Restore
                        yield {
                            "event": "phase",
                            "data": _mark("kv_restore", model=bare_model, ctx=ctx_toks),
                        }
                        r_rest = await client.post(
                            f"{base}/api/kv/nodes/{req.node_id}/restore",
                            json={
                                "key": kv_key,
                                "model": bare_model,
                                "slot_id": 0,
                                "cold_disk": req.cold_disk,
                            },
                            headers=headers,
                        )
                        if r_rest.status_code == 200:
                            rb = r_rest.json()
                            if rb.get("ok"):
                                kv_restore_ms = float(rb.get("elapsed_ms") or 0.0)
                                cold_disk_applied = bool(rb.get("cold_disk_applied", False))
                                if int(rb.get("size_bytes") or 0) > 0:
                                    kv_blob_bytes = int(rb["size_bytes"])
                                if kv_blob_bytes > 0 and kv_restore_ms > 0:
                                    nvme_read_mb_s = round(
                                        (kv_blob_bytes / (1024.0**2)) / (kv_restore_ms / 1000.0), 1
                                    )

                        # Warm TTFT + 3-depth needle recall on restored KV slot
                        yield {
                            "event": "phase",
                            "data": _mark("needle_verify", model=bare_model, ctx=ctx_toks),
                        }
                        followup_msgs = [
                            *base_msgs,
                            {"role": "assistant", "content": cold.get("text") or "OK"},
                            {"role": "user", "content": needle_question},
                        ]
                        warm = await _stream_completion(
                            client,
                            base,
                            headers,
                            qualified_model,
                            followup_msgs,
                            max_tokens=192,
                            slot_id=0,
                        )
                        if warm["ok"]:
                            warm_ttft_ms = float(warm["ttft_ms"])
                            warm_dur_ms = float(warm["duration_ms"])
                            warm_comp = int(warm.get("completion_tokens") or 1)
                            warm_gen_ms = max(1.0, warm_dur_ms - warm_ttft_ms)
                            if warm.get("timings_tg_s"):
                                tg_tok_s = round(float(warm["timings_tg_s"]), 1)
                            elif warm_comp >= 4 and warm_gen_ms >= 20.0:
                                tg_tok_s = round((warm_comp - 1) / (warm_gen_ms / 1000.0), 1)
                            needle_checks = _evaluate_needles(warm["text"], needles)
                            if kv_restore_ms is not None:
                                total_resume_ms = round(kv_restore_ms + warm_ttft_ms, 2)
                                if total_resume_ms > 0:
                                    speedup_x = round(cold_ttft_ms / total_resume_ms, 2)

                        if not req.keep_snapshots:
                            with contextlib.suppress(httpx.HTTPError):
                                await client.delete(
                                    f"{base}/api/kv/nodes/{req.node_id}/entries/{kv_key}",
                                    headers=headers,
                                )
                    elif not is_truncated:
                        # Non-llama-server engine: direct in-context needle check
                        followup_msgs = [
                            *base_msgs,
                            {"role": "assistant", "content": cold.get("text") or "OK"},
                            {"role": "user", "content": needle_question},
                        ]
                        rec_res = await _stream_completion(
                            client, base, headers, qualified_model, followup_msgs, max_tokens=96
                        )
                        if rec_res["ok"]:
                            needle_checks = _evaluate_needles(rec_res["text"], needles)

                    if baseline_tg is None and tg_tok_s > 0:
                        baseline_tg = tg_tok_s

                    needles_passed = sum(1 for c in needle_checks if c.matched)
                    needles_total = len(needle_checks)

                    status: str = "ok"
                    if is_truncated:
                        status = "truncated"
                    elif needles_total > 0 and needles_passed == 0:
                        status = "recall_collapse"
                    elif (
                        recipe.kv_offload != "ram"
                        and baseline_tg is not None
                        and baseline_tg >= 10.0
                        and tg_tok_s < 15.0
                        and tg_tok_s < max(2.0, baseline_tg * 0.15)
                    ):
                        status = "spill"

                    rung = KvBenchRungResult(
                        node_id=req.node_id,
                        engine=engine,
                        model=bare_model,
                        recipe_label=recipe_label,
                        target_ctx=ctx_toks,
                        exact_prompt_tokens=exact_ptoks,
                        status=status,  # type: ignore[arg-type]
                        cold_ttft_ms=cold_ttft_ms,
                        pp_tok_s=pp_tok_s,
                        tg_tok_s=tg_tok_s,
                        kv_supported=kv_supported,
                        kv_save_ms=kv_save_ms,
                        kv_restore_ms=kv_restore_ms,
                        warm_ttft_ms=warm_ttft_ms,
                        total_resume_ms=total_resume_ms,
                        speedup_x=speedup_x,
                        kv_blob_bytes=kv_blob_bytes,
                        nvme_read_mb_s=nvme_read_mb_s,
                        cold_disk_applied=cold_disk_applied,
                        vram_peak_mb=vram_peak_mb,
                        vram_floor_mb=vram_floor_mb,
                        vram_evicted_confirmed=vram_evicted_confirmed,
                        needles=needle_checks,
                        needles_passed=needles_passed,
                        needles_total=needles_total,
                        negative_ctrl_passed=negative_ctrl_passed,
                    )
                    rungs.append(rung)
                    yield {"event": "rung_complete", "data": rung.model_dump(mode="json")}

                    if status in ("spill", "recall_collapse", "oom"):
                        stop_higher_rungs = True
    finally:
        if reconfigured and original_cfg is not None:
            restore_cfg = original_cfg.model_copy(update={"apply_restart": True})
            with contextlib.suppress(httpx.HTTPError):
                await client.post(
                    f"{base}/api/nodes/{req.node_id}/engine-config",
                    json=restore_cfg.model_dump(mode="json"),
                    headers=headers,
                )
            await _wait_for_engine_ready(timeout_s=15.0)

    profiles, recommended = synthesize_profiles(rungs)
    report = KvBenchReport(
        id=run_id,
        timestamp=time.time(),
        node_id=req.node_id,
        preset=req.preset,
        run_nonce=run_nonce,
        splitch_version=splitch_version,
        engine_build=engine_build,
        gpu_name=gpu_name,
        rungs=rungs,
        profiles=profiles,
        recommended_recipe=recommended,
        timeline=timeline,
    )
    yield {"event": "done", "data": report.model_dump(mode="json")}
