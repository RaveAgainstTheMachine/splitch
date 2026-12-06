import { useState } from "react";
import {
  AlertCircle,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Circle,
  SkipForward
} from "lucide-react";
import type { AgentStepItem } from "../../types";

export interface AgentStepsBarProps {
  steps: AgentStepItem[];
}

function StepDotsIcon() {
  return (
    <svg
      className="agent-steps__dots"
      width="14"
      height="14"
      viewBox="0 0 14 14"
      fill="currentColor"
      aria-hidden="true"
    >
      <circle cx="4.5" cy="4.5" r="1.4" className="agent-steps__dot agent-steps__dot--1" />
      <circle cx="9.5" cy="4.5" r="1.4" className="agent-steps__dot agent-steps__dot--2" />
      <circle cx="4.5" cy="9.5" r="1.4" className="agent-steps__dot agent-steps__dot--3" />
      <circle cx="9.5" cy="9.5" r="1.4" className="agent-steps__dot agent-steps__dot--4" />
    </svg>
  );
}

export function AgentStepsBar({ steps }: AgentStepsBarProps) {
  const [expandedOverride, setExpandedOverride] = useState<boolean | null>(null);

  if (!steps || steps.length === 0) return null;

  const doneCount = steps.filter((s) => s.status === "done").length;
  const activeStep = steps.find((s) => s.status === "in_progress");
  const hasActive = Boolean(activeStep);
  const expanded = expandedOverride ?? hasActive;

  return (
    <section className="agent-steps-bar" aria-label="Execution steps">
      <button
        type="button"
        className="agent-steps__toggle"
        onClick={() => setExpandedOverride(!expanded)}
        aria-expanded={expanded}
      >
        <span className="agent-steps__summary">
          {expanded ? (
            <ChevronDown size={13} aria-hidden="true" />
          ) : (
            <ChevronRight size={13} aria-hidden="true" />
          )}
          <span className="agent-steps__count">
            Steps ({doneCount}/{steps.length} done)
          </span>
          {!expanded && activeStep && (
            <span className="agent-steps__active-preview">— {activeStep.title}</span>
          )}
        </span>
      </button>

      {expanded && (
        <ul className="agent-steps__list">
          {steps.map((s, idx) => {
            const stateClass =
              s.status === "done"
                ? "agent-steps__row--done"
                : s.status === "in_progress"
                  ? "agent-steps__row--active"
                  : s.status === "failed"
                    ? "agent-steps__row--failed"
                    : s.status === "skipped"
                      ? "agent-steps__row--skipped"
                      : "agent-steps__row--pending";

            return (
              <li
                key={`${idx}-${s.title}`}
                className={`agent-steps__row ${stateClass}`}
                aria-label={`${s.title} (${s.status})`}
              >
                <span className="agent-steps__icon">
                  {s.status === "done" && <CheckCircle2 size={14} aria-hidden="true" />}
                  {s.status === "in_progress" && <StepDotsIcon />}
                  {s.status === "pending" && <Circle size={14} aria-hidden="true" />}
                  {s.status === "failed" && <AlertCircle size={14} aria-hidden="true" />}
                  {s.status === "skipped" && <SkipForward size={14} aria-hidden="true" />}
                </span>
                <span className="agent-steps__title">{s.title}</span>
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}
