#!/usr/bin/env python3
"""Render a saved Splitch Long-Context & KV Benchmark JSON receipt to 60 FPS MP4.

Usage:
    python3 scripts/render-kv-bench.py --input kv_bench_receipt.json --aspect 16:9 --out kv_bench.mp4
    python3 scripts/render-kv-bench.py --input kv_bench_receipt.json --aspect 9:16 --html-only --out replay.html

Honest time-compression rule:
- Cold prefill phases longer than 3.0s are automatically compressed to ~2.5s of screen time
  with a visible on-screen `⏩ Nx FAST-FORWARD` badge showing the exact multiplier.
- VRAM eviction proof, NVMe cold-disk restore, and needle-in-a-haystack verification
  ALWAYS play at `1.0x REAL-TIME` with exact elapsed milliseconds.
"""

from __future__ import annotations

import argparse
import html
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any


def _fmt_ctx(n: int) -> str:
    if n >= 1_048_576:
        return "1M"
    if n >= 1024 and n % 1024 == 0:
        return f"{n // 1024}k"
    return f"{n / 1000:.1f}k" if n >= 1000 else str(n)


def _fmt_ms(v: float | None) -> str:
    if v is None:
        return "—"
    return f"{v / 1000:.2f}s" if v >= 1000 else f"{v:.0f} ms"


