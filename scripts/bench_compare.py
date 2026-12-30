#!/usr/bin/env python3
"""
Hardware-agnostic routing strategy comparison benchmark for Splitch.

Compares three strategies across an identical mixed workload:
  - Splitch Auto (`auto`)
  - Always-Largest (`heavy`)
  - Always-Fastest (`fast`)

Usage:
  uv run python scripts/bench_compare.py --url https://127.0.0.1:8080 --api-key "$SPLITCH_API_KEY"
  uv run python scripts/bench_compare.py --url https://127.0.0.1:8080 --insecure --concurrency 1,2,4 --out results.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import ssl
import sys
import time
from pathlib import Path
from typing import Any

import httpx

TOOL_SCHEMA: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "get_node_vram",
            "description": "Retrieve current GPU VRAM usage and temperature for a cluster node.",
            "parameters": {
                "type": "object",
                "properties": {
                    "node_id": {"type": "string"},
                    "unit": {"type": "string", "enum": ["mb", "gb"]},
                },
                "required": ["node_id", "unit"],
            },
        },
    }
]

WORKLOAD: list[dict[str, Any]] = [
    {
        "id": "short_qa",
        "label": "Short Q&A",
        "messages": [
            {"role": "user", "content": "In one sentence, explain what a KV cache stores during transformer decoding."}
        ],
        "max_tokens": 64,
    },
    {
        "id": "medium_code",
        "label": "Code / Reasoning",
        "messages": [
            {
                "role": "user",
                "content": "Write a concise Python function to compute p95 latency from a list of floats without numpy.",
            }
        ],
        "max_tokens": 128,
    },
    {
        "id": "long_context",
        "label": "Long Prompt",
        "messages": [
            {
                "role": "user",
                "content": (
                    "Summarize the key scheduling invariant from this log snippet in two bullets:\n\n"
                    + ("node=gpu-a vram_free_mb=18432 in_flight=1 temp_c=61\n" * 60)
                    + "node=gpu-a event=gaming_yield non_llm_mb=6200 -> failover=standby-b ttft_ms=420\n"
                ),
            }
        ],
        "max_tokens": 96,
    },
    {
        "id": "tool_eval",
        "label": "Tool Calling",
        "messages": [
            {"role": "user", "content": "Call get_node_vram for node_id 'gpu-rig' with unit 'gb'."}
        ],
        "tools": TOOL_SCHEMA,
        "tool_choice": "auto",
        "max_tokens": 96,
        "check": "tool",
    },
    {
        "id": "json_eval",
        "label": "JSON Adherence",
        "messages": [
            {
                "role": "user",
                "content": (
                    'Respond with ONLY a valid JSON object matching {"status":"ok","node":"gpu-rig","score":1}. '
                    "No markdown fences."
                ),
            }
        ],
        "max_tokens": 64,
        "check": "json",
    },
]

STRATEGIES: tuple[tuple[str, str], ...] = (
    ("Splitch Auto", "auto"),
    ("Always-Largest", "heavy"),
    ("Always-Fastest", "fast"),
)


def _build_verify(ca_bundle: str, insecure: bool) -> bool | ssl.SSLContext:
    if insecure:
        return False
    if ca_bundle.strip():
        return ssl.create_default_context(cafile=ca_bundle.strip())
    return True


def _headers(api_key: str) -> dict[str, str]:
    h = {"Content-Type": "application/json"}
    if api_key.strip():
        h["Authorization"] = f"Bearer {api_key.strip()}"
    return h


async def _run_single_stream(
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
    model: str,
    item: dict[str, Any],
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "model": model,
        "messages": item["messages"],
        "max_tokens": int(item.get("max_tokens", 96)),
        "temperature": 0.1,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    if "tools" in item:
        payload["tools"] = item["tools"]
        payload["tool_choice"] = item.get("tool_choice", "auto")

    t0 = time.perf_counter()
    ttft_ms: float | None = None
    text_parts: list[str] = []
    reasoning_parts: list[str] = []
    tool_calls_seen = False
    completion_tokens = 0
    prompt_tokens = 0
    resolved_node = ""
    resolved_model = ""
    error: str | None = None
    status_code = 0

    try:
        async with client.stream(
            "POST", f"{url}/v1/chat/completions", json=payload, headers=headers
        ) as resp:
            status_code = resp.status_code
            resolved_node = resp.headers.get("x-splitch-node", "")
            resolved_model = resp.headers.get("x-splitch-model", "")
            if status_code >= 400:
                body = (await resp.aread()).decode("utf-8", errors="replace")[:240]
                return {
                    "id": item["id"],
                    "ok": False,
                    "status_code": status_code,
                    "error": f"HTTP {status_code}: {body}",
                    "duration_ms": round((time.perf_counter() - t0) * 1000.0, 1),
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
                    completion_tokens = int(usage.get("completion_tokens") or completion_tokens)
                    prompt_tokens = int(usage.get("prompt_tokens") or prompt_tokens)
                choices = chunk.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}
                content_piece = delta.get("content") or ""
                reasoning_piece = delta.get("reasoning_content") or delta.get("reasoning") or ""
                if content_piece:
                    if ttft_ms is None:
                        ttft_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                    text_parts.append(content_piece)
                if reasoning_piece:
                    if ttft_ms is None:
                        ttft_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                    reasoning_parts.append(reasoning_piece)
                if delta.get("tool_calls"):
                    if ttft_ms is None:
                        ttft_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                    tool_calls_seen = True
    except httpx.HTTPError as exc:
        error = str(exc)

    duration_ms = round((time.perf_counter() - t0) * 1000.0, 1)
    full_text = "".join(text_parts).strip()
    reasoning_text = "".join(reasoning_parts).strip()
    if completion_tokens <= 0 and (full_text or reasoning_text):
        completion_tokens = max(1, (len(full_text) + len(reasoning_text)) // 4)
    gen_s = max(0.001, (duration_ms - (ttft_ms or 0.0)) / 1000.0)
    tps = round(completion_tokens / gen_s, 2) if completion_tokens > 0 and not error else None

    check_kind = item.get("check")
    check_passed: bool | None = None
    if check_kind == "tool":
        check_passed = tool_calls_seen or ("get_node_vram" in full_text)
    elif check_kind == "json":
        candidate = full_text.strip()
        if candidate.startswith("```"):
            lines = candidate.splitlines()
            if len(lines) >= 3 and lines[-1].strip() == "```":
                candidate = "\n".join(lines[1:-1]).strip()
        try:
            parsed = json.loads(candidate)
            check_passed = isinstance(parsed, dict) and parsed.get("status") == "ok"
        except ValueError:
            check_passed = False

    return {
        "id": item["id"],
        "label": item["label"],
        "ok": error is None and status_code < 400,
        "status_code": status_code,
        "resolved_node": resolved_node,
        "resolved_model": resolved_model,
        "ttft_ms": ttft_ms,
        "duration_ms": duration_ms,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "tokens_per_sec": tps,
        "check_kind": check_kind,
        "check_passed": check_passed,
        "error": error,
    }


async def _measure_gaming_yield(
    client: httpx.AsyncClient, url: str, headers: dict[str, str]
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    t0 = time.perf_counter()
    r_on = await client.post(
        f"{url}/api/control", json={"gaming_mode": True}, headers=headers
    )
    out["yield_toggle_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
    out["yield_status_code"] = r_on.status_code
    try:
        probe = await _run_single_stream(client, url, headers, "auto", WORKLOAD[0])
        out["yielded_node"] = probe.get("resolved_node", "")
        out["yielded_ttft_ms"] = probe.get("ttft_ms")
    finally:
        t1 = time.perf_counter()
        r_off = await client.post(
            f"{url}/api/control", json={"gaming_mode": False}, headers=headers
        )
        out["recover_toggle_ms"] = round((time.perf_counter() - t1) * 1000.0, 1)
        out["recover_status_code"] = r_off.status_code
    return out


async def _run_strategy(
    client: httpx.AsyncClient,
    base_url: str,
    headers: dict[str, str],
    label: str,
    model_name: str,
    concurrencies: list[int],
) -> dict[str, Any]:
    runs: list[dict[str, Any]] = []
    for item in WORKLOAD:
        runs.append(await _run_single_stream(client, base_url, headers, model_name, item))
    conc_results: list[dict[str, Any]] = []
    for conc in concurrencies:
        if conc <= 1:
            continue
        t0 = time.perf_counter()
        batch = await asyncio.gather(
            *(
                _run_single_stream(client, base_url, headers, model_name, WORKLOAD[0])
                for _ in range(conc)
            )
        )
        wall_s = max(0.001, time.perf_counter() - t0)
        total_toks = sum(int(b.get("completion_tokens") or 0) for b in batch if b.get("ok"))
        ttfts = [float(b["ttft_ms"]) for b in batch if b.get("ttft_ms") is not None]
        conc_results.append(
            {
                "concurrency": conc,
                "aggregate_tok_s": round(total_toks / wall_s, 2),
                "avg_ttft_ms": round(sum(ttfts) / len(ttfts), 1) if ttfts else None,
                "wall_s": round(wall_s, 2),
                "ok_count": sum(1 for b in batch if b.get("ok")),
            }
        )
    ok_runs = [r for r in runs if r.get("ok")]
    ttfts = [float(r["ttft_ms"]) for r in ok_runs if r.get("ttft_ms") is not None]
    tps_vals = [float(r["tokens_per_sec"]) for r in ok_runs if r.get("tokens_per_sec") is not None]
    tool_res = next((r.get("check_passed") for r in runs if r.get("check_kind") == "tool"), None)
    json_res = next((r.get("check_passed") for r in runs if r.get("check_kind") == "json"), None)
    return {
        "strategy": label,
        "alias": model_name,
        "ok_count": len(ok_runs),
        "total_count": len(runs),
        "avg_ttft_ms": round(sum(ttfts) / len(ttfts), 1) if ttfts else None,
        "avg_tok_s": round(sum(tps_vals) / len(tps_vals), 2) if tps_vals else None,
        "tool_eval_passed": tool_res,
        "json_eval_passed": json_res,
        "concurrency": conc_results,
        "runs": runs,
    }


async def _discover_raw_model(
    client: httpx.AsyncClient,
    raw_url: str,
    raw_headers: dict[str, str],
    strategies: list[dict[str, Any]],
) -> str:
    try:
        r = await client.get(f"{raw_url}/v1/models", headers=raw_headers)
        if r.status_code == 200:
            data = r.json().get("data") or []
            if isinstance(data, list) and data and isinstance(data[0], dict):
                mid = str(data[0].get("id") or "").strip()
                if mid:
                    return mid
    except (httpx.HTTPError, ValueError):
        pass
    for strat in strategies:
        if strat.get("alias") == "heavy":
            for run in strat.get("runs") or []:
                rm = str(run.get("resolved_model") or "").strip()
                if rm:
                    return rm
    return "default"


def _compute_router_overhead(
    strategies: list[dict[str, Any]],
    raw_baseline: dict[str, Any],
) -> dict[str, Any]:
    raw_model = str(raw_baseline.get("alias") or "")
    chosen: dict[str, Any] | None = None
    for strat in strategies:
        if any(str(r.get("resolved_model") or "") == raw_model for r in strat.get("runs") or []):
            chosen = strat
            break
    if chosen is None:
        chosen = next((s for s in strategies if s.get("alias") == "heavy"), None)
    if chosen is None and strategies:
        chosen = strategies[0]

    s_ttft = chosen.get("avg_ttft_ms") if chosen else None
    r_ttft = raw_baseline.get("avg_ttft_ms")
    s_tps = chosen.get("avg_tok_s") if chosen else None
    r_tps = raw_baseline.get("avg_tok_s")

    ttft_delta_ms = round(s_ttft - r_ttft, 1) if (s_ttft is not None and r_ttft is not None) else None
    ttft_overhead_pct = (
        round(((s_ttft - r_ttft) / r_ttft) * 100.0, 2)
        if (s_ttft is not None and r_ttft is not None and r_ttft > 0)
        else None
    )
    tok_s_delta = round(s_tps - r_tps, 2) if (s_tps is not None and r_tps is not None) else None
    tok_s_delta_pct = (
        round(((s_tps - r_tps) / r_tps) * 100.0, 2)
        if (s_tps is not None and r_tps is not None and r_tps > 0)
        else None
    )
    return {
        "compared_strategy": chosen.get("strategy") if chosen else "",
        "compared_alias": chosen.get("alias") if chosen else "",
        "raw_model": raw_model,
        "splitch_avg_ttft_ms": s_ttft,
        "raw_avg_ttft_ms": r_ttft,
        "ttft_delta_ms": ttft_delta_ms,
        "ttft_overhead_pct": ttft_overhead_pct,
        "splitch_avg_tok_s": s_tps,
        "raw_avg_tok_s": r_tps,
        "tok_s_delta": tok_s_delta,
        "tok_s_delta_pct": tok_s_delta_pct,
    }


async def run_benchmark(args: argparse.Namespace) -> dict[str, Any]:
    url = args.url.rstrip("/")
    headers = _headers(args.api_key)
    verify = _build_verify(args.ca_bundle, args.insecure)
    concurrencies = [int(x.strip()) for x in args.concurrency.split(",") if x.strip().isdigit()]
    if not concurrencies:
        concurrencies = [1]

    raw_url = str(getattr(args, "raw_engine_url", "") or "").strip().rstrip("/")
    report: dict[str, Any] = {
        "timestamp": time.time(),
        "router_url": url,
        "raw_engine_url": raw_url or None,
        "version": "",
        "nodes": [],
        "strategies": [],
        "raw_baseline": None,
        "router_overhead": None,
        "gaming_yield": None,
    }

    async with httpx.AsyncClient(
        verify=verify, timeout=httpx.Timeout(args.timeout, connect=5.0)
    ) as client:
        try:
            st = await client.get(f"{url}/api/status", headers=headers)
            if st.status_code == 200:
                body = st.json()
                report["version"] = str(body.get("version") or "")
                report["nodes"] = [
                    {
                        "node_id": n.get("node_id"),
                        "role": n.get("role"),
                        "online": n.get("online"),
                        "gpu_name": (n.get("telemetry") or {}).get("gpu_name"),
                        "vram_total_mb": (n.get("telemetry") or {}).get("vram_total_mb"),
                        "engine": (n.get("telemetry") or {}).get("engine"),
                    }
                    for n in body.get("nodes") or []
                ]
        except httpx.HTTPError as exc:
            report["status_error"] = str(exc)

        warmup_item = {
            "id": "warmup",
            "label": "Warmup",
            "messages": [{"role": "user", "content": "Reply with OK."}],
            "max_tokens": 8,
        }
        if not getattr(args, "no_warmup", False):
            for warm_alias in ("heavy", "fast"):
                await _run_single_stream(client, url, headers, warm_alias, warmup_item)

        for label, model_alias in STRATEGIES:
            report["strategies"].append(
                await _run_strategy(client, url, headers, label, model_alias, concurrencies)
            )

        if raw_url:
            raw_headers = _headers(str(getattr(args, "raw_api_key", "") or ""))
            raw_model = str(getattr(args, "raw_model", "") or "").strip()
            if not raw_model:
                raw_model = await _discover_raw_model(
                    client, raw_url, raw_headers, report["strategies"]
                )
            if not getattr(args, "no_warmup", False):
                await _run_single_stream(client, raw_url, raw_headers, raw_model, warmup_item)
            raw_res = await _run_strategy(
                client, raw_url, raw_headers, "Raw Engine (Direct)", raw_model, concurrencies
            )
            report["raw_baseline"] = raw_res
            report["router_overhead"] = _compute_router_overhead(report["strategies"], raw_res)

        if args.include_gaming_yield:
            report["gaming_yield"] = await _measure_gaming_yield(client, url, headers)

    return report


def render_markdown(report: dict[str, Any]) -> str:
    lines: list[str] = []
    ver = report.get("version") or "unknown"
    lines.append(f"## Routing Strategy Comparison (Splitch `{ver}`)")
    lines.append("")
    if report.get("nodes"):
        lines.append("| Node | Role | Online | GPU | VRAM (MB) | Engine |")
        lines.append("| :--- | :--- | :---: | :--- | ---: | :--- |")
        for n in report["nodes"]:
            lines.append(
                f"| `{n.get('node_id')}` | {n.get('role')} | {'yes' if n.get('online') else 'no'} | "
                f"{n.get('gpu_name') or '-'} | {n.get('vram_total_mb') or 0:.0f} | `{n.get('engine') or '-'}` |"
            )
        lines.append("")

    lines.append("| Strategy | Alias | OK | Avg TTFT | Avg Speed | Tool Eval | JSON Eval |")
    lines.append("| :--- | :---: | :---: | ---: | ---: | :---: | :---: |")
    for s in report.get("strategies") or []:
        ttft = f"{s['avg_ttft_ms']:.1f} ms" if s.get("avg_ttft_ms") is not None else "-"
        tps = f"{s['avg_tok_s']:.2f} tok/s" if s.get("avg_tok_s") is not None else "-"
        tool_s = "PASS" if s.get("tool_eval_passed") else ("FAIL" if s.get("tool_eval_passed") is False else "-")
        json_s = "PASS" if s.get("json_eval_passed") else ("FAIL" if s.get("json_eval_passed") is False else "-")
        lines.append(
            f"| **{s['strategy']}** | `{s['alias']}` | {s['ok_count']}/{s['total_count']} | "
            f"{ttft} | {tps} | {tool_s} | {json_s} |"
        )

    conc_rows: list[str] = []
    for s in report.get("strategies") or []:
        for c in s.get("concurrency") or []:
            c_ttft = f"{c['avg_ttft_ms']:.1f} ms" if c.get("avg_ttft_ms") is not None else "-"
            conc_rows.append(
                f"| **{s['strategy']}** (`{s['alias']}`) | {c['concurrency']} | "
                f"{c['ok_count']}/{c['concurrency']} | {c_ttft} | **{c['aggregate_tok_s']:.2f} tok/s** | {c['wall_s']:.2f} s |"
            )
    if conc_rows:
        lines.extend(
            [
                "",
                "### Concurrency Scaling",
                "",
                "| Strategy | Streams | OK | Avg TTFT | Aggregate Speed | Wall Time |",
                "| :--- | :---: | :---: | ---: | ---: | ---: |",
                *conc_rows,
            ]
        )
    if report.get("raw_baseline"):
        rb = report["raw_baseline"]
        ov = report.get("router_overhead") or {}
        rb_ttft = f"{rb['avg_ttft_ms']:.1f} ms" if rb.get("avg_ttft_ms") is not None else "-"
        rb_tps = f"{rb['avg_tok_s']:.2f} tok/s" if rb.get("avg_tok_s") is not None else "-"
        ttft_delta = (
            f"{ov['ttft_delta_ms']:+.1f} ms ({ov['ttft_overhead_pct']:+.2f}%)"
            if ov.get("ttft_delta_ms") is not None and ov.get("ttft_overhead_pct") is not None
            else (f"{ov['ttft_delta_ms']:+.1f} ms" if ov.get("ttft_delta_ms") is not None else "-")
        )
        tps_delta = (
            f"{ov['tok_s_delta']:+.2f} tok/s ({ov['tok_s_delta_pct']:+.2f}%)"
            if ov.get("tok_s_delta") is not None and ov.get("tok_s_delta_pct") is not None
            else (f"{ov['tok_s_delta']:+.2f} tok/s" if ov.get("tok_s_delta") is not None else "-")
        )
        sp_ttft = (
            f"{ov['splitch_avg_ttft_ms']:.1f} ms"
            if ov.get("splitch_avg_ttft_ms") is not None
            else "-"
        )
        sp_tps = (
            f"{ov['splitch_avg_tok_s']:.2f} tok/s"
            if ov.get("splitch_avg_tok_s") is not None
            else "-"
        )
        lines.extend(
            [
                "",
                "### Raw Engine Baseline & Router Overhead",
                "",
                "| Path | Model | OK | Avg TTFT | Avg Speed | Overhead vs Raw |",
                "| :--- | :---: | :---: | ---: | ---: | :--- |",
                f"| **Raw Engine (Direct)** | `{rb['alias']}` | {rb['ok_count']}/{rb['total_count']} | {rb_ttft} | {rb_tps} | baseline |",
                (
                    f"| **Splitch ({ov.get('compared_strategy') or '-'})** | `{ov.get('compared_alias') or '-'}` | - | "
                    f"{sp_ttft} | {sp_tps} | TTFT `{ttft_delta}` · Speed `{tps_delta}` |"
                ),
            ]
        )

    if report.get("gaming_yield"):
        gy = report["gaming_yield"]
        lines.extend(
            [
                "",
                "### Gaming-Mode Yield & Recovery",
                f"- Yield toggle: `{gy.get('yield_toggle_ms')} ms` -> node `{gy.get('yielded_node') or '-'}` (TTFT `{gy.get('yielded_ttft_ms')} ms`)",
                f"- Recover toggle: `{gy.get('recover_toggle_ms')} ms`",
            ]
        )
    return "\n".join(lines) + "\n"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Compare Splitch Auto vs Always-Largest vs Always-Fastest.")
    p.add_argument("--url", default=os.getenv("SPLITCH_URL", "https://127.0.0.1:8080"))
    p.add_argument("--api-key", default=os.getenv("SPLITCH_API_KEY", ""))
    p.add_argument("--raw-engine-url", default="", help="Optional direct engine URL to measure raw baseline & router overhead")
    p.add_argument("--raw-model", default="", help="Model ID for --raw-engine-url (auto-discovered from /v1/models if omitted)")
    p.add_argument("--raw-api-key", default="", help="Optional Bearer token for --raw-engine-url")
    p.add_argument("--ca-bundle", default=os.getenv("SPLITCH_CA_BUNDLE", ""))
    p.add_argument("--insecure", action="store_true", help="Disable TLS verification for self-signed certs")
    p.add_argument("--concurrency", default="1", help="Comma-separated concurrency levels (e.g. 1,2,4)")
    p.add_argument("--no-warmup", action="store_true", help="Skip pre-benchmark warmup requests")
    p.add_argument("--include-gaming-yield", action="store_true", help="Toggle gaming mode to time yield/recovery")
    p.add_argument("--timeout", type=float, default=120.0)
    p.add_argument("--out", default="", help="Optional JSON output path")
    p.add_argument("--md-out", default="", help="Optional Markdown output path")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    report = asyncio.run(run_benchmark(args))
    md = render_markdown(report)
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    if args.md_out:
        md_path = Path(args.md_out)
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text(md, encoding="utf-8")
    print(md)
    any_ok = any(int(s.get("ok_count") or 0) > 0 for s in report.get("strategies") or [])
    return 0 if any_ok else 1


if __name__ == "__main__":
    sys.exit(main())
