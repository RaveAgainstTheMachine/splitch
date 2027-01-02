"""
Animated TrueColor ANSI TUI client for `splitch bench-kv` (`POST /api/bench/kv/stream`).

Zero external TUI dependencies — uses 24-bit ANSI escape sequences + Unicode box drawing
and braille/block meters when attached to a TTY, and degrades cleanly to plain structured
lines when piped or when `NO_COLOR=1`.
"""

from __future__ import annotations

import json
import os
import ssl
import sys
import time
from pathlib import Path
from typing import Any

import httpx

from backend.shared.models.telemetry import KvBenchReport, KvBenchRequest


def parse_contexts_arg(raw: str) -> list[int]:
    out: list[int] = []
    for part in (raw or "").split(","):
        tok = part.strip().lower()
        if not tok:
            continue
        mult = 1
        if tok.endswith("m"):
            mult = 1024 * 1024
            tok = tok[:-1]
        elif tok.endswith("k"):
            mult = 1024
            tok = tok[:-1]
        try:
            val = int(float(tok) * mult)
            if val >= 128 and val not in out:
                out.append(val)
        except ValueError:
            continue
    return sorted(out) or [8192, 32768, 65536]


def _fmt_ctx(n: int) -> str:
    if n >= 1024 * 1024 and n % (1024 * 1024) == 0:
        return f"{n // (1024 * 1024)}M"
    if n >= 1024 and n % 1024 == 0:
        return f"{n // 1024}k"
    return str(n)


def _fmt_ms(ms: float | None) -> str:
    if ms is None:
        return "—"
    return f"{ms / 1000.0:.2f}s" if ms >= 1000.0 else f"{ms:.0f}ms"


def _bar(frac: float, width: int = 24) -> str:
    clamped = max(0.0, min(1.0, frac))
    filled = round(clamped * width)
    return "█" * filled + "░" * (width - filled)


def _build_verify(ca_bundle: str, insecure: bool) -> bool | ssl.SSLContext:
    if insecure:
        return False
    if ca_bundle.strip():
        return ssl.create_default_context(cafile=ca_bundle.strip())
    return True


def format_kv_report_table(report: KvBenchReport) -> str:
    lines = [
        f"Splitch Long-Context KV Report ({report.id}) — node={report.node_id} preset={report.preset} nonce={report.run_nonce}",
        f"GPU: {report.gpu_name or 'unknown'} | Engine: {report.engine_build or 'unknown'} | Version: v{report.splitch_version}",
        "─" * 116,
        f"{'MODEL':22s} {'RECIPE':14s} {'CTX':>6s} {'EXACT':>8s} {'COLD':>8s} {'RESUME':>8s} {'GAIN':>7s} {'PP t/s':>8s} {'TG t/s':>7s} {'NEEDLES':>8s} {'STATUS':>10s}",
        "─" * 116,
    ]
    for r in report.rungs:
        gain = f"{r.speedup_x:.1f}x" if r.speedup_x is not None else "—"
        pp = f"{r.pp_tok_s:.0f}" if r.pp_tok_s is not None else "—"
        tg = f"{r.tg_tok_s:.1f}" if r.tg_tok_s is not None else "—"
        needles = f"{r.needles_passed}/{r.needles_total}" if r.needles_total else "—"
        lines.append(
            f"{r.model[:22]:22s} {r.recipe_label[:14]:14s} {_fmt_ctx(r.target_ctx):>6s} "
            f"{r.exact_prompt_tokens:>8d} {_fmt_ms(r.cold_ttft_ms):>8s} {_fmt_ms(r.total_resume_ms):>8s} "
            f"{gain:>7s} {pp:>8s} {tg:>7s} {needles:>8s} {r.status.upper():>10s}"
        )
    lines.append("─" * 116)
    if report.recommended_recipe:
        lines.append(f"Recommended Winner: {report.recommended_recipe}")
    return "\n".join(lines)


