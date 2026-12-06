import { useState } from "react";
import { CheckCircle2, CircleSlash, ShieldCheck } from "lucide-react";
import type { RulesAuditSnapshot } from "../../types";

export interface RulesGuardPopoverProps {
  audit: RulesAuditSnapshot | null;
  onRefresh?: () => void;
}

export function RulesGuardPopover({ audit, onRefresh }: RulesGuardPopoverProps) {
  const [open, setOpen] = useState(false);

  const srcCount = audit?.sources.length ?? 0;
  const enforcedCount = audit?.guardrails.filter((g) => g.enforced).length ?? 0;
  const totalGuards = audit?.guardrails.length ?? 0;

  return (
    <div className="rules-guard-anchor">
      <button
        type="button"
        className={`btn btn--sm rules-guard-btn ${open ? "btn--accent" : "btn--ghost"}`}
        aria-expanded={open}
        aria-label="Prompt rules and runtime guardrails"
        title={
          audit
            ? `${srcCount} rule source(s) injected (~${audit.total_rule_tokens} tok) • ${enforcedCount}/${totalGuards} runtime guardrails enforced`
            : "Inspect injected prompt rules & runtime guardrails"
        }
        onClick={() => {
          const next = !open;
          setOpen(next);
          if (next && onRefresh) onRefresh();
        }}
      >
        <ShieldCheck size={13} aria-hidden="true" />
        <span>{srcCount > 0 ? `Rules (${srcCount})` : "Rules"}</span>
      </button>

      {open && (
        <div
          className="rules-guard-popover"
          role="dialog"
          aria-label="Rules and Guardrails Proof"
        >
          <div className="rules-guard__section">
            <div className="rules-guard__head">
              <strong>Injected Prompt Rules</strong>
              <span className="muted">
                {audit ? `~${audit.total_rule_tokens} tok` : "loading…"}
              </span>
            </div>
            {audit && audit.sources.length > 0 ? (
              <ul className="rules-guard__list">
                {audit.sources.map((s) => (
                  <li key={s.id} className="rules-guard__item">
                    <div className="rules-guard__item-top">
                      <span className="rules-guard__label">{s.label}</span>
                      <span className="rules-guard__meta">
                        <span>{s.scope}</span>
                        <span>~{s.tokens}t</span>
                        <code className="rules-guard__hash">#{s.sha256_short}</code>
                      </span>
                    </div>
                    {s.preview && <p className="rules-guard__preview">{s.preview}</p>}
                  </li>
                ))}
              </ul>
            ) : (
              <p className="rules-guard__empty">
                No Global Rules, workspace AGENTS.md, or session system prompt configured.
              </p>
            )}
          </div>

          <div className="rules-guard__section">
            <div className="rules-guard__head">
              <strong>Runtime Guardrails (Deterministic)</strong>
              <span className="muted">
                {enforcedCount}/{totalGuards} active
              </span>
            </div>
            {audit && (
              <ul className="rules-guard__list">
                {audit.guardrails.map((g) => (
                  <li
                    key={g.id}
                    className={`rules-guard__guard ${
                      g.enforced ? "rules-guard__guard--on" : "rules-guard__guard--off"
                    }`}
                  >
                    <span className="rules-guard__guard-icon">
                      {g.enforced ? (
                        <CheckCircle2 size={13} aria-hidden="true" />
                      ) : (
                        <CircleSlash size={13} aria-hidden="true" />
                      )}
                    </span>
                    <span className="rules-guard__guard-text">
                      <strong>{g.label}</strong>
                      <span className="muted">{g.detail}</span>
                    </span>
                  </li>
                ))}
              </ul>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
