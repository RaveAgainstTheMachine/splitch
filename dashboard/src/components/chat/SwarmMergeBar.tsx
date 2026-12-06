import { useState } from "react";
import { AlertTriangle, FileCode, GitMerge, RefreshCw, Trash2 } from "lucide-react";
import type { SwarmWorktreeSummaryItem } from "../../types";

export interface SwarmMergeBarProps {
  items: SwarmWorktreeSummaryItem[];
  loading: boolean;
  onRefresh: () => void;
  onMerge: (agentId: string) => Promise<void>;
  onDiscard: (agentId: string) => Promise<void>;
  onOpenFileDiff: (worktreeSubpath: string, filePath: string) => void;
}

export function SwarmMergeBar({
  items,
  loading,
  onRefresh,
  onMerge,
  onDiscard,
  onOpenFileDiff
}: SwarmMergeBarProps) {
  const [busyId, setBusyId] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  if (items.length === 0) return null;

  const handleMerge = async (agentId: string) => {
    setBusyId(agentId);
    setNotice(null);
    try {
      await onMerge(agentId);
      setNotice(`Merged worktree for ${agentId}`);
    } catch (err) {
      setNotice(err instanceof Error ? err.message : "Merge failed");
    } finally {
      setBusyId(null);
    }
  };

  const handleDiscard = async (agentId: string) => {
    setBusyId(agentId);
    setNotice(null);
    try {
      await onDiscard(agentId);
      setNotice(`Discarded worktree for ${agentId}`);
    } catch (err) {
      setNotice(err instanceof Error ? err.message : "Discard failed");
    } finally {
      setBusyId(null);
    }
  };

  return (
    <section
      className="swarm-merge-bar"
      style={{
        border: "1px solid var(--border)",
        borderRadius: "8px",
        background: "var(--bg-elevated)",
        padding: "0.55rem 0.75rem",
        display: "flex",
        flexDirection: "column",
        gap: "0.45rem"
      }}
    >
      <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: "0.4rem" }}>
        <div style={{ display: "flex", alignItems: "center", gap: "0.4rem" }}>
          <GitMerge size={14} aria-hidden="true" />
          <strong style={{ fontSize: "0.85rem" }}>Swarm Changes Review Bar</strong>
          <span className="pill">{items.length} worktree(s)</span>
        </div>
        <button
          type="button"
          className="btn btn--sm btn--ghost"
          onClick={onRefresh}
          disabled={loading}
          aria-label="Refresh worktree diffs"
        >
          <RefreshCw size={12} aria-hidden="true" /> Refresh
        </button>
      </div>

      {notice && (
        <div className="muted" style={{ fontSize: "0.78rem" }}>
          {notice}
        </div>
      )}

      <div style={{ display: "flex", flexDirection: "column", gap: "0.4rem" }}>
        {items.map((item) => (
          <div
            key={item.agent_id}
            style={{
              border: "1px solid var(--border)",
              borderRadius: "6px",
              padding: "0.45rem 0.6rem",
              background: "var(--bg-card)",
              display: "flex",
              flexDirection: "column",
              gap: "0.3rem"
            }}
          >
            <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: "0.4rem", flexWrap: "wrap" }}>
              <div style={{ display: "flex", alignItems: "center", gap: "0.35rem", flexWrap: "wrap" }}>
                <strong style={{ fontSize: "0.82rem" }}>{item.role}</strong>
                <span className="pill" style={{ fontSize: "0.7rem" }}>
                  {item.branch || item.agent_id}
                </span>
                {item.overlaps.length > 0 && (
                  <span className="pill pill--warn" style={{ fontSize: "0.7rem" }}>
                    <AlertTriangle size={11} aria-hidden="true" /> Overlap: {item.overlaps.join(", ")}
                  </span>
                )}
              </div>
              <div style={{ display: "flex", gap: "0.3rem" }}>
                <button
                  type="button"
                  className="btn btn--sm btn--accent"
                  disabled={busyId === item.agent_id}
                  onClick={() => void handleMerge(item.agent_id)}
                >
                  <GitMerge size={11} aria-hidden="true" /> Merge Worker
                </button>
                <button
                  type="button"
                  className="btn btn--sm btn--danger"
                  disabled={busyId === item.agent_id}
                  onClick={() => void handleDiscard(item.agent_id)}
                >
                  <Trash2 size={11} aria-hidden="true" /> Discard Worktree
                </button>
              </div>
            </div>

            {item.files.length === 0 ? (
              <span className="muted" style={{ fontSize: "0.76rem" }}>
                No modified files in worktree.
              </span>
            ) : (
              <div style={{ display: "flex", flexWrap: "wrap", gap: "0.3rem" }}>
                {item.files.map((f) => (
                  <button
                    key={f.path}
                    type="button"
                    className="btn btn--sm btn--ghost"
                    onClick={() => onOpenFileDiff(item.worktree_subpath, f.path)}
                    title={`Inspect diff for ${f.path}`}
                    style={{ fontSize: "0.74rem" }}
                  >
                    <FileCode size={11} aria-hidden="true" /> {f.path} (+{f.additions}/-{f.deletions})
                  </button>
                ))}
              </div>
            )}
          </div>
        ))}
      </div>
    </section>
  );
}
