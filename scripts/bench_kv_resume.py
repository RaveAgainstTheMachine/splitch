#!/usr/bin/env python3
"""
KV-Prefix Resume & Break-Even Benchmark for Splitch.

Measures cold prefill TTFT vs. KV save/restore TTFT across context sizes
using `/api/kv/nodes/{node_id}/save` and `/api/kv/nodes/{node_id}/restore`.

Usage:
  uv run python scripts/bench_kv_resume.py --url https://127.0.0.1:8080 --api-key "$SPLITCH_API_KEY" \
    --node <node_id> --model <model_id> --contexts 8192,32768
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


def _build_context_prompt(approx_tokens: int) -> str:
    # ~4 chars per token; produce deterministic technical context block.
    target_chars = max(512, approx_tokens * 4)
    line = "event=telemetry node=worker-01 vram_free_mb=16384 temp_c=58 slot=0 status=ok\n"
    repeats = max(1, target_chars // len(line))
    return (
        "You are analyzing cluster telemetry logs. Retain all numbers accurately.\n\n"
        + (line * repeats)
        + "\nConfirm receipt in one short sentence."
    )


async def _stream_ttft_ms(
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
    model: str,
    messages: list[dict[str, str]],
    max_tokens: int = 24,
) -> tuple[bool, float | None, float, str | None]:
    payload = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": 0.0,
        "stream": True,
    }
    t0 = time.perf_counter()
    ttft_ms: float | None = None
    try:
        async with client.stream(
            "POST", f"{url}/v1/chat/completions", json=payload, headers=headers
        ) as resp:
            if resp.status_code >= 400:
                body = (await resp.aread()).decode("utf-8", errors="replace")[:200]
                return False, None, round((time.perf_counter() - t0) * 1000.0, 1), f"HTTP {resp.status_code}: {body}"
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
                choices = chunk.get("choices") or []
                if choices and ttft_ms is None:
                    delta = choices[0].get("delta") or {}
                    if delta.get("content") or delta.get("reasoning_content") or delta.get("reasoning"):
                        ttft_ms = round((time.perf_counter() - t0) * 1000.0, 1)
    except httpx.HTTPError as exc:
        return False, None, round((time.perf_counter() - t0) * 1000.0, 1), str(exc)
    total_ms = round((time.perf_counter() - t0) * 1000.0, 1)
    return True, ttft_ms, total_ms, None


async def run_kv_benchmark(args: argparse.Namespace) -> dict[str, Any]:
    url = args.url.rstrip("/")
    headers = _headers(args.api_key)
    verify = _build_verify(args.ca_bundle, args.insecure)
    contexts = [int(c.strip()) for c in args.contexts.split(",") if c.strip().isdigit()]
    if not contexts:
        contexts = [8192]

    results: list[dict[str, Any]] = []
    async with httpx.AsyncClient(
        verify=verify, timeout=httpx.Timeout(args.timeout, connect=5.0)
    ) as client:
        for ctx_toks in contexts:
            key = f"bench_kv_{ctx_toks}"
            prompt = _build_context_prompt(ctx_toks)
            base_msgs = [{"role": "user", "content": prompt}]
            followup_msgs = [
                *base_msgs,
                {"role": "assistant", "content": "Telemetry received."},
                {"role": "user", "content": "What was the reported vram_free_mb value?"},
            ]

            ok_cold, cold_ttft_ms, cold_total_ms, cold_err = await _stream_ttft_ms(
                client, url, headers, args.model, base_msgs
            )
            save_ms: float | None = None
            size_mb: float | None = None
            restore_ms: float | None = None
            warm_ttft_ms: float | None = None
            warm_total_ms: float | None = None
            branch_ttft_ms: float | None = None
            err = cold_err

            node_model = (
                args.model[len(args.node) + 1 :]
                if args.model.startswith(f"{args.node}/")
                else args.model
            )

            if ok_cold:
                t_save = time.perf_counter()
                r_save = await client.post(
                    f"{url}/api/kv/nodes/{args.node}/save",
                    json={"key": key, "model": node_model, "slot_id": args.slot_id},
                    headers=headers,
                )
                save_ms = round((time.perf_counter() - t_save) * 1000.0, 1)
                if r_save.status_code < 400:
                    sb = r_save.json()
                    if sb.get("ok") is False:
                        err = f"KV save failed: {sb.get('error') or sb.get('detail') or 'ok=false'}"
                    else:
                        raw_bytes = sb.get("size_bytes") or 0
                        size_mb = round(float(raw_bytes) / (1024 * 1024), 2) if raw_bytes else None
                        if sb.get("elapsed_ms") is not None:
                            save_ms = round(float(sb["elapsed_ms"]), 1)
                else:
                    err = f"KV save failed: HTTP {r_save.status_code} {r_save.text[:160]}"

                if args.unload_between and err is None:
                    await client.post(
                        f"{url}/api/nodes/{args.node}/models/unload",
                        json={"model": node_model},
                        headers=headers,
                    )

                if err is None:
                    t_res = time.perf_counter()
                    r_res = await client.post(
                        f"{url}/api/kv/nodes/{args.node}/restore",
                        json={"key": key, "model": node_model, "slot_id": args.slot_id},
                        headers=headers,
                    )
                    restore_ms = round((time.perf_counter() - t_res) * 1000.0, 1)
                    if r_res.status_code < 400:
                        rb = r_res.json()
                        if rb.get("ok") is False:
                            err = f"KV restore failed: {rb.get('error') or rb.get('detail') or 'ok=false'}"
                        else:
                            if rb.get("elapsed_ms") is not None:
                                restore_ms = round(float(rb["elapsed_ms"]), 1)
                            ok_warm, warm_ttft_ms, warm_total_ms, warm_err = await _stream_ttft_ms(
                                client, url, headers, args.model, followup_msgs
                            )
                            if not ok_warm:
                                err = warm_err
                    else:
                        err = f"KV restore failed: HTTP {r_res.status_code} {r_res.text[:160]}"

                if err is None and args.test_trim_branch:
                    branch_msgs = [
                        *base_msgs,
                        {"role": "assistant", "content": "Telemetry received."},
                        {"role": "user", "content": "Report only the node name and temperature."},
                    ]
                    ok_br, branch_ttft_ms, _, _ = await _stream_ttft_ms(
                        client, url, headers, args.model, branch_msgs
                    )
                    if not ok_br:
                        branch_ttft_ms = None

            speedup = (
                round(cold_ttft_ms / warm_ttft_ms, 2)
                if (cold_ttft_ms and warm_ttft_ms and warm_ttft_ms > 0)
                else None
            )
            results.append(
                {
                    "context_tokens": ctx_toks,
                    "ok": err is None,
                    "cold_ttft_ms": cold_ttft_ms,
                    "cold_total_ms": cold_total_ms,
                    "save_ms": save_ms,
                    "size_mb": size_mb,
                    "restore_ms": restore_ms,
                    "warm_ttft_ms": warm_ttft_ms,
                    "warm_total_ms": warm_total_ms,
                    "branch_ttft_ms": branch_ttft_ms,
                    "speedup_x": speedup,
                    "error": err,
                }
            )

    return {
        "timestamp": time.time(),
        "router_url": url,
        "node_id": args.node,
        "model": args.model,
        "results": results,
    }


def render_markdown(report: dict[str, Any]) -> str:
    lines = [
        f"## KV-Prefix Resume Benchmark (`{report['node_id']}` / `{report['model']}`)",
        "",
        "| Context (tok) | Cold TTFT | Save | Size (MB) | Restore | Warm TTFT | Speedup | Branch TTFT | Status |",
        "| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :---: |",
    ]
    x_labels: list[str] = []
    cold_vals: list[float] = []
    warm_vals: list[float] = []
    for r in report.get("results") or []:
        c_ms = f"{r['cold_ttft_ms']:.1f} ms" if r.get("cold_ttft_ms") is not None else "-"
        s_ms = f"{r['save_ms']:.1f} ms" if r.get("save_ms") is not None else "-"
        sz = f"{r['size_mb']:.2f}" if r.get("size_mb") is not None else "-"
        re_ms = f"{r['restore_ms']:.1f} ms" if r.get("restore_ms") is not None else "-"
        w_ms = f"{r['warm_ttft_ms']:.1f} ms" if r.get("warm_ttft_ms") is not None else "-"
        sp = f"{r['speedup_x']:.2f}x" if r.get("speedup_x") is not None else "-"
        br = f"{r['branch_ttft_ms']:.1f} ms" if r.get("branch_ttft_ms") is not None else "-"
        lines.append(
            f"| {r['context_tokens']} | {c_ms} | {s_ms} | {sz} | {re_ms} | {w_ms} | {sp} | {br} | {'OK' if r.get('ok') else 'FAIL'} |"
        )
        x_labels.append(f'"{r["context_tokens"]}"')
        cold_vals.append(round(float(r.get("cold_ttft_ms") or 0.0), 1))
        warm_vals.append(round(float(r.get("warm_ttft_ms") or 0.0), 1))

    if x_labels:
        lines.extend(
            [
                "",
                "```mermaid",
                "xychart-beta",
                '    title "Cold Prefill vs Warm KV Resume TTFT (ms)"',
                f"    x-axis [{', '.join(x_labels)}]",
                '    y-axis "TTFT (ms)"',
                f"    bar {cold_vals}",
                f"    bar {warm_vals}",
                "```",
            ]
        )
    return "\n".join(lines) + "\n"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Benchmark Splitch KV-prefix save/restore TTFT.")
    p.add_argument("--url", default=os.getenv("SPLITCH_URL", "https://127.0.0.1:8080"))
    p.add_argument("--api-key", default=os.getenv("SPLITCH_API_KEY", ""))
    p.add_argument("--ca-bundle", default=os.getenv("SPLITCH_CA_BUNDLE", ""))
    p.add_argument("--insecure", action="store_true", help="Disable TLS verification for self-signed certs")
    p.add_argument("--node", required=True, help="Target node ID")
    p.add_argument("--model", required=True, help="Target model ID")
    p.add_argument("--contexts", default="8192,32768", help="Comma-separated context token counts")
    p.add_argument("--slot-id", type=int, default=0)
    p.add_argument("--unload-between", action="store_true", help="Unload model between save and restore")
    p.add_argument("--test-trim-branch", action="store_true", help="Probe branched follow-up prefix reuse")
    p.add_argument("--timeout", type=float, default=180.0)
    p.add_argument("--out", default="", help="Optional JSON output path")
    p.add_argument("--md-out", default="", help="Optional Markdown output path")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    report = asyncio.run(run_kv_benchmark(args))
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
    any_ok = any(bool(r.get("ok")) for r in report.get("results") or [])
    return 0 if any_ok else 1


if __name__ == "__main__":
    sys.exit(main())
