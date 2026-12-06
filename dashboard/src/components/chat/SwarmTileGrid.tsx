import { useState } from "react";
import { LayoutGrid, MessageSquarePlus, X } from "lucide-react";
import type {
  SwarmBoardPost,
  SwarmBoardPostKind,
  SwarmRunRecord,
  SwarmWorktreeSummaryItem
} from "../../types";
import { SwarmMergeBar } from "./SwarmMergeBar";
import { SwarmTile } from "./SwarmTile";

export interface SwarmTileGridProps {
  run: SwarmRunRecord;
  posts: SwarmBoardPost[];
  worktreeItems?: SwarmWorktreeSummaryItem[];
  worktreeLoading?: boolean;
  liveTextByAgent: Record<string, string>;
  liveReasoningByAgent: Record<string, string>;
  pulseAgentIds?: Record<string, boolean>;
  wsConnected: boolean;
  onClose: () => void;
  onCancelAgent: (agentId: string) => void;
  onSteerAgent: (agentId: string, content: string) => Promise<void>;
  onPostBoard: (content: string, kind: SwarmBoardPostKind, mentions: string[]) => Promise<void>;
  onRefreshWorktrees?: () => void;
  onMergeWorktree?: (agentId: string) => Promise<void>;
  onDiscardWorktree?: (agentId: string) => Promise<void>;
  onOpenWorktreeDiff?: (worktreeSubpath: string, filePath: string) => void;
}

const POST_KINDS: SwarmBoardPostKind[] = ["update", "handoff", "decision", "artifact", "blocker"];

