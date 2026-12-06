import { useState } from "react";
import {
  AlertCircle,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Circle,
  ListChecks,
  Loader2,
  SkipForward
} from "lucide-react";
import type { AgentStepItem } from "../../types";

export interface AgentStepsBarProps {
  steps: AgentStepItem[];
}

export function AgentStepsBar({ steps }: AgentStepsBarProps) {
  const [expanded, setExpanded] = useState(false);

  if (!steps || steps.length === 0) return null;

  const doneCount = steps.filter((s) => s.status === "done").length;
  const activeStep = steps.find((s) => s.status === "in_progress");

  return (
    <section
      className="agent-steps-bar"
      style={{
        border: "1px solid var(--border)",
        borderRadius: "6px",
        background: "var(--bg-elevated)",
        margin: "0 0.75rem 0.45rem",
        padding: "0.35rem 0.6rem",
        fontSize: "0.8rem"
      }}
    >
      <button
        type="button"
        onClick={() => setExpanded((v) => !v)}
        aria-expanded={expanded}
        style={{
          width: "100%",
          background: "transparent",
          border: "none",
          color: "inherit",
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          gap: "0.5rem",
          cursor: "pointer",
          padding: 0,
          textAlign: "left"
        }}
      >
        <span style={{ display: "flex", alignItems: "center", gap: "0.4rem", minWidth: 0 }}>
          {expanded ? <ChevronDown size={13} aria-hidden="true" /> : <ChevronRight size={13} aria-hidden="true" />}
          <ListChecks size={13} aria-hidden="true" />
          <strong>
            Steps ({doneCount}/{steps.length} done)
          </strong>
          {activeStep && (
            <span className="muted" style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
              — {activeStep.title}
            </span>
          )}
        </span>
      </button>

      {expanded && (
        <ul
          style={{
            listStyle: "none",
            margin: "0.4rem 0 0",
            padding: 0,
            display: "flex",
            flexDirection: "column",
            gap: "0.25rem"
          }}
        >
          {steps.map((s, idx) => (
            <li
              key={`${idx}-${s.title}`}
              style={{ display: "flex", alignItems: "center", gap: "0.4rem" }}
            >
              {s.status === "done" && <CheckCircle2 size={13} className="text-ok" aria-hidden="true" />}
              {s.status === "in_progress" && <Loader2 size={13} aria-hidden="true" />}
              {s.status === "pending" && <Circle size={13} className="muted" aria-hidden="true" />}
              {s.status === "failed" && <AlertCircle size={13} className="text-err" aria-hidden="true" />}
              {s.status === "skipped" && <SkipForward size={13} className="muted" aria-hidden="true" />}
              <span className={s.status === "skipped" ? "muted" : undefined}>{s.title}</span>
              <span className="muted" style={{ fontSize: "0.72rem", marginInlineStart: "auto" }}>
                {s.status}
              </span>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
