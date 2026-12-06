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
      className="swarm-tile"
      data-agent-id={agent.id}
      style={{
        border: syncPulse ? "2px solid var(--accent)" : "1px solid var(--border)",
        borderRadius: "8px",
        background: "var(--bg-card)",
        display: "flex",
        flexDirection: "column",
        minHeight: maximized ? "420px" : "240px",
        maxHeight: maximized ? "680px" : "340px",
        overflow: "hidden"
      }}
    >
      <header
        style={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          gap: "0.4rem",
          padding: "0.45rem 0.65rem",
          borderBottom: "1px solid var(--border)",
          background: "var(--bg-elevated)"
        }}
      >
        <div style={{ display: "flex", alignItems: "center", gap: "0.4rem", minWidth: 0 }}>
          <strong style={{ fontSize: "0.86rem", whiteSpace: "nowrap" }}>{agent.role}</strong>
          <span className="pill" style={{ fontSize: "0.72rem" }}>
            {agent.node_id || "auto"} · {agent.model}
          </span>
          <span className={tileStatusBadge(agent.status)} style={{ fontSize: "0.72rem" }}>
            {agent.status === "blocked" ? agent.phase || "blocked" : agent.status}
          </span>
          {agent.workspace_mode === "worktree" && (
            <span className="pill" style={{ fontSize: "0.7rem" }}>
              worktree
            </span>
          )}
          {(agent.held_locks?.length ?? 0) > 0 && (
            <span
              className="pill pill--warn"
              style={{ fontSize: "0.7rem" }}
              title={`Locked: ${agent.held_locks?.join(", ")}`}
            >
              <Lock size={10} aria-hidden="true" /> {agent.held_locks?.length} lock
            </span>
          )}
          {agent.active_tool && (
            <span className="muted" style={{ fontSize: "0.72rem" }}>
              [{agent.active_tool}]
            </span>
          )}
        </div>
        <div style={{ display: "flex", alignItems: "center", gap: "0.25rem" }}>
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

      <div
        style={{
          flex: 1,
          overflowY: "auto",
          padding: "0.55rem 0.7rem",
          fontSize: "0.83rem",
          display: "flex",
          flexDirection: "column",
          gap: "0.4rem"
        }}
      >
        {agent.depends_on && agent.depends_on.length > 0 && (
          <div className="muted" style={{ fontSize: "0.74rem" }}>
            Depends on: {agent.depends_on.join(", ")}
          </div>
        )}
        {liveReasoning && (
          <details>
            <summary className="muted" style={{ cursor: "pointer", fontSize: "0.75rem" }}>
              Reasoning
            </summary>
            <pre style={{ whiteSpace: "pre-wrap", fontSize: "0.75rem", margin: "0.25rem 0" }}>
              {liveReasoning}
            </pre>
          </details>
        )}
        {agent.error ? (
          <p className="text-err" style={{ margin: 0 }}>
            {agent.error}
          </p>
        ) : (
          <pre
            style={{
              whiteSpace: "pre-wrap",
              wordBreak: "break-word",
              margin: 0,
              fontFamily: "inherit",
              lineHeight: 1.4
            }}
          >
            {bodyText}
          </pre>
        )}
      </div>

      <form
        onSubmit={(e) => void handleSubmit(e)}
        style={{
          display: "flex",
          gap: "0.35rem",
          padding: "0.4rem 0.55rem",
          borderTop: "1px solid var(--border)"
        }}
      >
        <input
          type="text"
          value={steerInput}
          onChange={(e) => setSteerInput(e.target.value)}
          placeholder={`Steer @${agent.role}…`}
          aria-label={`Steer ${agent.role}`}
          style={{ flex: 1, fontSize: "0.8rem" }}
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
