import { useState } from "react";
import { Lock, Maximize2, Minimize2, Send, Square } from "lucide-react";
import type { SwarmAgentRecord } from "../../types";

export interface SwarmTileProps {
  agent: SwarmAgentRecord;
  liveText: string;
  liveReasoning: string;
  maximized: boolean;
  syncPulse?: boolean;
  onToggleMaximize: () => void;
  onCancel: (agentId: string) => void;
  onSteer: (agentId: string, content: string) => Promise<void>;
}

function tileStatusBadge(status: SwarmAgentRecord["status"]): string {
  if (status === "running" || status === "queued") return "pill pill--accent";
  if (status === "waiting") return "pill pill--ok";
  if (status === "blocked" || status === "waiting_approval") return "pill pill--warn";
  if (status === "done") return "pill pill--ok";
  if (status === "error") return "pill pill--err";
  return "pill";
}

export function SwarmTile({
  agent,
  liveText,
  liveReasoning,
  maximized,
  syncPulse = false,
  onToggleMaximize,
  onCancel,
  onSteer
}: SwarmTileProps) {
  const [steerInput, setSteerInput] = useState("");
  const [sending, setSending] = useState(false);

  const isActive =
    agent.status === "queued" ||
    agent.status === "running" ||
    agent.status === "waiting" ||
    agent.status === "blocked" ||
    agent.status === "waiting_approval";

  const bodyText = liveText || agent.result || agent.task;

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    const msg = steerInput.trim();
    if (!msg || sending) return;
    setSending(true);
    try {
      await onSteer(agent.id, msg);
      setSteerInput("");
    } finally {
      setSending(false);
    }
  };

  return (
    <section
      className={`swarm-tile${maximized ? " swarm-tile--maximized" : ""}${syncPulse ? " swarm-tile--pulse" : ""}`}
      data-agent-id={agent.id}
    >
      <header className="swarm-tile__head">
        <div className="swarm-tile__meta">
          <strong className="swarm-tile__role">{agent.role}</strong>
          <span className="pill swarm-tile__pill">
            {agent.node_id || "auto"} · {agent.model}
          </span>
          <span className={`${tileStatusBadge(agent.status)} swarm-tile__pill`}>
            {agent.status === "blocked" ? agent.phase || "blocked" : agent.status}
          </span>
          {agent.workspace_mode === "worktree" && (
            <span className="pill swarm-tile__pill--sm">
              worktree
            </span>
          )}
          {(agent.held_locks?.length ?? 0) > 0 && (
            <span
              className="pill pill--warn swarm-tile__pill--sm"
              title={`Locked: ${agent.held_locks?.join(", ")}`}
            >
              <Lock size={10} aria-hidden="true" /> {agent.held_locks?.length} lock
            </span>
          )}
          {agent.active_tool && (
            <span className="muted swarm-tile__tool">
              [{agent.active_tool}]
            </span>
          )}
        </div>
        <div className="swarm-tile__actions">
          <button
            type="button"
            className="btn btn--sm btn--ghost"
            onClick={onToggleMaximize}
            aria-label={maximized ? `Restore ${agent.role} tile` : `Maximize ${agent.role} tile`}
            title={maximized ? "Restore tile" : "Maximize tile"}
          >
            {maximized ? <Minimize2 size={12} aria-hidden="true" /> : <Maximize2 size={12} aria-hidden="true" />}
          </button>
          {isActive && (
            <button
              type="button"
              className="btn btn--sm btn--ghost"
              onClick={() => onCancel(agent.id)}
              aria-label={`Cancel ${agent.role}`}
              title="Cancel worker"
            >
              <Square size={11} aria-hidden="true" />
            </button>
          )}
        </div>
      </header>

      <div className="swarm-tile__body">
        {agent.depends_on && agent.depends_on.length > 0 && (
          <div className="muted swarm-tile__deps">
            Depends on: {agent.depends_on.join(", ")}
          </div>
        )}
        {liveReasoning && (
          <details>
            <summary className="muted swarm-tile__reasoning-summary">
              Reasoning
            </summary>
            <pre className="swarm-tile__reasoning">
              {liveReasoning}
            </pre>
          </details>
        )}
        {agent.error ? (
          <p className="text-err swarm-tile__err">
            {agent.error}
          </p>
        ) : (
          <pre className="swarm-tile__output">
            {bodyText}
          </pre>
        )}
      </div>

      <form
        onSubmit={(e) => void handleSubmit(e)}
        className="swarm-tile__steer"
      >
        <input
          type="text"
          value={steerInput}
          onChange={(e) => setSteerInput(e.target.value)}
          placeholder={`Steer @${agent.role}…`}
          aria-label={`Steer ${agent.role}`}
          className="swarm-tile__steer-input"
        />
        <button
          type="submit"
          className="btn btn--sm btn--accent"
          disabled={sending || !steerInput.trim()}
          aria-label={`Send steering to ${agent.role}`}
        >
          <Send size={11} aria-hidden="true" />
        </button>
      </form>
    </section>
  );
}
