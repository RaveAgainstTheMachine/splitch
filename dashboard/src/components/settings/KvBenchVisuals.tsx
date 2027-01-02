import { CheckCircle2, Cpu, Layers, TrendingUp } from "lucide-react";
import type { KvBenchProfileSummary, KvBenchReport, KvBenchRungResult, KvVramSample } from "../../types";
import { truncateMiddle } from "../../utils/paths";

export type KvBenchVisualMode = "all" | "live" | "curves" | "matrix";

function fmtCtx(n: number): string {
  if (n >= 1048576 && n % 1048576 === 0) return `${n / 1048576}M`;
  if (n >= 1024 && n % 1024 === 0) return `${n / 1024}k`;
  return String(n);
}

function fmtMs(ms: number | null): string {
  if (ms === null || ms === undefined) return "—";
  return ms >= 1000 ? `${(ms / 1000).toFixed(2)}s` : `${Math.round(ms)}ms`;
}

function statusPillClass(status: KvBenchRungResult["status"]): string {
  if (status === "ok") return "pill--ok";
  if (status === "spill" || status === "truncated" || status === "skipped_ctx_limit") return "pill--warn";
  return "pill--err";
}

function statusPillLabel(status: KvBenchRungResult["status"]): string {
  switch (status) {
    case "ok":
      return "OK";
    case "skipped_ctx_limit":
      return "CTX LIMIT";
    case "recall_collapse":
      return "COLLAPSE";
    case "truncated":
      return "TRUNCATED";
    case "spill":
      return "RAM SPILL";
    case "oom":
      return "OOM";
    default:
      return "ERROR";
  }
}

