"""Zero-copy SSE streaming & JSON proxy for OpenAI / infill endpoints."""

from __future__ import annotations

import contextlib
import dataclasses
import json
import time
import uuid
from collections.abc import AsyncGenerator, AsyncIterator
from typing import Any

import httpx
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, Response

from backend.router.http_utils import LeaseGuardedStreamingResponse
from backend.router.policy import (
    RouteDecision,
    estimate_node_model_vram_mb,
    resolve_route,
    skip_reasons_to_map,
)
from backend.router.telemetry import ClusterState, GpuSlotLease
from backend.shared.models import TraceEntry
from backend.shared.tasks import spawn_bg

_CTX_OVERFLOW_MARKERS = (
    "exceed_context_size",
    "maximum context length",
    "prompt is too long",
    "exceeds the available context size",
    "exceeds context",
    "n_ctx",
)


def _is_context_overflow_error(status_code: int, body_text: str) -> bool:
    if status_code != 400:
        return False
    low = (body_text or "").lower()
    return any(m in low for m in _CTX_OVERFLOW_MARKERS)


def _splitch_headers(decision: RouteDecision) -> dict[str, str]:
    headers = {
        "X-Splitch-Node": decision.node.node_id,
        "X-Splitch-Model": decision.target_model,
    }
    if decision.fallback_reason:
        headers["X-Splitch-Fallback"] = decision.fallback_reason
    if decision.kv_affinity_hit:
        headers["X-Splitch-KV-Affinity"] = decision.kv_affinity_hit
    return headers


def _upstream_passthrough_headers(request: Request) -> dict[str, str]:
    headers: dict[str, str] = {}
    for name in ("anthropic-version", "anthropic-beta"):
        val = request.headers.get(name)
        if val:
            headers[name] = val
    return headers


def _extract_prompt_tokens(data: Any) -> int | None:
    if not isinstance(data, dict):
        return None
    usage = data.get("usage")
    if isinstance(usage, dict):
        for field in ("prompt_tokens", "input_tokens"):
            val = usage.get(field)
            if isinstance(val, int):
                return val
    resp = data.get("response")
    if isinstance(resp, dict):
        r_usage = resp.get("usage")
        if isinstance(r_usage, dict) and isinstance(r_usage.get("input_tokens"), int):
            return r_usage["input_tokens"]
    return None


def _extract_usage_tokens(data: Any) -> int | None:
    if not isinstance(data, dict):
        return None
    usage = data.get("usage")
    if isinstance(usage, dict):
        for field in ("completion_tokens", "output_tokens"):
            val = usage.get(field)
            if isinstance(val, int):
                return val
    resp = data.get("response")
    if isinstance(resp, dict):
        r_usage = resp.get("usage")
        if isinstance(r_usage, dict) and isinstance(r_usage.get("output_tokens"), int):
            return r_usage["output_tokens"]
    return None


def _extract_sse_token_update(chunk: bytes) -> tuple[int, int | None]:
    """Return `(approx_delta_tokens, exact_usage_completion_tokens)` for an SSE chunk."""
    count = 0
    exact_usage: int | None = None
    for line in chunk.splitlines():
        if not line.startswith(b"data: "):
            continue
        payload = line[6:].strip()
        if not payload or payload == b"[DONE]":
            continue
        try:
            parsed = json.loads(payload)
            usage_toks = _extract_usage_tokens(parsed)
            if usage_toks is not None:
                exact_usage = usage_toks
                continue
            choices = parsed.get("choices")
            if isinstance(choices, list) and choices:
                delta = choices[0].get("delta") or {}
                if delta.get("content") or delta.get("reasoning_content") or delta.get("tool_calls"):
                    count += 1
                    continue
            ev_type = parsed.get("type")
            if ev_type in (
                "content_block_delta",
                "response.output_text.delta",
                "response.reasoning_summary_text.delta",
                "response.function_call_arguments.delta",
            ):
                count += 1
        except (ValueError, TypeError, AttributeError):
            pass
    return count, exact_usage


def _extract_tokens_from_sse(chunk: bytes) -> int:
    delta, exact = _extract_sse_token_update(chunk)
    return exact if exact is not None else delta


