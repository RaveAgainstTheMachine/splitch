function fmtTokens(n: number): string {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}k`;
  return String(n);
}

/**
 * Clean horizontal context window usage meter built on native <progress>.
 * Replaces the cramped 32px circular ring with a legible tabular percentage,
 * token breakdown, and semantic ok/warn/err bar.
 */
export function ContextRing({
  usedTokens,
  maxTokens,
  estimated = false
}: {
  usedTokens: number;
  maxTokens: number;
  estimated?: boolean;
}) {
  const safeMax = Math.max(1024, maxTokens);
  const pct = Math.min(100, Math.max(0, Math.round((usedTokens / safeMax) * 100)));
  const tone = pct >= 90 ? "err" : pct >= 70 ? "warn" : "ok";
  const valueText = `${estimated ? "~" : ""}${fmtTokens(usedTokens)} of ${fmtTokens(safeMax)} tokens (${pct}%)`;

  return (
    <div className="ctx-meter-card" title={`Context window: ${valueText}`}>
      <div className="ctx-meter-card__row">
        <span className="ctx-meter-card__label">Context Window</span>
        <span className="ctx-meter-card__stats">
          <span className="ctx-meter-card__tokens muted">
            {estimated ? "~" : ""}
            {fmtTokens(usedTokens)} / {fmtTokens(safeMax)} tokens
          </span>
          <span className={`ctx-meter-card__pct ctx-meter-card__pct--${tone}`}>
            {pct}%
          </span>
        </span>
      </div>
      <progress
        value={pct}
        max={100}
        aria-label="Context window usage"
        aria-valuetext={valueText}
        className={`ctx-bar ctx-bar--${tone}`}
      />
    </div>
  );
}