export function KvBenchVisuals({
  viewMode,
  phaseLabel,
  vramSamples,
  rungs,
  profiles,
  report,
  onApplyWinningConfig
}: {
  viewMode: KvBenchVisualMode;
  phaseLabel: string;
  vramSamples: KvVramSample[];
  rungs: KvBenchRungResult[];
  profiles: KvBenchProfileSummary[];
  report: KvBenchReport | null;
  onApplyWinningConfig?: (profile: KvBenchProfileSummary) => void;
}) {
  const latestRung =
    [...rungs].reverse().find((r) => r.status !== "skipped_ctx_limit" && r.exact_prompt_tokens > 0) ??
    (rungs.length > 0 ? rungs[rungs.length - 1] : null);

  // ── Live Telemetry & VRAM Cliff ──
  const totalBlocks = 72;
  const needleIndices = new Map<number, { ok: boolean }>();
  if (latestRung) {
    for (const n of latestRung.needles) {
      const idx = Math.max(0, Math.min(totalBlocks - 1, Math.round((n.depth_pct / 100) * (totalBlocks - 1))));
      needleIndices.set(idx, { ok: n.matched });
    }
  }
  const effectiveVramSamples: KvVramSample[] =
    vramSamples.length > 1
      ? vramSamples
      : latestRung && latestRung.vram_peak_mb > 0
        ? [
            { t_ms: 0, vram_used_mb: latestRung.vram_floor_mb || latestRung.vram_peak_mb * 0.2, gpu_util_pct: 0, phase: "start" },
            { t_ms: 1, vram_used_mb: latestRung.vram_peak_mb, gpu_util_pct: 95, phase: "cold_done" },
            { t_ms: 2, vram_used_mb: latestRung.vram_floor_mb, gpu_util_pct: 0, phase: "evicted" },
            { t_ms: 3, vram_used_mb: latestRung.vram_peak_mb, gpu_util_pct: 60, phase: "restored" }
          ]
        : vramSamples;
  const maxVram = Math.max(
    4096,
    ...effectiveVramSamples.map((s) => s.vram_used_mb),
    latestRung?.vram_peak_mb ?? 0
  );
  const vramPolyPoints = effectiveVramSamples
    .slice(-80)
    .map((s, i, arr) => {
      const x = arr.length > 1 ? 54 + (i / (arr.length - 1)) * 726 : 54;
      const y = 195 - (s.vram_used_mb / maxVram) * 165;
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    })
    .join(" ");

  const liveSection = (
    <div className="bkv-stage" data-testid="bkv-view-live">
      <div className="bkv-card">
        <div className="bkv-card__head">
          <span className="bkv-card__title">
            <Layers size={12} aria-hidden="true" /> Memory Ribbon &amp; Wall-Clock Gain
          </span>
          <span className="pill pill--accent">{phaseLabel || "IDLE"}</span>
        </div>

        <div className="bkv-hero-row">
          <div className="bkv-hero-num">
            {latestRung?.speedup_x ? `${latestRung.speedup_x.toFixed(1)}x` : latestRung ? fmtMs(latestRung.cold_ttft_ms) : "—"}
          </div>
          <div className="muted" style={{ fontSize: "0.78rem" }}>
            {latestRung
              ? `Cold ${fmtMs(latestRung.cold_ttft_ms)} → Resume ${fmtMs(latestRung.total_resume_ms)} (${latestRung.exact_prompt_tokens.toLocaleString()} exact tok)`
              : "Start a sweep to visualize live token prefill, VRAM eviction & cold NVMe restore."}
          </div>
        </div>

        <div className="bkv-ribbon" aria-label="Token context memory ribbon">
          {Array.from({ length: totalBlocks }).map((_, i) => {
            const nd = needleIndices.get(i);
            let cls = "bkv-ribbon__cell";
            if (nd) cls += nd.ok ? " bkv-ribbon__cell--needle-ok" : " bkv-ribbon__cell--needle-fail";
            else if (latestRung?.status === "ok" && latestRung.kv_supported) cls += " bkv-ribbon__cell--kv";
            else if (latestRung) cls += " bkv-ribbon__cell--cold";
            return <span key={i} className={cls} />;
          })}
        </div>

        <div className="bkv-needle-grid">
          {(latestRung?.needles ?? [
            { depth_pct: 10, expected: "10% needle", matched: false },
            { depth_pct: 50, expected: "50% needle", matched: false },
            { depth_pct: 90, expected: "90% needle", matched: false }
          ]).map((n) => (
            <div
              key={n.depth_pct}
              className={`bkv-needle ${latestRung ? (n.matched ? "bkv-needle--ok" : "bkv-needle--err") : ""}`}
            >
              <span className="muted">{n.depth_pct}% depth</span>
              <strong>{n.expected}</strong>
              <span>{latestRung ? (n.matched ? "EXACT ✓" : "MISS ✗") : "pending"}</span>
            </div>
          ))}
          <div
            className={`bkv-needle ${
              latestRung?.negative_ctrl_passed === true
                ? "bkv-needle--ok"
                : latestRung?.negative_ctrl_passed === false
                  ? "bkv-needle--err"
                  : ""
            }`}
          >
            <span className="muted">NO-KV CTRL</span>
            <strong>UNLOADED</strong>
            <span>
              {latestRung?.negative_ctrl_passed === true
                ? "NO LEAK ✓"
                : latestRung?.negative_ctrl_passed === false
                  ? "LEAKED ✗"
                  : "pending"}
            </span>
          </div>
        </div>
      </div>

      <div className="bkv-card">
        <div className="bkv-card__head">
          <span className="bkv-card__title">
            <Cpu size={12} aria-hidden="true" /> Live GPU VRAM Cliff &amp; Disk Proof
          </span>
          <span className={`pill ${latestRung?.vram_evicted_confirmed ? "pill--ok" : ""}`}>
            {latestRung?.vram_evicted_confirmed ? "VRAM Evicted ✓" : "Awaiting Eviction"}
          </span>
        </div>

        <div className="bkv-svg-wrap">
          <svg viewBox="0 0 800 215" className="bkv-svg" role="img" aria-label="GPU VRAM telemetry waveform">
            <line x1="54" y1="30" x2="780" y2="30" stroke="var(--border)" strokeDasharray="4 4" />
            <line x1="54" y1="112" x2="780" y2="112" stroke="var(--border)" strokeDasharray="4 4" />
            <line x1="54" y1="195" x2="780" y2="195" stroke="var(--border)" />
            <text x="48" y="34" fill="var(--text-muted)" fontSize="11" textAnchor="end">
              {(maxVram / 1024).toFixed(0)} GB
            </text>
            <text x="48" y="116" fill="var(--text-muted)" fontSize="11" textAnchor="end">
              {(maxVram / 2048).toFixed(0)} GB
            </text>
            <text x="48" y="199" fill="var(--text-muted)" fontSize="11" textAnchor="end">
              0 GB
            </text>
            {vramPolyPoints && (
              <polyline
                fill="none"
                stroke="var(--accent)"
                strokeWidth="2.6"
                points={vramPolyPoints}
              />
            )}
          </svg>
        </div>

        <div className="probe-list">
          <div className="probe-row">
            <span className="muted">VRAM Cliff</span>
            <code>
              {latestRung
                ? `${(latestRung.vram_peak_mb / 1024).toFixed(1)} GB → ${(latestRung.vram_floor_mb / 1024).toFixed(1)} GB`
                : "—"}
            </code>
            <span className={`pill ${latestRung?.cold_disk_applied ? "pill--ok" : ""}`}>
              {latestRung?.cold_disk_applied ? "COLD NVMe (fadvise)" : "OS Page Cache"}
            </span>
          </div>
          <div className="probe-row">
            <span className="muted">KV Snapshot</span>
            <code>
              {latestRung?.kv_blob_bytes
                ? `${(latestRung.kv_blob_bytes / 1024 ** 3).toFixed(2)} GB`
                : "—"}
            </code>
            <span className="muted">
              {latestRung?.nvme_read_mb_s ? `${latestRung.nvme_read_mb_s.toFixed(0)} MB/s read` : ""}
            </span>
          </div>
        </div>
      </div>
    </div>
  );

  // ── Scaling & Break-Even Curves ──
  const valid = rungs.filter((r) => r.cold_ttft_ms !== null);
  const maxMs = Math.max(1000, ...valid.map((r) => r.cold_ttft_ms ?? 0));
  const maxTg = Math.max(10, ...valid.map((r) => r.tg_tok_s ?? 0));
  const xFor = (i: number) => (valid.length > 1 ? 82 + (i / (valid.length - 1)) * 796 : 480);
  const coldPts = valid
    .map((r, i) => `${xFor(i).toFixed(1)},${(215 - ((r.cold_ttft_ms ?? 0) / maxMs) * 180).toFixed(1)}`)
    .join(" ");
  const kvPts = valid
    .map((r, i) => `${xFor(i).toFixed(1)},${(215 - ((r.total_resume_ms ?? r.cold_ttft_ms ?? 0) / maxMs) * 180).toFixed(1)}`)
    .join(" ");
  const tgPts = valid
    .map((r, i) => `${xFor(i).toFixed(1)},${(215 - ((r.tg_tok_s ?? 0) / maxTg) * 180).toFixed(1)}`)
    .join(" ");

  const curvesSection = (
    <div className="bkv-card" data-testid="bkv-view-curves">
      <div className="bkv-card__head">
        <span className="bkv-card__title">
          <TrendingUp size={12} aria-hidden="true" /> Scaling &amp; Break-Even Curves (Cold Prefill vs NVMe Resume + Decode Decay)
        </span>
        <span className="muted" style={{ fontSize: "0.76rem" }}>
          {valid.length} measured rung(s)
        </span>
      </div>
      <div className="bkv-svg-wrap">
        <svg viewBox="0 0 960 255" className="bkv-svg bkv-svg--tall" role="img" aria-label="Long-context scaling curve">
          <line x1="68" y1="35" x2="892" y2="35" stroke="var(--border)" strokeDasharray="4 4" />
          <line x1="68" y1="125" x2="892" y2="125" stroke="var(--border)" strokeDasharray="4 4" />
          <line x1="68" y1="215" x2="892" y2="215" stroke="var(--border)" />
          <text x="60" y="39" fill="var(--warn)" fontSize="11" textAnchor="end">{fmtMs(maxMs)}</text>
          <text x="60" y="129" fill="var(--text-muted)" fontSize="11" textAnchor="end">{fmtMs(maxMs / 2)}</text>
          <text x="60" y="219" fill="var(--text-muted)" fontSize="11" textAnchor="end">0</text>
          <text x="900" y="39" fill="var(--accent)" fontSize="11" textAnchor="start">{maxTg.toFixed(0)} t/s</text>
          <text x="900" y="129" fill="var(--text-muted)" fontSize="11" textAnchor="start">{(maxTg / 2).toFixed(0)} t/s</text>
          <text x="900" y="219" fill="var(--text-muted)" fontSize="11" textAnchor="start">0 t/s</text>
          {coldPts && <polyline fill="none" stroke="var(--warn)" strokeWidth="2.8" points={coldPts} />}
          {kvPts && <polyline fill="none" stroke="var(--ok)" strokeWidth="2.8" points={kvPts} />}
          {tgPts && <polyline fill="none" stroke="var(--accent)" strokeWidth="2.2" strokeDasharray="6 4" points={tgPts} />}
          {valid.map((r, i) => {
            const x = xFor(i);
            const yCold = 215 - ((r.cold_ttft_ms ?? 0) / maxMs) * 180;
            const yKv = 215 - ((r.total_resume_ms ?? r.cold_ttft_ms ?? 0) / maxMs) * 180;
            const yTg = 215 - ((r.tg_tok_s ?? 0) / maxTg) * 180;
            return (
              <g key={`${r.model}-${r.recipe_label}-${r.target_ctx}-${i}`}>
                <circle cx={x} cy={yCold} r="4.5" fill="var(--warn)" />
                <text x={x} y={Math.max(16, yCold - 10)} fill="var(--warn)" fontSize="11" fontWeight="600" textAnchor="middle">
                  {fmtMs(r.cold_ttft_ms)}
                </text>
                <circle cx={x} cy={yKv} r="4.5" fill="var(--ok)" />
                <text x={x} y={Math.min(208, yKv - 9)} fill="var(--ok)" fontSize="11" fontWeight="600" textAnchor="middle">
                  {fmtMs(r.total_resume_ms ?? r.warm_ttft_ms)}
                </text>
                {r.tg_tok_s !== null && (
                  <>
                    <circle cx={x} cy={yTg} r="4" fill="var(--accent)" />
                    <text x={x} y={Math.max(26, yTg + 16)} fill="var(--accent)" fontSize="11" fontWeight="600" textAnchor="middle">
                      {r.tg_tok_s.toFixed(1)} t/s
                    </text>
                  </>
                )}
                <text x={x} y="240" fill="var(--text-muted)" fontSize="12" fontWeight="600" textAnchor="middle">
                  {fmtCtx(r.target_ctx)}
                </text>
              </g>
            );
          })}
        </svg>
      </div>
      <div className="row-actions">
        <span className="pill pill--warn">Cold Prefill (ms)</span>
        <span className="pill pill--ok">NVMe KV Resume + TTFT (ms)</span>
        <span className="pill pill--accent">Decode TG tok/s (dashed)</span>
      </div>
    </div>
  );

  // ── Node x Engine x Model x KV Decision Matrix ──
  const winner = profiles.find((p) => p.max_fit_ctx > 0 && p.recall_pct >= 90) ?? profiles[0] ?? null;

  const matrixSection = (
    <div className="settings-stack" data-testid="bkv-view-matrix">
      {winner && (
        <div className="bkv-winner-bar">
          <div>
            <strong>
              <CheckCircle2 size={13} aria-hidden="true" /> Recommended Config:{" "}
              <code>{report?.recommended_recipe || `${winner.model} (${winner.recipe_label})`}</code>
            </strong>
            <div className="muted" style={{ fontSize: "0.76rem" }}>
              Max fit {fmtCtx(winner.max_fit_ctx)} · Recall {winner.recall_pct.toFixed(0)}% ·{" "}
              {winner.tg_tok_s.toFixed(1)} tg t/s · {winner.kv_mb_per_1k_tokens.toFixed(1)} MB/1k KV
            </div>
          </div>
          {onApplyWinningConfig && winner.recipe_label.includes("/") && (
            <button
              type="button"
              className="btn btn--sm btn--accent"
              onClick={() => onApplyWinningConfig(winner)}
            >
              Apply Winning Config to Node
            </button>
          )}
        </div>
      )}

      <div className="table-wrapper table-wrapper--fit">
        <table className="data-table bkv-matrix-table">
          <colgroup>
            <col style={{ width: "23%" }} />
            <col style={{ width: "13%" }} />
            <col style={{ width: "7%" }} />
            <col style={{ width: "9%" }} />
            <col style={{ width: "9%" }} />
            <col style={{ width: "7%" }} />
            <col style={{ width: "11%" }} />
            <col style={{ width: "9%" }} />
            <col style={{ width: "12%" }} />
          </colgroup>
          <thead>
            <tr>
              <th scope="col">Model</th>
              <th scope="col">KV Recipe</th>
              <th scope="col">Ctx</th>
              <th scope="col">Cold</th>
              <th scope="col">Resume</th>
              <th scope="col">Gain</th>
              <th scope="col">PP / TG</th>
              <th scope="col">Needles</th>
              <th scope="col">Status</th>
            </tr>
          </thead>
          <tbody>
            {rungs.length === 0 ? (
              <tr>
                <td colSpan={9} className="muted">
                  No long-context rungs measured yet. Choose a preset above and click Run Sweep.
                </td>
              </tr>
            ) : (
              rungs.map((r, idx) => (
                <tr key={`${r.model}-${r.recipe_label}-${r.target_ctx}-${idx}`}>
                  <th scope="row" title={r.model}>
                    <code className="code-truncate">{truncateMiddle(r.model, 26)}</code>
                  </th>
                  <td>
                    <code>{r.recipe_label || "current"}</code>
                  </td>
                  <td>{fmtCtx(r.target_ctx)}</td>
                  <td>{fmtMs(r.cold_ttft_ms)}</td>
                  <td>{fmtMs(r.total_resume_ms)}</td>
                  <td>
                    <strong>{r.speedup_x ? `${r.speedup_x.toFixed(1)}x` : "—"}</strong>
                  </td>
                  <td>
                    {r.pp_tok_s ? Math.round(r.pp_tok_s) : "—"} / {r.tg_tok_s ? r.tg_tok_s.toFixed(1) : "—"}
                  </td>
                  <td>
                    {r.needles_total ? `${r.needles_passed}/${r.needles_total}` : "—"}
                  </td>
                  <td className="bkv-col-status" title={r.error || r.status}>
                    <span className={`pill ${statusPillClass(r.status)}`}>{statusPillLabel(r.status)}</span>
                  </td>
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>
    </div>
  );

  if (viewMode === "live") return liveSection;
  if (viewMode === "curves") return curvesSection;
  if (viewMode === "matrix") return matrixSection;

  return (
    <div className="settings-stack" data-testid="bkv-view-all">
      {liveSection}
      <div className="bkv-workbench-bottom">
        {curvesSection}
        {matrixSection}
      </div>
    </div>
  );
}