async def forward_inference(
    request: Request,
    state: ClusterState,
    endpoint: str,
) -> Response:
    try:
        body: dict[str, Any] = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid JSON payload: {exc}") from exc

    requested_model = str(body.get("model", "auto"))
    is_stream = bool(body.get("stream", False))
    raw_conv_hdr = (request.headers.get("x-splitch-conversation-id") or "").strip()
    kv_affinity_keys: tuple[str, ...] = ()
    if raw_conv_hdr and len(raw_conv_hdr) <= 120 and all(
        c.isalnum() or c in "._-" for c in raw_conv_hdr
    ):
        kv_affinity_keys = (f"conv_{raw_conv_hdr}",)
    hot_kv_map = getattr(state, "_last_kv_conv_by_node", None)

    route_t0 = time.perf_counter()
    decision, skip_reasons = resolve_route(
        endpoint=endpoint,
        requested_model=requested_model,
        body=body,
        nodes=state.nodes,
        aliases=state.aliases,
        control=state.control,
        guards=state.config.guards,
        heavy_char_threshold=state.config.router.auto_heavy_char_threshold,
        reserved_vram_mb=state.reserved_vram_mb,
        active_model_slots=state.active_model_slots,
        kv_affinity_keys=kv_affinity_keys,
        hot_kv_by_node=hot_kv_map,
    )
    route_latency_ms = round((time.perf_counter() - route_t0) * 1000.0, 2)
    if decision is None:
        raise HTTPException(
            status_code=503,
            detail={
                "error": "No eligible Splitch node available",
                "requested_model": requested_model,
                "reasons": skip_reasons,
            },
        )

    upstream_headers = _upstream_passthrough_headers(request)
    trace_id = uuid.uuid4().hex[:10]
    started = time.perf_counter()
    max_attempts = min(4, max(2, len(state.nodes)))

    def _next_decision(attempted: set[str]) -> RouteDecision | None:
        fb_dec, _ = resolve_route(
            endpoint=endpoint,
            requested_model=requested_model,
            body=body,
            nodes=state.nodes,
            aliases=state.aliases,
            control=state.control,
            guards=state.config.guards,
            heavy_char_threshold=state.config.router.auto_heavy_char_threshold,
            exclude_nodes=attempted,
            reserved_vram_mb=state.reserved_vram_mb,
            active_model_slots=state.active_model_slots,
            kv_affinity_keys=kv_affinity_keys,
            hot_kv_by_node=hot_kv_map,
        )
        return fb_dec

    if is_stream:
        client = state.proxy_client
        attempted_nodes: set[str] = set()
        active_decision: RouteDecision = decision
        active_est_mb: float = 0.0
        active_lease: GpuSlotLease | None = None
        upstream: httpx.Response | None = None
        upstream_iter: AsyncIterator[bytes] | None = None
        first_chunk: bytes | None = None
        first_ttft_ms: float | None = None
        last_exc: Exception | None = None
        attempts_used = 0
        pending_ctx_fallback = False

        for attempt in range(max_attempts):
            if attempt > 0:
                fb_decision = _next_decision(attempted_nodes)
                if fb_decision is None:
                    break
                if pending_ctx_fallback and not fb_decision.fallback_reason:
                    fb_decision = dataclasses.replace(
                        fb_decision, fallback_reason="ctx_overflow_failover"
                    )
                pending_ctx_fallback = False
                active_decision = fb_decision

            attempts_used += 1
            attempted_nodes.add(active_decision.node.node_id)
            est_mb = estimate_node_model_vram_mb(
                active_decision.node, active_decision.target_model
            )
            active_est_mb = est_mb
            active_lease = state.acquire_gpu_lease(
                active_decision.node, active_decision.target_model, est_vram_mb=est_mb
            )
            outbound_body = {**body, "model": active_decision.target_model}
            target_url, upstream_auth = state.resolve_upstream_target(
                active_decision, endpoint
            )
            req_obj = client.build_request(
                "POST", target_url, json=outbound_body, headers=upstream_headers or None
            )
            cand_upstream: httpx.Response | None = None
            try:
                cand_upstream = await client.send(req_obj, stream=True, auth=upstream_auth)
                if cand_upstream.status_code == 400:
                    err_bytes = await cand_upstream.aread()
                    err_txt = err_bytes.decode("utf-8", errors="replace")
                    if (
                        _is_context_overflow_error(400, err_txt)
                        and attempt + 1 < max_attempts
                        and _next_decision(attempted_nodes) is not None
                    ):
                        await cand_upstream.aclose()
                        active_lease.release()
                        pending_ctx_fallback = True
                        continue

                    async def _single_chunk(data: bytes = err_bytes) -> AsyncIterator[bytes]:
                        if data:
                            yield data

                    upstream = cand_upstream
                    upstream_iter = _single_chunk()
                    first_chunk = None
                    break
                if cand_upstream.status_code in (502, 503, 504):
                    state.record_node_failure(active_decision.node)
                    if attempt + 1 < max_attempts and _next_decision(attempted_nodes) is not None:
                        await cand_upstream.aclose()
                        active_lease.release()
                        continue
                    upstream = cand_upstream
                    upstream_iter = cand_upstream.aiter_bytes()
                    break

                cand_iter = cand_upstream.aiter_bytes()
                peeked: bytes | None = None
                async for chunk in cand_iter:
                    if chunk:
                        peeked = chunk
                        break

                if peeked is None:
                    if (
                        cand_upstream.status_code < 400
                        and attempt + 1 < max_attempts
                        and _next_decision(attempted_nodes) is not None
                    ):
                        state.record_node_failure(active_decision.node)
                        await cand_upstream.aclose()
                        active_lease.release()
                        last_exc = httpx.RemoteProtocolError(
                            "Upstream stream closed before first chunk"
                        )
                        continue
                    upstream = cand_upstream
                    upstream_iter = cand_iter
                    break

                state.record_node_success(active_decision.node)
                upstream = cand_upstream
                upstream_iter = cand_iter
                first_chunk = peeked
                first_ttft_ms = round((time.perf_counter() - started) * 1000.0, 1)
                break
            except (httpx.HTTPError, OSError) as exc:
                last_exc = exc
                state.record_node_failure(active_decision.node)
                if cand_upstream is not None:
                    with contextlib.suppress(Exception):
                        await cand_upstream.aclose()
                active_lease.release()
                continue

        if upstream is None or upstream_iter is None:
            if active_lease is not None:
                active_lease.release()
            elapsed_ms = round((time.perf_counter() - started) * 1000.0, 1)
            spawn_bg(
                state.record_trace(
                    TraceEntry(
                        id=trace_id,
                        timestamp=time.time(),
                        endpoint=endpoint,
                        requested_model=requested_model,
                        resolved_node=active_decision.node.node_id,
                        resolved_model=active_decision.target_model,
                        fallback_reason=active_decision.fallback_reason,
                        status_code=502,
                        stream=True,
                        duration_ms=elapsed_ms,
                        attempts=attempts_used,
                        est_vram_mb=active_est_mb or None,
                        route_latency_ms=route_latency_ms,
                        skip_reasons=skip_reasons_to_map(skip_reasons),
                        error=str(last_exc),
                    )
                )
            )
            raise HTTPException(
                status_code=502, detail=f"Upstream node error: {last_exc}"
            ) from last_exc

        extra_headers = _splitch_headers(active_decision)
        final_upstream = upstream
        final_iter = upstream_iter
        final_decision = active_decision
        final_lease = active_lease
        final_est_mb = active_est_mb
        final_attempts = attempts_used

        async def _stream_body() -> AsyncGenerator[bytes, None]:
            ttft_ms: float | None = first_ttft_ms
            approx_tokens = 0
            exact_tokens: int | None = None
            err_msg: str | None = None
            try:
                if first_chunk is not None:
                    d_toks, u_toks = _extract_sse_token_update(first_chunk)
                    if u_toks is not None:
                        exact_tokens = u_toks
                    else:
                        approx_tokens += d_toks
                    yield first_chunk
                async for chunk in final_iter:
                    if not chunk:
                        continue
                    if ttft_ms is None:
                        ttft_ms = round((time.perf_counter() - started) * 1000.0, 1)
                    d_toks, u_toks = _extract_sse_token_update(chunk)
                    if u_toks is not None:
                        exact_tokens = u_toks
                    else:
                        approx_tokens += d_toks
                    yield chunk
            except (httpx.HTTPError, OSError) as exc:
                err_msg = str(exc)
            finally:
                final_decision.node.last_splitch_work_ts = time.time()
                if final_lease is not None:
                    final_lease.release()
                with contextlib.suppress(BaseException):
                    await final_upstream.aclose()
                elapsed_ms = round((time.perf_counter() - started) * 1000.0, 1)
                final_tokens = exact_tokens if exact_tokens is not None else approx_tokens
                gen_s = max(0.001, (elapsed_ms - (ttft_ms or 0.0)) / 1000.0)
                tps = round(final_tokens / gen_s, 1) if final_tokens > 0 else None
                spawn_bg(
                    state.record_trace(
                        TraceEntry(
                            id=trace_id,
                            timestamp=time.time(),
                            endpoint=endpoint,
                            requested_model=requested_model,
                            resolved_node=final_decision.node.node_id,
                            resolved_model=final_decision.target_model,
                            fallback_reason=final_decision.fallback_reason,
                            status_code=final_upstream.status_code,
                            stream=True,
                            ttft_ms=ttft_ms,
                            duration_ms=elapsed_ms,
                            completion_tokens=final_tokens,
                            tokens_per_sec=tps,
                            attempts=final_attempts,
                            est_vram_mb=final_est_mb or None,
                            route_latency_ms=route_latency_ms,
                            skip_reasons=skip_reasons_to_map(skip_reasons),
                            error=err_msg,
                        )
                    )
                )

        media_type = final_upstream.headers.get("content-type", "text/event-stream")
        stream_headers = {
            **extra_headers,
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        }
        return LeaseGuardedStreamingResponse(
            _stream_body(),
            lease=final_lease,
            upstream=final_upstream,
            status_code=final_upstream.status_code,
            media_type=media_type,
            headers=stream_headers,
        )

    # Non-streaming request (bounded multi-hop failover across unique nodes)
    attempted_nodes_ns: set[str] = set()
    active_decision = decision
    active_est_mb_ns = 0.0
    upstream_ns: httpx.Response | None = None
    last_ns_exc: httpx.HTTPError | None = None
    attempts_ns = 0
    pending_ctx_fallback_ns = False

    for attempt in range(max_attempts):
        if attempt > 0:
            fb_decision = _next_decision(attempted_nodes_ns)
            if fb_decision is None:
                break
            if pending_ctx_fallback_ns and not fb_decision.fallback_reason:
                fb_decision = dataclasses.replace(
                    fb_decision, fallback_reason="ctx_overflow_failover"
                )
            pending_ctx_fallback_ns = False
            active_decision = fb_decision

        attempts_ns += 1
        attempted_nodes_ns.add(active_decision.node.node_id)
        est_mb = estimate_node_model_vram_mb(
            active_decision.node, active_decision.target_model
        )
        active_est_mb_ns = est_mb
        with state.gpu_lease(
            active_decision.node, active_decision.target_model, est_vram_mb=est_mb
        ):
            try:
                outbound_body = {**body, "model": active_decision.target_model}
                target_url, upstream_auth = state.resolve_upstream_target(
                    active_decision, endpoint
                )
                resp_cand = await state.proxy_client.post(
                    target_url,
                    json=outbound_body,
                    headers=upstream_headers or None,
                    auth=upstream_auth,
                )
                if (
                    _is_context_overflow_error(resp_cand.status_code, resp_cand.text)
                    and attempt + 1 < max_attempts
                    and _next_decision(attempted_nodes_ns) is not None
                ):
                    pending_ctx_fallback_ns = True
                    continue
                if resp_cand.status_code in (502, 503, 504):
                    state.record_node_failure(active_decision.node)
                    if attempt + 1 < max_attempts and _next_decision(attempted_nodes_ns) is not None:
                        continue
                else:
                    state.record_node_success(active_decision.node)
                upstream_ns = resp_cand
                break
            except httpx.HTTPError as exc:
                last_ns_exc = exc
                state.record_node_failure(active_decision.node)
                continue
            finally:
                active_decision.node.last_splitch_work_ts = time.time()

    if upstream_ns is None:
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 1)
        spawn_bg(
            state.record_trace(
                TraceEntry(
                    id=trace_id,
                    timestamp=time.time(),
                    endpoint=endpoint,
                    requested_model=requested_model,
                    resolved_node=active_decision.node.node_id,
                    resolved_model=active_decision.target_model,
                    fallback_reason=active_decision.fallback_reason,
                    status_code=502,
                    stream=False,
                    duration_ms=elapsed_ms,
                    attempts=attempts_ns,
                    est_vram_mb=active_est_mb_ns or None,
                    route_latency_ms=route_latency_ms,
                    skip_reasons=skip_reasons_to_map(skip_reasons),
                    error=str(last_ns_exc),
                )
            )
        )
        raise HTTPException(
            status_code=502, detail=f"Upstream node error: {last_ns_exc}"
        ) from last_ns_exc

    extra_headers = _splitch_headers(active_decision)
    elapsed_ms = round((time.perf_counter() - started) * 1000.0, 1)
    comp_tokens = 0
    prompt_tokens = 0
    tps: float | None = None
    try:
        data = upstream_ns.json()
        p_toks = _extract_prompt_tokens(data)
        if p_toks is not None:
            prompt_tokens = p_toks
        usage_toks = _extract_usage_tokens(data)
        if usage_toks is not None:
            comp_tokens = usage_toks
            tps = round(comp_tokens / max(0.001, elapsed_ms / 1000.0), 1)
    except (ValueError, TypeError):
        data = None

    spawn_bg(
        state.record_trace(
            TraceEntry(
                id=trace_id,
                timestamp=time.time(),
                endpoint=endpoint,
                requested_model=requested_model,
                resolved_node=active_decision.node.node_id,
                resolved_model=active_decision.target_model,
                fallback_reason=active_decision.fallback_reason,
                status_code=upstream_ns.status_code,
                stream=False,
                ttft_ms=elapsed_ms,
                duration_ms=elapsed_ms,
                prompt_tokens=prompt_tokens,
                completion_tokens=comp_tokens,
                tokens_per_sec=tps,
                attempts=attempts_ns,
                est_vram_mb=active_est_mb_ns or None,
                route_latency_ms=route_latency_ms,
                skip_reasons=skip_reasons_to_map(skip_reasons),
            )
        )
    )
    if data is not None:
        return JSONResponse(
            content=data, status_code=upstream_ns.status_code, headers=extra_headers
        )
    return Response(
        content=upstream_ns.content,
        status_code=upstream_ns.status_code,
        media_type=upstream_ns.headers.get("content-type", "application/json"),
        headers=extra_headers,
    )


def build_openai_models_list(state: ClusterState) -> dict[str, Any]:
    now = int(time.time())
    items: list[dict[str, Any]] = [
        {"id": "auto", "object": "model", "created": now, "owned_by": "splitch-alias"}
    ]
    seen = {"auto"}
    for alias in state.aliases.values():
        if alias.alias not in seen:
            items.append(
                {
                    "id": alias.alias,
                    "object": "model",
                    "created": now,
                    "owned_by": f"splitch-alias:{alias.primary_node}",
                }
            )
            seen.add(alias.alias)

    for node in state.nodes.values():
        if not node.online or node.telemetry is None:
            continue
        for m in (*node.telemetry.models, *node.telemetry.strata_models, *node.telemetry.mlx_models):
            qualified = f"{node.node_id}/{m.id}"
            if qualified not in seen:
                items.append(
                    {
                        "id": qualified,
                        "object": "model",
                        "created": now,
                        "owned_by": f"splitch-node:{node.node_id}",
                    }
                )
                seen.add(qualified)

    return {"object": "list", "data": items}