export function SwarmTileGrid({
  run,
  posts,
  worktreeItems = [],
  worktreeLoading = false,
  liveTextByAgent,
  liveReasoningByAgent,
  pulseAgentIds = {},
  wsConnected,
  onClose,
  onCancelAgent,
  onSteerAgent,
  onPostBoard,
  onRefreshWorktrees,
  onMergeWorktree,
  onDiscardWorktree,
  onOpenWorktreeDiff
}: SwarmTileGridProps) {
  const [maximizedId, setMaximizedId] = useState<string | null>(null);
  const [boardOpen, setBoardOpen] = useState(true);
  const [boardInput, setBoardInput] = useState("");
  const [boardKind, setBoardKind] = useState<SwarmBoardPostKind>("update");
  const [boardMention, setBoardMention] = useState("all");
  const [posting, setPosting] = useState(false);

  const visibleAgents = maximizedId
    ? run.agents.filter((a) => a.id === maximizedId)
    : run.agents;
  const peerStrip = maximizedId ? run.agents.filter((a) => a.id !== maximizedId) : [];

  const handleBoardSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    const text = boardInput.trim();
    if (!text || posting) return;
    setPosting(true);
    try {
      const mentions = boardMention ? [boardMention] : [];
      await onPostBoard(text, boardKind, mentions);
      setBoardInput("");
    } finally {
      setPosting(false);
    }
  };

  return (
    <div
      className="swarm-tile-grid-shell"
      style={{
        flex: 1,
        overflowY: "auto",
        padding: "0.75rem",
        display: "flex",
        flexDirection: "column",
        gap: "0.75rem"
      }}
    >
      <section
        style={{
          border: "1px solid var(--border)",
          borderRadius: "8px",
          background: "var(--bg-card)",
          padding: "0.6rem 0.75rem",
          display: "flex",
          flexDirection: "column",
          gap: "0.5rem"
        }}
      >
        <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: "0.5rem" }}>
          <div style={{ display: "flex", alignItems: "center", gap: "0.45rem", flexWrap: "wrap" }}>
            <LayoutGrid size={14} aria-hidden="true" />
            <strong>Swarm Coordinator · {run.id}</strong>
            <span className={`pill ${wsConnected ? "pill--ok" : "pill--warn"}`}>
              {wsConnected ? "WS Live" : run.status}
            </span>
            <span className="pill">{run.agents.length} workers</span>
          </div>
          <div style={{ display: "flex", alignItems: "center", gap: "0.35rem" }}>
            <button
              type="button"
              className="btn btn--sm btn--ghost"
              onClick={() => setBoardOpen((v) => !v)}
            >
              {boardOpen ? "Hide Board" : `Board (${posts.length})`}
            </button>
            <button
              type="button"
              className="btn btn--sm btn--ghost"
              onClick={onClose}
              aria-label="Exit Tile Grid"
            >
              <X size={13} aria-hidden="true" /> Single View
            </button>
          </div>
        </div>

        {run.agents.some((a) => (a.depends_on?.length ?? 0) > 0) && (
          <div style={{ display: "flex", gap: "0.35rem", flexWrap: "wrap" }}>
            {run.agents
              .filter((a) => (a.depends_on?.length ?? 0) > 0)
              .map((a) => (
                <span key={a.id} className="pill" style={{ fontSize: "0.73rem" }}>
                  {a.role} ← {a.depends_on?.join(", ")}
                </span>
              ))}
          </div>
        )}

        {boardOpen && (
          <div style={{ display: "flex", flexDirection: "column", gap: "0.4rem" }}>
            <div
              style={{
                maxHeight: "140px",
                overflowY: "auto",
                border: "1px solid var(--border)",
                borderRadius: "6px",
                padding: "0.4rem 0.55rem",
                display: "flex",
                flexDirection: "column",
                gap: "0.25rem",
                fontSize: "0.8rem"
              }}
            >
              {posts.length === 0 ? (
                <span className="muted">No blackboard posts yet.</span>
              ) : (
                posts.map((p) => (
                  <div key={p.id} style={{ display: "flex", gap: "0.35rem", alignItems: "baseline", flexWrap: "wrap" }}>
                    <span className="pill" style={{ fontSize: "0.7rem" }}>
                      {p.kind}
                    </span>
                    <strong>@{p.author_role}</strong>
                    {p.mentions.length > 0 && (
                      <span className="muted" style={{ fontSize: "0.72rem" }}>
                        → {p.mentions.map((m) => (m.startsWith("@") ? m : `@${m}`)).join(" ")}
                      </span>
                    )}
                    <span>{p.content}</span>
                  </div>
                ))
              )}
            </div>

            <form onSubmit={(e) => void handleBoardSubmit(e)} style={{ display: "flex", gap: "0.35rem", flexWrap: "wrap" }}>
              <select
                aria-label="Board post kind"
                value={boardKind}
                onChange={(e) => setBoardKind(e.target.value as SwarmBoardPostKind)}
              >
                {POST_KINDS.map((k) => (
                  <option key={k} value={k}>
                    {k}
                  </option>
                ))}
              </select>
              <select
                aria-label="Board post mention"
                value={boardMention}
                onChange={(e) => setBoardMention(e.target.value)}
              >
                <option value="all">@all</option>
                <option value="">No mention</option>
                {run.agents.map((a) => (
                  <option key={a.id} value={a.role}>
                    @{a.role}
                  </option>
                ))}
              </select>
              <input
                type="text"
                value={boardInput}
                onChange={(e) => setBoardInput(e.target.value)}
                placeholder="Broadcast to shared swarm board…"
                aria-label="Broadcast to shared swarm board"
                style={{ flex: "1 1 200px" }}
              />
              <button
                type="submit"
                className="btn btn--sm btn--accent"
                disabled={posting || !boardInput.trim()}
              >
                <MessageSquarePlus size={12} aria-hidden="true" /> Post
              </button>
            </form>
          </div>
        )}
      </section>

      {worktreeItems.length > 0 && onRefreshWorktrees && onMergeWorktree && onDiscardWorktree && onOpenWorktreeDiff && (
        <SwarmMergeBar
          items={worktreeItems}
          loading={worktreeLoading}
          onRefresh={onRefreshWorktrees}
          onMerge={onMergeWorktree}
          onDiscard={onDiscardWorktree}
          onOpenFileDiff={onOpenWorktreeDiff}
        />
      )}

      {peerStrip.length > 0 && (
        <div style={{ display: "flex", gap: "0.4rem", flexWrap: "wrap" }}>
          {peerStrip.map((peer) => (
            <button
              key={peer.id}
              type="button"
              className="btn btn--sm btn--ghost"
              onClick={() => setMaximizedId(peer.id)}
            >
              {peer.role} ({peer.status})
            </button>
          ))}
        </div>
      )}

      <div
        className="swarm-tile-grid"
        style={{
          display: "grid",
          gridTemplateColumns: maximizedId
            ? "1fr"
            : "repeat(auto-fit, minmax(min(100%, 360px), 1fr))",
          gap: "0.65rem"
        }}
      >
        {visibleAgents.map((agent) => (
          <SwarmTile
            key={agent.id}
            agent={agent}
            liveText={liveTextByAgent[agent.id] ?? ""}
            liveReasoning={liveReasoningByAgent[agent.id] ?? ""}
            maximized={maximizedId === agent.id}
            syncPulse={Boolean(pulseAgentIds[agent.id])}
            onToggleMaximize={() =>
              setMaximizedId((prev) => (prev === agent.id ? null : agent.id))
            }
            onCancel={onCancelAgent}
            onSteer={onSteerAgent}
          />
        ))}
      </div>
    </div>
  );
}
