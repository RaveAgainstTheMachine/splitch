import { useCallback, useEffect, useMemo, useState } from "react";
import {
  ArrowDownToLine,
  ArrowUpFromLine,
  ChevronDown,
  ChevronRight,
  Cloud,
  CloudDownload,
  RefreshCw,
  Tag,
  Target
} from "lucide-react";
import type { GitCommitDetailResponse, GitGraphCommit, GitGraphResponse } from "../../types";

export interface GitGraphSectionProps {
  nodeId: string;
  subpath: string;
  onError: (msg: string | null) => void;
  onAfterSync?: () => Promise<void> | void;
}

const LANE_COLORS = [
  "var(--lane-0)",
  "var(--lane-1)",
  "var(--lane-2)",
  "var(--lane-3)",
  "var(--lane-4)",
  "var(--lane-5)"
];

interface GraphRowLayout {
  commit: GitGraphCommit;
  lane: number;
  color: string;
  activeLanes: number[];
  parentLinks: { fromLane: number; toLane: number; color: string }[];
}

function computeGraphLanes(commits: GitGraphCommit[]): GraphRowLayout[] {
  const lanes: (string | null)[] = [];
  const rows: GraphRowLayout[] = [];

  for (const c of commits) {
    let lane = lanes.indexOf(c.hash);
    if (lane === -1) {
      lane = lanes.indexOf(null);
      if (lane === -1) {
        lane = lanes.length;
        lanes.push(c.hash);
      } else {
        lanes[lane] = c.hash;
      }
    }

    const color = LANE_COLORS[lane % LANE_COLORS.length];
    const activeLanes = lanes
      .map((h, idx) => (h !== null ? idx : -1))
      .filter((idx) => idx !== -1);

    const parentLinks: { fromLane: number; toLane: number; color: string }[] = [];

    if (c.parents.length === 0) {
      lanes[lane] = null;
    } else {
      const firstParent = c.parents[0];
      const existingFirst = lanes.indexOf(firstParent);
      if (existingFirst !== -1 && existingFirst !== lane) {
        parentLinks.push({
          fromLane: lane,
          toLane: existingFirst,
          color: LANE_COLORS[existingFirst % LANE_COLORS.length]
        });
        lanes[lane] = null;
      } else {
        lanes[lane] = firstParent;
        parentLinks.push({ fromLane: lane, toLane: lane, color });
      }

      for (let pIdx = 1; pIdx < c.parents.length; pIdx++) {
        const pHash = c.parents[pIdx];
        let pLane = lanes.indexOf(pHash);
        if (pLane === -1) {
          pLane = lanes.indexOf(null);
          if (pLane === -1) {
            pLane = lanes.length;
            lanes.push(pHash);
          } else {
            lanes[pLane] = pHash;
          }
        }
        parentLinks.push({
          fromLane: lane,
          toLane: pLane,
          color: LANE_COLORS[pLane % LANE_COLORS.length]
        });
      }
    }

    rows.push({ commit: c, lane, color, activeLanes, parentLinks });
  }
  return rows;
}