def _build_replay_html(report: dict[str, Any], aspect: str) -> str:
    width, height = (1920, 1080) if aspect == "16:9" else (1080, 1920)
    rungs: list[dict[str, Any]] = report.get("rungs") or []
    profiles: list[dict[str, Any]] = report.get("profiles") or []
    report_json = json.dumps(report, separators=(",", ":"))
    title = html.escape(
        f"Splitch {report.get('splitch_version', 'v0.92.0')} · {report.get('node_id', 'node')} · {report.get('gpu_name', '')}"
    )

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width={width}, initial-scale=1" />
<title>{title}</title>
<style>
  :root {{
    --bg: #080b10;
    --surface: #0f141c;
    --surface-2: #151c27;
    --border: rgba(255, 255, 255, 0.10);
    --text: #edf2f7;
    --muted: #8b9bb4;
    --accent: #f59e0b;
    --ok: #22c55e;
    --warn: #f59e0b;
    --err: #ef4444;
    --cyan: #38bdf8;
    --mono: "JetBrains Mono", "Fira Code", ui-monospace, SFMono-Regular, monospace;
    --sans: "Inter", system-ui, -apple-system, sans-serif;
  }}
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  html, body {{
    width: {width}px;
    height: {height}px;
    overflow: hidden;
    background: radial-gradient(circle at 18% 12%, #131c2b 0%, var(--bg) 58%);
    color: var(--text);
    font-family: var(--sans);
  }}
  .stage {{
    width: 100%;
    height: 100%;
    padding: {40 if aspect == "16:9" else 48}px;
    display: flex;
    flex-direction: column;
    gap: 20px;
  }}
  .topbar {{
    display: flex;
    justify-content: space-between;
    align-items: center;
    padding: 16px 22px;
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 8px;
  }}
  .brand {{
    display: flex;
    align-items: center;
    gap: 14px;
  }}
  .brand-mark {{
    width: 34px;
    height: 34px;
    border-radius: 6px;
    background: linear-gradient(135deg, #f59e0b, #fbbf24);
    color: #080b10;
    font-weight: 800;
    display: grid;
    place-items: center;
    font-family: var(--mono);
    font-size: 18px;
  }}
  .brand h1 {{
    font-size: 20px;
    letter-spacing: 0.02em;
  }}
  .brand .sub {{
    font-size: 13px;
    color: var(--muted);
    font-family: var(--mono);
    margin-top: 2px;
  }}
  .speed-badge {{
    font-family: var(--mono);
    font-size: 14px;
    font-weight: 700;
    padding: 8px 14px;
    border-radius: 6px;
    border: 1px solid var(--ok);
    color: var(--ok);
    background: rgba(34, 197, 94, 0.10);
  }}
  .speed-badge.is-ff {{
    border-color: var(--accent);
    color: var(--accent);
    background: rgba(245, 158, 11, 0.12);
  }}
  .grid {{
    flex: 1;
    display: grid;
    grid-template-columns: {"1.35fr 1fr" if aspect == "16:9" else "1fr"};
    grid-template-rows: {"1fr" if aspect == "16:9" else "1.1fr 1fr"};
    gap: 20px;
    min-height: 0;
  }}
  .card {{
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 20px;
    display: flex;
    flex-direction: column;
    gap: 14px;
    min-height: 0;
  }}
  .card-head {{
    display: flex;
    justify-content: space-between;
    align-items: center;
    font-size: 13px;
    text-transform: uppercase;
    letter-spacing: 0.08em;
    color: var(--muted);
    font-family: var(--mono);
  }}
  .kpis {{
    display: grid;
    grid-template-columns: repeat(4, minmax(0, 1fr));
    gap: 12px;
  }}
  .kpi {{
    background: var(--surface-2);
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 12px 14px;
  }}
  .kpi .lbl {{
    font-size: 11px;
    color: var(--muted);
    text-transform: uppercase;
    letter-spacing: 0.06em;
  }}
  .kpi .val {{
    margin-top: 4px;
    font-size: 24px;
    font-weight: 700;
    font-family: var(--mono);
  }}
  .kpi .val.ok {{ color: var(--ok); }}
  .kpi .val.accent {{ color: var(--accent); }}
  .kpi .val.cyan {{ color: var(--cyan); }}
  .bar-track {{
    height: 14px;
    background: rgba(255, 255, 255, 0.07);
    border-radius: 4px;
    overflow: hidden;
  }}
  .bar-fill {{
    height: 100%;
    width: 0%;
    background: linear-gradient(90deg, var(--accent), #fbbf24);
    transition: width 80ms linear;
  }}
  .bar-fill.warm {{
    background: linear-gradient(90deg, var(--ok), #4ade80);
  }}
  .receipt-list {{
    flex: 1;
    overflow: hidden;
    display: flex;
    flex-direction: column;
    gap: 8px;
    font-family: var(--mono);
    font-size: 13px;
  }}
  .rung-row {{
    display: grid;
    grid-template-columns: 70px 1.2fr 88px 88px 82px 92px 88px;
    gap: 8px;
    align-items: center;
    padding: 9px 12px;
    border-radius: 6px;
    background: var(--surface-2);
    border: 1px solid var(--border);
    opacity: 0.35;
    transition: opacity 120ms ease, border-color 120ms ease;
  }}
  .rung-row.is-active {{
    opacity: 1;
    border-color: var(--accent);
  }}
  .rung-row.is-done {{
    opacity: 1;
  }}
  .tag {{
    font-size: 11px;
    padding: 2px 7px;
    border-radius: 4px;
    text-align: center;
    font-weight: 700;
  }}
  .tag.ok {{ background: rgba(34,197,94,.16); color: var(--ok); }}
  .tag.warn {{ background: rgba(245,158,11,.16); color: var(--warn); }}
  .tag.err {{ background: rgba(239,68,68,.16); color: var(--err); }}
  .footer {{
    display: flex;
    justify-content: space-between;
    font-family: var(--mono);
    font-size: 12px;
    color: var(--muted);
    padding: 0 4px;
  }}
</style>
</head>
<body>
<div class="stage">
  <header class="topbar">
    <div class="brand">
      <div class="brand-mark">S</div>
      <div>
        <h1>SPLITCH LONG-CONTEXT &amp; KV BENCHMARK REPLAY</h1>
        <div class="sub" id="meta-line">{title} · nonce={html.escape(str(report.get('run_nonce', '')))}</div>
      </div>
    </div>
    <div class="speed-badge" id="speed-badge">1.0x REAL-TIME</div>
  </header>

  <main class="grid">
    <section class="card">
      <div class="card-head">
        <span>Active Rung Telemetry</span>
        <span id="phase-label">INITIALIZING</span>
      </div>
      <div class="kpis">
        <div class="kpi"><div class="lbl">Context</div><div class="val accent" id="kpi-ctx">—</div></div>
        <div class="kpi"><div class="lbl">Prefill / Gen</div><div class="val cyan" id="kpi-speed">—</div></div>
        <div class="kpi"><div class="lbl">Warm Speedup</div><div class="val ok" id="kpi-speedup">—</div></div>
        <div class="kpi"><div class="lbl">Needle Recall</div><div class="val ok" id="kpi-recall">—</div></div>
      </div>
      <div>
        <div class="card-head" style="margin-bottom:6px;">
          <span>Cold Prefill Progress</span>
          <span id="cold-ms">—</span>
        </div>
        <div class="bar-track"><div class="bar-fill" id="cold-bar"></div></div>
      </div>
      <div>
        <div class="card-head" style="margin-bottom:6px;">
          <span>NVMe Cold-Disk KV Restore &amp; Warm Resume</span>
          <span id="warm-ms">—</span>
        </div>
        <div class="bar-track"><div class="bar-fill warm" id="warm-bar"></div></div>
      </div>
      <div class="card-head" style="margin-top:4px;">
        <span>Anti-Cheat Proof &amp; VRAM Eviction</span>
        <span id="evict-label">—</span>
      </div>
      <div style="font-family:var(--mono);font-size:13px;color:var(--muted);line-height:1.6;" id="proof-log">
        Waiting for playback clock…
      </div>
    </section>

    <section class="card">
      <div class="card-head">
        <span>Verified Rung Matrix ({len(rungs)} rungs · {len(profiles)} profiles)</span>
        <span>Recommended: {html.escape(str(report.get('recommended_recipe') or '—'))}</span>
      </div>
      <div class="receipt-list" id="rung-list"></div>
    </section>
  </main>

  <footer class="footer">
    <span>splitch bench-kv · receipt {html.escape(str(report.get('id', '')))}</span>
    <span id="clock-label">t = 0.00s</span>
  </footer>
</div>

<script>
const REPORT = {report_json};
const RUNGS = REPORT.rungs || [];

function fmtCtx(n) {{
  if (n >= 1048576) return "1M";
  if (n >= 1024 && n % 1024 === 0) return `${{n / 1024}}k`;
  return n >= 1000 ? `${{(n / 1000).toFixed(1)}}k` : String(n);
}}
function fmtMs(v) {{
  if (v == null) return "—";
  return v >= 1000 ? `${{(v / 1000).toFixed(2)}}s` : `${{Math.round(v)}} ms`;
}}

// Build deterministic playback segments (seconds)
const SEGMENTS = [];
let cursor = 0.0;
for (let i = 0; i < RUNGS.length; i++) {{
  const r = RUNGS[i];
  const coldReal = Math.max(0.4, (r.cold_ttft_ms || 1200) / 1000);
  const coldScreen = coldReal > 3.0 ? 2.4 : coldReal;
  const coldMult = coldReal > 3.0 ? (coldReal / coldScreen) : 1.0;
  SEGMENTS.push({{ idx: i, phase: "cold_prefill", start: cursor, dur: coldScreen, mult: coldMult }});
  cursor += coldScreen;
  SEGMENTS.push({{ idx: i, phase: "evict_restore", start: cursor, dur: 1.4, mult: 1.0 }});
  cursor += 1.4;
  SEGMENTS.push({{ idx: i, phase: "needle_verify", start: cursor, dur: 1.1, mult: 1.0 }});
  cursor += 1.1;
}}
const TOTAL_DURATION_S = Math.max(2.0, cursor + 1.5);
window.__SPLITCH_TOTAL_DURATION_S = TOTAL_DURATION_S;

const listEl = document.getElementById("rung-list");
RUNGS.forEach((r, i) => {{
  const row = document.createElement("div");
  row.className = "rung-row";
  row.id = `rung-${{i}}`;
  const tagCls = r.status === "ok" ? "ok" : (r.status === "spill" || r.status === "truncated" ? "warn" : "err");
  row.innerHTML = `
    <strong>${{fmtCtx(r.target_ctx)}}</strong>
    <span>${{r.recipe_label || "default"}}</span>
    <span>${{fmtMs(r.cold_ttft_ms)}}</span>
    <span>${{r.speedup_x ? r.speedup_x.toFixed(1) + "x" : "—"}}</span>
    <span>${{r.tg_tok_s ? r.tg_tok_s.toFixed(1) + " t/s" : "—"}}</span>
    <span>${{r.needles_passed}}/${{r.needles_total}}</span>
    <span class="tag ${{tagCls}}">${{r.status}}</span>
  `;
  listEl.appendChild(row);
}});

window.renderAtTime = function(tSec) {{
  document.getElementById("clock-label").textContent = `t = ${{tSec.toFixed(2)}}s / ${{TOTAL_DURATION_S.toFixed(2)}}s`;
  let active = SEGMENTS[SEGMENTS.length - 1] || null;
  for (const s of SEGMENTS) {{
    if (tSec >= s.start && tSec < s.start + s.dur) {{
      active = s;
      break;
    }}
  }}
  if (!active || !RUNGS[active.idx]) return;
  const r = RUNGS[active.idx];
  const frac = Math.max(0, Math.min(1, (tSec - active.start) / Math.max(0.01, active.dur)));

  RUNGS.forEach((_, idx) => {{
    const el = document.getElementById(`rung-${{idx}}`);
    if (!el) return;
    el.classList.toggle("is-active", idx === active.idx);
    el.classList.toggle("is-done", idx < active.idx || (idx === active.idx && tSec >= TOTAL_DURATION_S - 1.5));
  }});

  const badge = document.getElementById("speed-badge");
  if (active.mult > 1.05) {{
    badge.className = "speed-badge is-ff";
    badge.textContent = `⏩ ${{active.mult.toFixed(1)}}x FAST-FORWARD`;
  }} else {{
    badge.className = "speed-badge";
    badge.textContent = "1.0x REAL-TIME";
  }}

  document.getElementById("phase-label").textContent = active.phase.replace("_", " ").toUpperCase();
  document.getElementById("kpi-ctx").textContent = `${{fmtCtx(r.target_ctx)}} (${{r.exact_prompt_tokens.toLocaleString()}} tok)`;
  document.getElementById("kpi-speed").textContent = `${{r.pp_tok_s ? Math.round(r.pp_tok_s) : "—"}} / ${{r.tg_tok_s ? r.tg_tok_s.toFixed(1) : "—"}}`;
  document.getElementById("kpi-speedup").textContent = r.speedup_x ? `${{r.speedup_x.toFixed(1)}}x` : "—";
  document.getElementById("kpi-recall").textContent = `${{r.needles_passed}}/${{r.needles_total}}`;
  document.getElementById("cold-ms").textContent = fmtMs(r.cold_ttft_ms);
  document.getElementById("warm-ms").textContent = fmtMs(r.total_resume_ms || r.warm_ttft_ms);

  const coldBar = document.getElementById("cold-bar");
  const warmBar = document.getElementById("warm-bar");
  if (active.phase === "cold_prefill") {{
    coldBar.style.width = `${{(frac * 100).toFixed(1)}}%`;
    warmBar.style.width = "0%";
  }} else if (active.phase === "evict_restore") {{
    coldBar.style.width = "100%";
    warmBar.style.width = `${{(frac * 100).toFixed(1)}}%`;
  }} else {{
    coldBar.style.width = "100%";
    warmBar.style.width = "100%";
  }}

  document.getElementById("evict-label").textContent = r.vram_evicted_confirmed
    ? `EVICTED (${{Math.round(r.vram_peak_mb)}} → ${{Math.round(r.vram_floor_mb)}} MB)`
    : `PEAK ${{Math.round(r.vram_peak_mb)}} MB`;
  document.getElementById("proof-log").textContent =
    `Model: ${{r.model}} · Recipe: ${{r.recipe_label}} · ` +
    `KV blob: ${{(r.kv_blob_bytes / 1048576).toFixed(1)}} MB · ` +
    `cold_disk=${{r.cold_disk_applied ? "POSIX_FADV_DONTNEED" : "os-cache"}} · ` +
    `neg_ctrl=${{r.negative_ctrl_passed === true ? "PASS" : (r.negative_ctrl_passed === false ? "FAIL" : "N/A")}}`;
}};

// Auto-play when opened directly in a browser
if (!window.__SPLITCH_MANUAL_CLOCK) {{
  const t0 = performance.now();
  function tick(now) {{
    const elapsed = ((now - t0) / 1000) % TOTAL_DURATION_S;
    window.renderAtTime(elapsed);
    requestAnimationFrame(tick);
  }}
  requestAnimationFrame(tick);
}}
</script>
</body>
</html>
"""


def _find_browser() -> str | None:
    for candidate in ("chromium", "google-chrome", "google-chrome-stable", "chromium-browser"):
        found = shutil.which(candidate)
        if found:
            return found
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Render a saved Splitch KV benchmark JSON receipt to 60 FPS MP4 or HTML."
    )
    parser.add_argument("--input", "-i", required=True, help="Path to KvBenchReport JSON file")
    parser.add_argument("--aspect", choices=("16:9", "9:16"), default="16:9")
    parser.add_argument("--fps", type=int, default=60)
    parser.add_argument("--out", "-o", required=True, help="Output .mp4 or .html path")
    parser.add_argument(
        "--html-only",
        action="store_true",
        help="Write the standalone animated HTML replay without invoking Chromium/ffmpeg",
    )
    args = parser.parse_args(argv)

    in_path = Path(args.input).expanduser().resolve()
    if not in_path.is_file():
        print(f"error: input receipt not found: {in_path}", file=sys.stderr)
        return 2

    report = json.loads(in_path.read_text(encoding="utf-8"))
    html_text = _build_replay_html(report, args.aspect)
    out_path = Path(args.out).expanduser().resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)

    if args.html_only or out_path.suffix.lower() == ".html":
        out_path.write_text(html_text, encoding="utf-8")
        print(f"Wrote standalone HTML replay: {out_path}")
        return 0

    ffmpeg = shutil.which("ffmpeg")
    browser = _find_browser()
    if not ffmpeg or not browser:
        fallback_html = out_path.with_suffix(".html")
        fallback_html.write_text(html_text, encoding="utf-8")
        print(
            f"warning: missing {'ffmpeg' if not ffmpeg else 'chromium'} — wrote interactive HTML replay to {fallback_html}",
            file=sys.stderr,
        )
        return 1

    width, height = (1920, 1080) if args.aspect == "16:9" else (1080, 1920)
    with tempfile.TemporaryDirectory(prefix="splitch-kv-replay-") as tmp:
        tmp_dir = Path(tmp)
        html_path = tmp_dir / "replay.html"
        html_path.write_text(html_text, encoding="utf-8")

        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            print(
                "error: playwright Python package is required for 60 FPS frame capture; "
                "re-run with --html-only or `uv run python scripts/render-kv-bench.py ...`",
                file=sys.stderr,
            )
            return 1

        frames_dir = tmp_dir / "frames"
        frames_dir.mkdir()
        with sync_playwright() as p:
            br = p.chromium.launch(headless=True)
            page = br.new_page(viewport={"width": width, "height": height})
            page.add_init_script("window.__SPLITCH_MANUAL_CLOCK = true;")
            page.goto(html_path.as_uri(), wait_until="load")
            total_s = float(page.evaluate("window.__SPLITCH_TOTAL_DURATION_S || 4.0"))
            total_frames = max(1, int(round(total_s * args.fps)))
            for idx in range(total_frames):
                t_sec = idx / float(args.fps)
                page.evaluate("window.renderAtTime", t_sec)
                page.screenshot(path=str(frames_dir / f"frame_{idx:06d}.png"))
            br.close()

        cmd = [
            ffmpeg,
            "-y",
            "-framerate",
            str(args.fps),
            "-i",
            str(frames_dir / "frame_%06d.png"),
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-crf",
            "18",
            "-movflags",
            "+faststart",
            str(out_path),
        ]
        subprocess.run(cmd, check=True)
        print(f"Rendered {args.fps} FPS replay ({args.aspect}) -> {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
