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
    <section className="swarm-merge-bar">
      <div className="swarm-merge-bar__head">
        <div className="swarm-merge-bar__title-row">
          <GitMerge size={14} aria-hidden="true" />
          <strong className="swarm-merge-bar__title">Swarm Changes Review Bar</strong>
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
        <div className="muted swarm-merge-bar__notice">
          {notice}
        </div>
      )}

      <div className="swarm-merge-bar__list">
        {items.map((item) => (
          <div key={item.agent_id} className="swarm-merge-item">
            <div className="swarm-merge-item__head">
              <div className="swarm-merge-item__meta">
                <strong className="swarm-merge-item__role">{item.role}</strong>
                <span className="pill swarm-merge-item__pill">
                  {item.branch || item.agent_id}
                </span>
                {item.overlaps.length > 0 && (
                  <span className="pill pill--warn swarm-merge-item__pill">
                    <AlertTriangle size={11} aria-hidden="true" /> Overlap: {item.overlaps.join(", ")}
                  </span>
                )}
              </div>
              <div className="swarm-merge-item__actions">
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
              <span className="muted swarm-merge-item__empty">
                No modified files in worktree.
              </span>
            ) : (
              <div className="swarm-merge-item__files">
                {item.files.map((f) => (
                  <button
                    key={f.path}
                    type="button"
                    className="btn btn--sm btn--ghost swarm-merge-item__file-btn"
                    onClick={() => onOpenFileDiff(item.worktree_subpath, f.path)}
                    title={`Inspect diff for ${f.path}`}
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