def run_kv_bench_cli(
    *,
    router_url: str,
    api_key: str,
    req: KvBenchRequest,
    layout: str = "live",
    ca_bundle: str = "",
    insecure: bool = False,
    out_path: str = "",
    timeline_path: str = "",
) -> int:
    use_tty = (
        layout != "plain"
        and sys.stdout.isatty()
        and os.getenv("TERM", "") != "dumb"
        and not bool(os.getenv("NO_COLOR", "").strip())
    )
    headers: dict[str, str] = {"Accept": "text/event-stream"}
    if api_key.strip():
        headers["Authorization"] = f"Bearer {api_key.strip()}"

    verify = _build_verify(ca_bundle, insecure)
    url = f"{router_url.rstrip('/')}/api/bench/kv/stream"
    started = time.perf_counter()
    cur_phase = "connecting"
    cur_vram_mb = 0.0
    vram_peak_mb = 0.0
    completed_rungs: list[dict[str, Any]] = []
    final_report: KvBenchReport | None = None

    def _render_frame() -> None:
        if not use_tty:
            return
        elapsed = time.perf_counter() - started
        vram_gb = cur_vram_mb / 1024.0
        peak_gb = max(vram_peak_mb / 1024.0, 1.0)
        lines = [
            "\x1b[2J\x1b[H",
            f"\x1b[1;33m╭─ SPLITCH // LONG-CONTEXT KV BENCH ({req.node_id}) ────────── [{elapsed:6.1f}s] ─╮\x1b[0m",
            f"│ Phase: \x1b[1;36m{cur_phase:<26s}\x1b[0m │ VRAM: \x1b[32m{_bar(vram_gb / max(24.0, peak_gb), 18)}\x1b[0m {vram_gb:5.1f} GB │",
            "├──────────────────────────────────────────────────────────────────────────┤",
            f"│ {'MODEL':18s} {'RECIPE':12s} {'CTX':>5s} {'COLD':>7s} {'RESUME':>7s} {'GAIN':>6s} {'NEEDLES':>7s} {'STATUS':>8s} │",
        ]
        for r in completed_rungs[-10:]:
            gain = f"{r['speedup_x']:.1f}x" if r.get("speedup_x") else "—"
            needles = f"{r.get('needles_passed', 0)}/{r.get('needles_total', 0)}" if r.get("needles_total") else "—"
            st = str(r.get("status") or "ok").upper()
            st_col = "\x1b[32m" if st == "OK" else "\x1b[31m"
            lines.append(
                f"│ {str(r.get('model',''))[:18]:18s} {str(r.get('recipe_label',''))[:12]:12s} "
                f"{_fmt_ctx(int(r.get('target_ctx',0))):>5s} {_fmt_ms(r.get('cold_ttft_ms')):>7s} "
                f"{_fmt_ms(r.get('total_resume_ms')):>7s} {gain:>6s} {needles:>7s} {st_col}{st:>8s}\x1b[0m │"
            )
        lines.append("╰──────────────────────────────────────────────────────────────────────────╯")
        sys.stdout.write("\n".join(lines) + "\n")
        sys.stdout.flush()

    with (
        httpx.Client(verify=verify, timeout=httpx.Timeout(960.0, connect=5.0)) as client,
        client.stream("POST", url, json=req.model_dump(mode="json"), headers=headers) as resp,
    ):
            if resp.status_code >= 400:
                body = resp.read().decode("utf-8", errors="replace")[:400]
                print(f"[splitch bench-kv] HTTP {resp.status_code}: {body}", file=sys.stderr)
                return 1

            ev_name = "message"
            for raw_line in resp.iter_lines():
                line = raw_line.strip()
                if not line:
                    continue
                if line.startswith("event:"):
                    ev_name = line[6:].strip()
                    continue
                if not line.startswith("data:"):
                    continue
                try:
                    payload = json.loads(line[5:].strip())
                except ValueError:
                    continue

                if ev_name == "phase" and isinstance(payload, dict):
                    cur_phase = f"{payload.get('phase', '')} {_fmt_ctx(int(payload.get('ctx', 0))) if payload.get('ctx') else ''}".strip()
                    if not use_tty:
                        print(f"[phase] {cur_phase}")
                    _render_frame()
                elif ev_name == "vram_sample" and isinstance(payload, dict):
                    cur_vram_mb = float(payload.get("vram_used_mb") or 0.0)
                    vram_peak_mb = max(vram_peak_mb, cur_vram_mb)
                    _render_frame()
                elif ev_name == "rung_complete" and isinstance(payload, dict):
                    completed_rungs.append(payload)
                    if not use_tty:
                        print(
                            f"[rung] {payload.get('model')} ({payload.get('recipe_label')}) "
                            f"{_fmt_ctx(int(payload.get('target_ctx', 0)))} -> {payload.get('status')} "
                            f"cold={_fmt_ms(payload.get('cold_ttft_ms'))} "
                            f"resume={_fmt_ms(payload.get('total_resume_ms'))} "
                            f"gain={payload.get('speedup_x')}x "
                            f"needles={payload.get('needles_passed')}/{payload.get('needles_total')}"
                        )
                    _render_frame()
                elif ev_name == "done" and isinstance(payload, dict):
                    final_report = KvBenchReport.model_validate(payload)

    if final_report is None:
        print("[splitch bench-kv] Stream ended without final report.", file=sys.stderr)
        return 1

    if out_path.strip():
        p = Path(out_path).expanduser()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(final_report.model_dump(mode="json"), indent=2), encoding="utf-8")
    if timeline_path.strip():
        tp = Path(timeline_path).expanduser()
        tp.parent.mkdir(parents=True, exist_ok=True)
        tp.write_text(json.dumps(final_report.timeline, indent=2), encoding="utf-8")

    print("\n" + format_kv_report_table(final_report))
    return 0 if any(r.status == "ok" for r in final_report.rungs) else 1
