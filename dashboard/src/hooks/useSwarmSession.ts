import { useEffect, useRef, useState } from "react";
import type {
  SwarmAgentRecord,
  SwarmBoardPost,
  SwarmBoardPostKind,
  SwarmRunRecord,
  SwarmWorkerMessage,
  SwarmWorktreeSummaryItem,
  SwarmWorktreeSummaryResponse
} from "../types";

export interface UseSwarmSessionOptions {
  activeId: string | null;
  onError: (msg: string | null) => void;
  onBeforeInspect?: () => void;
}

export function useSwarmSession({
  activeId,
  onError,
  onBeforeInspect
}: UseSwarmSessionOptions) {
  const [swarmRuns, setSwarmRuns] = useState<SwarmRunRecord[]>([]);
  const [inspectedSwarm, setInspectedSwarm] = useState<{ runId: string; agentId: string } | null>(
    null
  );
  const [swarmWorkerMsgs, setSwarmWorkerMsgs] = useState<SwarmWorkerMessage[]>([]);
  const [swarmLiveText, setSwarmLiveText] = useState<Record<string, string>>({});
  const [swarmLiveReasoning, setSwarmLiveReasoning] = useState<Record<string, string>>({});
  const [swarmLayout, setSwarmLayout] = useState<"single" | "split" | "tile">("single");
  const [swarmBoardPosts, setSwarmBoardPosts] = useState<SwarmBoardPost[]>([]);
  const [swarmWsConnected, setSwarmWsConnected] = useState(false);
  const [swarmPulseAgents, setSwarmPulseAgents] = useState<Record<string, boolean>>({});
  const [worktreeItems, setWorktreeItems] = useState<SwarmWorktreeSummaryItem[]>([]);
  const [worktreeLoading, setWorktreeLoading] = useState(false);
  const swarmRunsRef = useRef(swarmRuns);
  swarmRunsRef.current = swarmRuns;

  const latestSwarmRun = swarmRuns.length > 0 ? swarmRuns[swarmRuns.length - 1] : null;
  const activeTileRunId =
    (swarmLayout === "tile" || swarmLayout === "split") && latestSwarmRun
      ? latestSwarmRun.id
      : null;

  useEffect(() => {
    if (!activeTileRunId) {
      setSwarmWsConnected(false);
      return;
    }
    let closed = false;
    const pulseTimers: number[] = [];
    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const ws = new WebSocket(`${proto}//${window.location.host}/ws/swarm/${activeTileRunId}`);
    ws.onopen = () => {
      if (!closed) setSwarmWsConnected(true);
    };
    ws.onclose = () => {
      if (!closed) setSwarmWsConnected(false);
    };
    ws.onmessage = (evt) => {
      if (closed) return;
      try {
        const frame = JSON.parse(evt.data) as {
          event: string;
          agent_id?: string;
          data?: Record<string, unknown>;
        };
        const d = frame.data ?? {};
        if (frame.event === "snapshot") {
          const snapPosts = (d.posts as SwarmBoardPost[] | undefined) ?? [];
          const snapAgents = (d.agents as SwarmAgentRecord[] | undefined) ?? [];
          setSwarmBoardPosts(snapPosts);
          setSwarmRuns((prev) =>
            prev.map((r) => (r.id === activeTileRunId ? { ...r, agents: snapAgents } : r))
          );
        } else if (frame.event === "board_post") {
          const post = d as unknown as SwarmBoardPost;
          setSwarmBoardPosts((prev) =>
            prev.some((p) => p.id === post.id) ? prev : [...prev, post]
          );
          if (post.mentions && post.mentions.length > 0) {
            const norm = post.mentions.map((m) => m.replace(/^@/, "").toLowerCase());
            const runObj = swarmRunsRef.current.find((r) => r.id === activeTileRunId);
            const hitIds: Record<string, boolean> = {};
            for (const ag of runObj?.agents ?? []) {
              if (
                norm.includes("all") ||
                norm.includes(ag.id.toLowerCase()) ||
                norm.includes(ag.role.toLowerCase())
              ) {
                hitIds[ag.id] = true;
              }
            }
            setSwarmPulseAgents((prev) => ({ ...prev, ...hitIds }));
            const tid = window.setTimeout(() => {
              if (closed) return;
              setSwarmPulseAgents((prev) => {
                const next = { ...prev };
                for (const k of Object.keys(hitIds)) delete next[k];
                return next;
              });
            }, 2200);
            pulseTimers.push(tid);
          }
        } else if (frame.event === "agent_state") {
          const ag = d as unknown as SwarmAgentRecord;
          setSwarmRuns((prev) =>
            prev.map((r) =>
              r.id === activeTileRunId
                ? {
                    ...r,
                    agents: r.agents.some((a) => a.id === ag.id)
                      ? r.agents.map((a) => (a.id === ag.id ? ag : a))
                      : [...r.agents, ag]
                  }
                : r
            )
          );
        } else if (frame.event === "token" && frame.agent_id) {
          const aid = frame.agent_id;
          const tok = String(d.token ?? "");
          if (tok) setSwarmLiveText((prev) => ({ ...prev, [aid]: (prev[aid] ?? "") + tok }));
        } else if (frame.event === "reasoning" && frame.agent_id) {
          const aid = frame.agent_id;
          const tok = String(d.token ?? "");
          if (tok)
            setSwarmLiveReasoning((prev) => ({ ...prev, [aid]: (prev[aid] ?? "") + tok }));
        }
      } catch {
        // ignore malformed WS frames
      }
    };
    return () => {
      closed = true;
      for (const tid of pulseTimers) window.clearTimeout(tid);
      ws.close();
    };
  }, [activeTileRunId]);

  const fetchWorktrees = async (runId: string) => {
    setWorktreeLoading(true);
    try {
      const res = await fetch(`/api/chat/swarm/${runId}/worktrees`);
      if (res.ok) {
        const data = (await res.json()) as SwarmWorktreeSummaryResponse;
        setWorktreeItems(data.items ?? []);
      }
    } catch {
      // ignore transient errors
    } finally {
      setWorktreeLoading(false);
    }
  };

  useEffect(() => {
    if (!activeTileRunId) {
      setWorktreeItems([]);
      return;
    }
    void fetchWorktrees(activeTileRunId);
  }, [activeTileRunId]);

  const handleMergeWorktree = async (agentId: string) => {
    if (!latestSwarmRun) return;
    const res = await fetch(
      `/api/chat/swarm/${latestSwarmRun.id}/worktrees/${agentId}/merge`,
      { method: "POST" }
    );
    const body = await res.json().catch(() => ({}));
    if (!res.ok || body.ok === false) {
      const conflictNote =
        Array.isArray(body.conflicts) && body.conflicts.length > 0
          ? ` Conflicts: ${body.conflicts.join(", ")}`
          : "";
      throw new Error((body.detail || `HTTP ${res.status}`) + conflictNote);
    }
    await fetchWorktrees(latestSwarmRun.id);
  };

  const handleDiscardWorktree = async (agentId: string) => {
    if (!latestSwarmRun) return;
    const res = await fetch(
      `/api/chat/swarm/${latestSwarmRun.id}/worktrees/${agentId}`,
      { method: "DELETE" }
    );
    const body = await res.json().catch(() => ({}));
    if (!res.ok || body.ok === false) {
      throw new Error(body.detail || `HTTP ${res.status}`);
    }
    await fetchWorktrees(latestSwarmRun.id);
  };

  const handleSteerSwarmAgent = async (agentId: string, content: string) => {
    if (!latestSwarmRun) return;
    const res = await fetch(
      `/api/chat/swarm/${latestSwarmRun.id}/agents/${agentId}/message`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ content })
      }
    );
    if (!res.ok) {
      const b = await res.json().catch(() => ({}));
      throw new Error(b.detail || `HTTP ${res.status}`);
    }
  };

  const handlePostSwarmBoard = async (
    content: string,
    kind: SwarmBoardPostKind,
    mentions: string[]
  ) => {
    if (!latestSwarmRun) return;
    const res = await fetch(`/api/chat/swarm/${latestSwarmRun.id}/board`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ content, kind, mentions })
    });
    if (!res.ok) {
      const b = await res.json().catch(() => ({}));
      throw new Error(b.detail || `HTTP ${res.status}`);
    }
    const post = (await res.json()) as SwarmBoardPost;
    setSwarmBoardPosts((prev) => (prev.some((p) => p.id === post.id) ? prev : [...prev, post]));
  };

  const loadSwarmRuns = async (convId: string) => {
    try {
      const res = await fetch(`/api/chat/conversations/${encodeURIComponent(convId)}/swarms`);
      if (!res.ok) return;
      setSwarmRuns((await res.json()) as SwarmRunRecord[]);
    } catch {
      // non-fatal
    }
  };

  const loadSwarmWorkerMessages = async (agentId: string) => {
    try {
      const res = await fetch(`/api/chat/swarms/agents/${encodeURIComponent(agentId)}/messages`);
      if (!res.ok) return;
      setSwarmWorkerMsgs((await res.json()) as SwarmWorkerMessage[]);
    } catch {
      // non-fatal
    }
  };

  useEffect(() => {
    if (!activeId) {
      setSwarmRuns([]);
      setInspectedSwarm(null);
      setSwarmWorkerMsgs([]);
      return;
    }
    void loadSwarmRuns(activeId);
  }, [activeId]);

  useEffect(() => {
    if (!inspectedSwarm?.agentId) {
      setSwarmWorkerMsgs([]);
      return;
    }
    void loadSwarmWorkerMessages(inspectedSwarm.agentId);
  }, [inspectedSwarm?.agentId]);

  const handleInspectSwarmAgent = (runId: string, agentId: string) => {
    onBeforeInspect?.();
    setInspectedSwarm({ runId, agentId });
  };

  const handleCancelSwarmAgent = async (agentId: string) => {
    try {
      await fetch(`/api/chat/swarms/agents/${encodeURIComponent(agentId)}/cancel`, {
        method: "POST"
      });
      if (activeId) void loadSwarmRuns(activeId);
    } catch (err) {
      onError(err instanceof Error ? err.message : "Failed to cancel swarm worker");
    }
  };

  return {
    swarmRuns,
    setSwarmRuns,
    inspectedSwarm,
    setInspectedSwarm,
    swarmWorkerMsgs,
    swarmLiveText,
    setSwarmLiveText,
    swarmLiveReasoning,
    setSwarmLiveReasoning,
    swarmLayout,
    setSwarmLayout,
    swarmBoardPosts,
    swarmWsConnected,
    swarmPulseAgents,
    worktreeItems,
    worktreeLoading,
    latestSwarmRun,
    fetchWorktrees,
    handleMergeWorktree,
    handleDiscardWorktree,
    handleSteerSwarmAgent,
    handlePostSwarmBoard,
    loadSwarmRuns,
    loadSwarmWorkerMessages,
    handleInspectSwarmAgent,
    handleCancelSwarmAgent
  };
}