export function GitGraphSection({ nodeId, subpath, onError, onAfterSync }: GitGraphSectionProps) {
  const [open, setOpen] = useState(true);
  const [graph, setGraph] = useState<GitGraphResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [syncing, setSyncing] = useState<string | null>(null);
  const [selectedHash, setSelectedHash] = useState<string | null>(null);
  const [detail, setDetail] = useState<GitCommitDetailResponse | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);

  const loadGraph = useCallback(async () => {
    if (!nodeId) return;
    setLoading(true);
    try {
      const res = await fetch(
        `/api/nodes/${encodeURIComponent(nodeId)}/git/graph?subpath=${encodeURIComponent(subpath)}&limit=35`
      );
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      setGraph((await res.json()) as GitGraphResponse);
    } catch (err) {
      onError(err instanceof Error ? err.message : "Failed to load Git graph");
    } finally {
      setLoading(false);
    }
  }, [nodeId, subpath, onError]);

  useEffect(() => {
    if (open) {
      void loadGraph();
    }
  }, [open, loadGraph]);

  const runSync = async (action: "fetch" | "pull" | "push") => {
    if (!nodeId || syncing) return;
    setSyncing(action);
    try {
      const res = await fetch(`/api/nodes/${encodeURIComponent(nodeId)}/git/sync`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ subpath, action })
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = (await res.json()) as { ok: boolean; error?: string | null };
      if (!data.ok) {
        onError(data.error || `git ${action} failed`);
      } else {
        await loadGraph();
        await onAfterSync?.();
      }
    } catch (err) {
      onError(err instanceof Error ? err.message : `git ${action} failed`);
    } finally {
      setSyncing(null);
    }
  };

  const inspectCommit = async (hash: string) => {
    if (selectedHash === hash) {
      setSelectedHash(null);
      setDetail(null);
      return;
    }
    setSelectedHash(hash);
    setDetail(null);
    setDetailLoading(true);
    try {
      const res = await fetch(
        `/api/nodes/${encodeURIComponent(nodeId)}/git/commit?subpath=${encodeURIComponent(
          subpath
        )}&hash=${encodeURIComponent(hash)}`
      );
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      setDetail((await res.json()) as GitCommitDetailResponse);
    } catch (err) {
      onError(err instanceof Error ? err.message : "Failed to inspect commit");
    } finally {
      setDetailLoading(false);
    }
  };

  const rows = useMemo(() => computeGraphLanes(graph?.commits ?? []), [graph?.commits]);
  const maxLaneCount = useMemo(
    () =>
      rows.reduce(
        (m, r) => Math.max(m, r.lane + 1, ...r.activeLanes.map((l) => l + 1), ...r.parentLinks.map((p) => Math.max(p.fromLane, p.toLane) + 1)),
        1
      ),
    [rows]
  );
  const railWidth = Math.max(20, Math.min(84, maxLaneCount * 14 + 8));

  return (
    <div className="ws-git-section ws-git-graph-section">
      <div className="ws-git-section__head ws-git-graph__head">
        <button
          type="button"
          className="ws-git-graph__toggle"
          onClick={() => setOpen((v) => !v)}
          aria-expanded={open}
        >
          {open ? <ChevronDown size={12} aria-hidden="true" /> : <ChevronRight size={12} aria-hidden="true" />}
          <span>Graph</span>
        </button>
        <div className="row-actions">
          <button
            type="button"
            className="btn btn--sm btn--ghost"
            disabled={Boolean(syncing)}
            onClick={() => void runSync("fetch")}
            title="Fetch (--prune)"
            aria-label="Git Fetch"
          >
            <CloudDownload size={11} aria-hidden="true" />
          </button>
          <button
            type="button"
            className="btn btn--sm btn--ghost"
            disabled={Boolean(syncing)}
            onClick={() => void runSync("pull")}
            title="Pull (--ff-only)"
            aria-label="Git Pull"
          >
            <ArrowDownToLine size={11} aria-hidden="true" />
          </button>
          <button
            type="button"
            className="btn btn--sm btn--ghost"
            disabled={Boolean(syncing)}
            onClick={() => void runSync("push")}
            title="Push"
            aria-label="Git Push"
          >
            <ArrowUpFromLine size={11} aria-hidden="true" />
          </button>
          <button
            type="button"
            className="btn btn--sm btn--ghost"
            disabled={loading}
            onClick={() => void loadGraph()}
            title="Refresh Graph"
            aria-label="Refresh Graph"
          >
            <RefreshCw size={11} className={loading ? "spin" : ""} aria-hidden="true" />
          </button>
        </div>
      </div>

      {open && (
        <div className="ws-git-graph__list" role="list" aria-label="Git commit graph">
          {rows.length === 0 ? (
            <p className="muted ws-tree__empty">
              {loading ? "Loading commit history…" : graph?.error || "No commits yet."}
            </p>
          ) : (
            rows.map((row) => {
              const isHead = row.commit.refs.some((r) => r.kind === "head");
              const isSelected = selectedHash === row.commit.hash;
              const cx = row.lane * 14 + 10;
              return (
                <div key={row.commit.hash} className="ws-git-graph__item" role="listitem">
                  <button
                    type="button"
                    className={`ws-git-graph__row ${isSelected ? "ws-git-graph__row--active" : ""}`}
                    onClick={() => void inspectCommit(row.commit.hash)}
                    title={`${row.commit.short_hash} · ${row.commit.author} · ${row.commit.relative_time}\n${row.commit.subject}`}
                  >
                    <svg
                      className="ws-git-graph__rail"
                      width={railWidth}
                      height={24}
                      viewBox={`0 0 ${railWidth} 24`}
                      aria-hidden="true"
                    >
                      {row.activeLanes.map((l) => (
                        <line
                          key={`up:${l}`}
                          x1={l * 14 + 10}
                          y1={0}
                          x2={l * 14 + 10}
                          y2={12}
                          stroke={LANE_COLORS[l % LANE_COLORS.length]}
                          strokeWidth={1.6}
                          opacity={0.75}
                        />
                      ))}
                      {row.parentLinks.map((lnk, idx) => {
                        const x1 = lnk.fromLane * 14 + 10;
                        const x2 = lnk.toLane * 14 + 10;
                        return x1 === x2 ? (
                          <line
                            key={`dn:${idx}`}
                            x1={x1}
                            y1={12}
                            x2={x2}
                            y2={24}
                            stroke={lnk.color}
                            strokeWidth={1.6}
                            opacity={0.85}
                          />
                        ) : (
                          <path
                            key={`dn:${idx}`}
                            d={`M ${x1} 12 C ${x1} 19, ${x2} 17, ${x2} 24`}
                            fill="none"
                            stroke={lnk.color}
                            strokeWidth={1.6}
                            opacity={0.85}
                          />
                        );
                      })}
                      {isHead ? (
                        <circle
                          cx={cx}
                          cy={12}
                          r={4}
                          fill="var(--bg-card)"
                          stroke={row.color}
                          strokeWidth={2}
                        />
                      ) : (
                        <circle cx={cx} cy={12} r={3.5} fill={row.color} />
                      )}
                    </svg>
                    <span
                      className={`ws-git-graph__subject ${
                        isHead ? "ws-git-graph__subject--head" : ""
                      }`}
                    >
                      {row.commit.subject}
                    </span>
                    {row.commit.refs.length > 0 && (
                      <span className="ws-git-graph__refs">
                        {row.commit.refs.slice(0, 3).map((ref, idx) => (
                          <span
                            key={`${ref.kind}:${ref.name}:${idx}`}
                            className={`ws-git-ref ws-git-ref--${ref.kind}`}
                            title={ref.name}
                          >
                            {ref.kind === "head" && <Target size={10} aria-hidden="true" />}
                            {ref.kind === "remote" && <Cloud size={10} aria-hidden="true" />}
                            {ref.kind === "tag" && <Tag size={10} aria-hidden="true" />}
                            <span>{ref.kind === "remote" ? ref.remote || ref.name : ref.name}</span>
                          </span>
                        ))}
                      </span>
                    )}
                  </button>

                  {isSelected && (
                    <div className="ws-git-graph__detail">
                      {detailLoading ? (
                        <span className="muted">Loading commit…</span>
                      ) : detail ? (
                        <>
                          <div className="ws-git-graph__detail-meta">
                            <code>{detail.short_hash}</code>
                            <span>{detail.author}</span>
                            <span className="muted">{detail.relative_time}</span>
                          </div>
                          {detail.files.length > 0 && (
                            <ul className="ws-git-graph__files">
                              {detail.files.slice(0, 12).map((f) => (
                                <li key={f}>{f}</li>
                              ))}
                              {detail.files.length > 12 && (
                                <li className="muted">+{detail.files.length - 12} more files</li>
                              )}
                            </ul>
                          )}
                          {detail.diff && (
                            <pre className="ws-git-graph__diff">
                              {detail.diff.slice(0, 1500)}
                              {detail.diff.length > 1500 ? "\n…" : ""}
                            </pre>
                          )}
                        </>
                      ) : null}
                    </div>
                  )}
                </div>
              );
            })
          )}
        </div>
      )}
    </div>
  );
}
