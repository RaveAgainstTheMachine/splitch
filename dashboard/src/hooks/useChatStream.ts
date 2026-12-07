import { useEffect, useRef, useState } from "react";
import type { SamplingConfig } from "../components/chat/ChatComposer";
import { parseSseChunk, type DraftChatConfig } from "../components/chat/chatHelpers";
import type {
  AgentStatusState,
  AgentStepItem,
  ArtifactRecord,
  ChatMentionRef,
  ChatMessageRecord,
  ConversationSummary,
  PendingApproval,
  RulesAuditSnapshot,
  SkillItem,
  SwarmAgentRecord,
  SwarmRunRecord,
  ToolCallRecord
} from "../types";

export interface UseChatStreamOptions {
  activeId: string | null;
  skills: SkillItem[];
  effectiveConfig: DraftChatConfig;
  sampling: SamplingConfig;
  completionNotifications: boolean;
  inspectedSwarm: { runId: string; agentId: string } | null;
  onError: (msg: string | null) => void;
  updateConfig: (patch: Partial<DraftChatConfig>) => void;
  compactNow: () => Promise<void>;
  createConversation: () => Promise<ConversationSummary | null>;
  loadMessages: (convId: string) => Promise<void>;
  loadSwarmRuns: (convId: string) => Promise<void>;
  loadSwarmWorkerMessages: (agentId: string) => Promise<void>;
  loadConversations: (selectFirst?: boolean) => Promise<unknown>;
  setMessages: React.Dispatch<React.SetStateAction<ChatMessageRecord[]>>;
  setConversations: React.Dispatch<React.SetStateAction<ConversationSummary[]>>;
  setCompacting: React.Dispatch<React.SetStateAction<boolean>>;
  setCompactNotice: React.Dispatch<React.SetStateAction<string | null>>;
  setConvArtifacts: React.Dispatch<React.SetStateAction<ArtifactRecord[]>>;
  setSelectedArtifactId: React.Dispatch<React.SetStateAction<string | null>>;
  setArtifactPaneOpen: React.Dispatch<React.SetStateAction<boolean>>;
  setRulesAudit: React.Dispatch<React.SetStateAction<RulesAuditSnapshot | null>>;
  setSwarmRuns: React.Dispatch<React.SetStateAction<SwarmRunRecord[]>>;
  setSwarmLiveText: React.Dispatch<React.SetStateAction<Record<string, string>>>;
  setSwarmLiveReasoning: React.Dispatch<React.SetStateAction<Record<string, string>>>;
}

export function useChatStream({
  activeId,
  skills,
  effectiveConfig,
  sampling,
  completionNotifications,
  inspectedSwarm,
  onError,
  updateConfig,
  compactNow,
  createConversation,
  loadMessages,
  loadSwarmRuns,
  loadSwarmWorkerMessages,
  loadConversations,
  setMessages,
  setConversations,
  setCompacting,
  setCompactNotice,
  setConvArtifacts,
  setSelectedArtifactId,
  setArtifactPaneOpen,
  setRulesAudit,
  setSwarmRuns,
  setSwarmLiveText,
  setSwarmLiveReasoning
}: UseChatStreamOptions) {
  const [streaming, setStreaming] = useState(false);
  const [agentStatus, setAgentStatus] = useState<AgentStatusState | null>(null);
  const [streamingDraft, setStreamingDraft] = useState<ChatMessageRecord | null>(null);
  const [streamingTools, setStreamingTools] = useState<ChatMessageRecord[]>([]);
  const [pendingApprovals, setPendingApprovals] = useState<Record<string, PendingApproval>>({});
  const abortRef = useRef<AbortController | null>(null);
  const noticeTimerRef = useRef<number | null>(null);
  const rafIdRef = useRef<number | null>(null);
  const pendingDraftRef = useRef<ChatMessageRecord | null>(null);

  const cancelDraftFlush = () => {
    if (rafIdRef.current !== null) {
      window.cancelAnimationFrame(rafIdRef.current);
      rafIdRef.current = null;
    }
    pendingDraftRef.current = null;
  };

  const scheduleDraftFlush = (draft: ChatMessageRecord) => {
    pendingDraftRef.current = { ...draft };
    if (typeof window.requestAnimationFrame !== "function") {
      setStreamingDraft(pendingDraftRef.current);
      pendingDraftRef.current = null;
      return;
    }
    if (rafIdRef.current === null) {
      rafIdRef.current = window.requestAnimationFrame(() => {
        rafIdRef.current = null;
        const next = pendingDraftRef.current;
        pendingDraftRef.current = null;
        if (next) setStreamingDraft(next);
      });
    }
  };

  useEffect(() => {
    return () => {
      abortRef.current?.abort();
      cancelDraftFlush();
      if (noticeTimerRef.current !== null) {
        window.clearTimeout(noticeTimerRef.current);
      }
    };
  }, []);

  const showToast = (msg: string, durationMs = 3000) => {
    setCompactNotice(msg);
    if (noticeTimerRef.current !== null) {
      window.clearTimeout(noticeTimerRef.current);
    }
    noticeTimerRef.current = window.setTimeout(() => {
      noticeTimerRef.current = null;
      setCompactNotice(null);
    }, durationMs);
  };

  const sendPrompt = async (
    promptText: string,
    promptImages: string[],
    convOverride?: string,
    promptMentions?: ChatMentionRef[]
  ) => {
    const trimmed = promptText.trim();
    const mentionsToSend = promptMentions ?? [];
    if (!trimmed && promptImages.length === 0 && mentionsToSend.length === 0) return;
    if (streaming) return;

    let effectivePrompt = trimmed;
    const invokeSkills: string[] = [];

    if (effectivePrompt.startsWith("/")) {
      const spaceIdx = effectivePrompt.search(/\s/);
      const cmd = (spaceIdx === -1 ? effectivePrompt : effectivePrompt.slice(0, spaceIdx))
        .slice(1)
        .toLowerCase();
      const rest = spaceIdx === -1 ? "" : effectivePrompt.slice(spaceIdx).trim();

      if (cmd === "plan") {
        updateConfig({ agent_mode: "plan" });
        if (!rest && promptImages.length === 0 && mentionsToSend.length === 0) {
          showToast("Switched to Plan Mode (read-only)");
          return;
        }
        effectivePrompt = rest;
      } else if (cmd === "build") {
        updateConfig({ agent_mode: "build" });
        if (!rest && promptImages.length === 0 && mentionsToSend.length === 0) {
          showToast("Switched to Build Mode");
          return;
        }
        effectivePrompt = rest;
      } else if (cmd === "compact") {
        await compactNow();
        return;
      } else if (cmd === "clear") {
        await createConversation();
        return;
      } else if (cmd === "swarm") {
        updateConfig({ swarm_enabled: true });
        if (!rest && promptImages.length === 0 && mentionsToSend.length === 0) {
          showToast("Enabled Swarm Mode");
          return;
        }
        effectivePrompt = rest;
      } else if (cmd === "web") {
        updateConfig({ web_search_enabled: true });
        if (!rest && promptImages.length === 0 && mentionsToSend.length === 0) {
          showToast("Enabled Web Search");
          return;
        }
        effectivePrompt = rest;
      } else {
        const matchedSkill = skills.find((s) => s.id.toLowerCase() === cmd);
        if (matchedSkill) {
          invokeSkills.push(matchedSkill.id);
          if (!rest && promptImages.length === 0 && mentionsToSend.length === 0) {
            const next = Array.from(
              new Set([...(effectiveConfig.enabled_skills ?? []), matchedSkill.id])
            );
            updateConfig({ enabled_skills: next });
            showToast(`Enabled skill /${matchedSkill.id}`);
            return;
          }
          effectivePrompt = rest;
        }
      }
    }

    let targetId = convOverride ?? activeId;
    if (!targetId) {
      const created = await createConversation();
      if (!created) return;
      targetId = created.id;
    }

    onError(null);
    setStreaming(true);
    setAgentStatus({ round: 1, maxRounds: 0, phase: "routing" });
    setPendingApprovals({});
    setStreamingTools([]);

    const tempUserId = `temp-user-${Date.now()}`;
    const optimisticUser: ChatMessageRecord = {
      id: tempUserId,
      conversation_id: targetId,
      role: "user",
      content: effectivePrompt,
      reasoning: "",
      images: promptImages,
      tool_calls: [],
      tool_call_id: null,
      tool_name: null,
      meta: {},
      created_at: Date.now() / 1000
    };
    setMessages((prev) => [...prev, optimisticUser]);

    const controller = new AbortController();
    abortRef.current = controller;

    let activeDraft: ChatMessageRecord | null = null;
    let activeRoundTools: ChatMessageRecord[] = [];
    let roundIdx = 0;

    try {
      const bodyPayload: Record<string, unknown> = {
        content: effectivePrompt,
        images: promptImages,
        mentions: mentionsToSend,
        invoke_skills: invokeSkills
      };
      const optFloat = (v: string) => {
        const n = v.trim() !== "" ? Number(v) : Number.NaN;
        return Number.isFinite(n) ? n : undefined;
      };
      const optInt = (v: string) => {
        const n = v.trim() !== "" ? Number.parseInt(v, 10) : Number.NaN;
        return Number.isFinite(n) ? n : undefined;
      };
      const t = optFloat(sampling.temperature);
      const tp = optFloat(sampling.topP);
      const tk = optInt(sampling.topK);
      const mp = optFloat(sampling.minP);
      const rp = optFloat(sampling.repeatPenalty);
      const mt = optInt(sampling.maxTokens);
      const sd = optInt(sampling.seed);
      const stopSeqs = sampling.stop
        .split(",")
        .map((s) => s.trim())
        .filter(Boolean);
      if (t !== undefined) bodyPayload.temperature = t;
      if (tp !== undefined) bodyPayload.top_p = tp;
      if (tk !== undefined) bodyPayload.top_k = tk;
      if (mp !== undefined) bodyPayload.min_p = mp;
      if (rp !== undefined) bodyPayload.repeat_penalty = rp;
      if (mt !== undefined) bodyPayload.max_tokens = mt;
      if (sd !== undefined) bodyPayload.seed = sd;
      if (stopSeqs.length > 0) bodyPayload.stop = stopSeqs;
      if (sampling.reasoningEffort) bodyPayload.reasoning_effort = sampling.reasoningEffort;
      if (sampling.enableThinking) {
        bodyPayload.enable_thinking = sampling.enableThinking === "on";
      }

      const res = await fetch(`/api/chat/conversations/${encodeURIComponent(targetId)}/send`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(bodyPayload),
        signal: controller.signal
      });
      if (!res.ok || !res.body) {
        const errBody = await res.json().catch(() => ({}));
        throw new Error(errBody.detail || `HTTP ${res.status}`);
      }

      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";

      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });

        let splitIdx = buffer.indexOf("\n\n");
        while (splitIdx !== -1) {
          const rawBlock = buffer.slice(0, splitIdx);
          buffer = buffer.slice(splitIdx + 2);
          splitIdx = buffer.indexOf("\n\n");

          const parsed = parseSseChunk(rawBlock);
          if (!parsed) continue;
          const { event, data } = parsed;

          if (event === "user_saved") {
            const saved = data as unknown as ChatMessageRecord;
            setMessages((prev) => prev.map((m) => (m.id === tempUserId ? saved : m)));
          } else if (event === "compacting") {
            setCompacting(true);
            setCompactNotice("Auto-compacting earlier messages…");
          } else if (event === "compacted") {
            setCompacting(false);
            setCompactNotice(
              `Auto-compacted ${String(data.compacted_messages ?? 0)} older messages`
            );
            setConversations((prev) =>
              prev.map((c) =>
                c.id === targetId
                  ? {
                      ...c,
                      compacted_summary: String(data.summary ?? ""),
                      compacted_through_ts: Number(data.compacted_through_ts ?? 0)
                    }
                  : c
              )
            );
            if (noticeTimerRef.current !== null) window.clearTimeout(noticeTimerRef.current);
            noticeTimerRef.current = window.setTimeout(() => {
              noticeTimerRef.current = null;
              setCompactNotice(null);
            }, 5000);
          } else if (event === "memory_recalled") {
            const cnt = Number(data.count ?? 0);
            if (cnt > 0) {
              showToast(`Recalled ${cnt} long-term memor${cnt === 1 ? "y" : "ies"}`, 4000);
            }
          } else if (event === "artifact_updated") {
            const art = data as unknown as ArtifactRecord;
            if (art?.id) {
              setConvArtifacts((prev) => [art, ...prev.filter((a) => a.id !== art.id)]);
              setSelectedArtifactId(art.id);
              setArtifactPaneOpen(true);
            }
          } else if (event === "steps_updated") {
            const nextSteps = (data.steps as AgentStepItem[] | undefined) ?? [];
            const targetConvId = String(data.conversation_id ?? activeId ?? "");
            setConversations((prev) =>
              prev.map((c) => (c.id === targetConvId ? { ...c, steps: nextSteps } : c))
            );
          } else if (event === "meta") {
            cancelDraftFlush();
            if (activeDraft) {
              const completedDraft = activeDraft;
              const completedTools = activeRoundTools;
              setMessages((prev) => [...prev, completedDraft, ...completedTools]);
              activeRoundTools = [];
              setStreamingTools([]);
            }
            if (data.rules_audit) {
              setRulesAudit(data.rules_audit as RulesAuditSnapshot);
            }
            roundIdx += 1;
            activeDraft = {
              id: `stream-asst-${roundIdx}-${Date.now()}`,
              conversation_id: targetId,
              role: "assistant",
              content: "",
              reasoning: "",
              images: [],
              tool_calls: [],
              tool_call_id: null,
              tool_name: null,
              meta: {
                node: String(data.node ?? ""),
                model: String(data.model ?? ""),
                fallback_reason: (data.fallback_reason as string | null) ?? null,
                rules_audit: (data.rules_audit as RulesAuditSnapshot | undefined) ?? undefined
              },
              created_at: Date.now() / 1000
            };
            setStreamingDraft({ ...activeDraft });
            setAgentStatus({
              round: Number(data.round ?? roundIdx),
              maxRounds: Number(data.max_rounds ?? 0),
              phase: "thinking",
              node: String(data.node ?? ""),
              model: String(data.model ?? "")
            });
          } else if (event === "reasoning" && activeDraft) {
            activeDraft.reasoning += String(data.text ?? "");
            scheduleDraftFlush(activeDraft);
            setAgentStatus((prev) => (prev ? { ...prev, phase: "thinking" } : prev));
          } else if (event === "token" && activeDraft) {
            activeDraft.content += String(data.text ?? "");
            scheduleDraftFlush(activeDraft);
            setAgentStatus((prev) => (prev ? { ...prev, phase: "generating" } : prev));
          } else if (event === "tool_call" && activeDraft) {
            cancelDraftFlush();
            const tc: ToolCallRecord = {
              id: String(data.id ?? ""),
              type: "function",
              function: {
                name: String(data.name ?? ""),
                arguments: JSON.stringify(data.arguments ?? {}, null, 2)
              }
            };
            activeDraft.tool_calls = [...activeDraft.tool_calls, tc];
            setStreamingDraft({ ...activeDraft });
            setAgentStatus((prev) =>
              prev ? { ...prev, phase: "tool", toolName: tc.function.name } : prev
            );
          } else if (event === "approval_required") {
            const appr: PendingApproval = {
              approval_id: String(data.approval_id ?? ""),
              tool_call_id: String(data.tool_call_id ?? ""),
              name: String(data.name ?? ""),
              arguments: (data.arguments as Record<string, unknown>) ?? {},
              exec_node: String(data.exec_node ?? ""),
              sandbox: (data.sandbox as string | null) ?? null,
              swarm_agent_id: (data.swarm_agent_id as string | null) ?? null,
              swarm_role: (data.swarm_role as string | null) ?? null
            };
            setPendingApprovals((prev) => ({ ...prev, [appr.tool_call_id]: appr }));
            setAgentStatus((prev) =>
              prev ? { ...prev, phase: "approval", toolName: appr.name } : prev
            );
          } else if (event === "swarm_run_started") {
            const run = data as unknown as SwarmRunRecord;
            setSwarmRuns((prev) => [...prev.filter((r) => r.id !== run.id), run]);
          } else if (event === "swarm_agent_update") {
            const ag = data as unknown as SwarmAgentRecord;
            setSwarmRuns((prev) =>
              prev.map((r) =>
                r.id === ag.run_id
                  ? {
                      ...r,
                      agents: r.agents.some((x) => x.id === ag.id)
                        ? r.agents.map((x) => (x.id === ag.id ? ag : x))
                        : [...r.agents, ag]
                    }
                  : r
              )
            );
            if (ag.status === "done" || ag.status === "error" || ag.status === "cancelled") {
              setSwarmLiveText((prev) => {
                const next = { ...prev };
                delete next[ag.id];
                return next;
              });
              setSwarmLiveReasoning((prev) => {
                const next = { ...prev };
                delete next[ag.id];
                return next;
              });
              if (inspectedSwarm?.agentId === ag.id) {
                void loadSwarmWorkerMessages(ag.id);
              }
            }
          } else if (event === "swarm_agent_token") {
            const aid = String(data.agent_id ?? "");
            const kind = String(data.kind ?? "token");
            const txt = String(data.text ?? "");
            if (kind === "reasoning") {
              setSwarmLiveReasoning((prev) => ({ ...prev, [aid]: (prev[aid] ?? "") + txt }));
            } else {
              setSwarmLiveText((prev) => ({ ...prev, [aid]: (prev[aid] ?? "") + txt }));
            }
          } else if (event === "swarm_agent_tool") {
            const aid = String(data.agent_id ?? "");
            if (inspectedSwarm?.agentId === aid) {
              void loadSwarmWorkerMessages(aid);
            }
          } else if (event === "swarm_run_done") {
            const rid = String(data.run_id ?? "");
            const st = String(data.status ?? "done") as SwarmRunRecord["status"];
            const ags = (data.agents as SwarmAgentRecord[] | undefined) ?? undefined;
            setSwarmRuns((prev) =>
              prev.map((r) =>
                r.id === rid ? { ...r, status: st, agents: ags ?? r.agents } : r
              )
            );
          } else if (event === "tool_result") {
            const tcId = String(data.id ?? "");
            setPendingApprovals((prev) => {
              const copy = { ...prev };
              delete copy[tcId];
              return copy;
            });
            setAgentStatus((prev) =>
              prev ? { ...prev, phase: "routing", toolName: undefined } : prev
            );
            const toolRec: ChatMessageRecord = {
              id: `stream-tool-${tcId}-${Date.now()}`,
              conversation_id: targetId,
              role: "tool",
              content: String(data.output ?? ""),
              reasoning: "",
              images: [],
              tool_calls: [],
              tool_call_id: tcId,
              tool_name: String(data.name ?? ""),
              meta: {
                ok: Boolean(data.ok),
                diff: (data.diff as string | null) ?? null,
                verification:
                  (data.verification as ChatMessageRecord["meta"]["verification"]) ?? null,
                sandbox: (data.sandbox as string | null) ?? null,
                media_url: (data.media_url as string | null) ?? null,
                media_kind: (data.media_kind as "image" | "video" | null) ?? null
              },
              created_at: Date.now() / 1000
            };
            activeRoundTools = [...activeRoundTools, toolRec];
            setStreamingTools([...activeRoundTools]);
          } else if (event === "error") {
            onError(String(data.message ?? "Chat stream error"));
          } else if (event === "done") {
            cancelDraftFlush();
            activeDraft = null;
            activeRoundTools = [];
            setStreamingDraft(null);
            setStreamingTools([]);
          }
        }
      }

      await loadMessages(targetId);
      await loadSwarmRuns(targetId);
      await loadConversations(false);
      if (
        completionNotifications &&
        typeof document !== "undefined" &&
        document.hidden &&
        typeof Notification !== "undefined" &&
        Notification.permission === "granted"
      ) {
        new Notification("Splitch", { body: "Agent response finished" });
      }
    } catch (err) {
      if (err instanceof DOMException && err.name === "AbortError") {
        if (activeDraft) {
          const stoppedDraft: ChatMessageRecord = {
            ...activeDraft,
            meta: { ...activeDraft.meta, stopped: true }
          };
          setMessages((prev) => [...prev, stoppedDraft, ...activeRoundTools]);
        }
      } else {
        onError(err instanceof Error ? err.message : "Chat request failed");
      }
    } finally {
      cancelDraftFlush();
      abortRef.current = null;
      setStreaming(false);
      setAgentStatus(null);
      setStreamingDraft(null);
      setStreamingTools([]);
      setPendingApprovals({});
    }
  };

  const stopGeneration = () => {
    abortRef.current?.abort();
  };

  const clearStreamingState = () => {
    cancelDraftFlush();
    setStreamingDraft(null);
    setStreamingTools([]);
  };

  const resolveApproval = async (appr: PendingApproval, approved: boolean) => {
    try {
      const res = await fetch(`/api/chat/approvals/${encodeURIComponent(appr.approval_id)}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ approved })
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      setPendingApprovals((prev) => {
        const copy = { ...prev };
        delete copy[appr.tool_call_id];
        return copy;
      });
    } catch (err) {
      onError(err instanceof Error ? err.message : "Failed to submit approval");
    }
  };

  return {
    streaming,
    agentStatus,
    streamingDraft,
    streamingTools,
    pendingApprovals,
    sendPrompt,
    stopGeneration,
    resolveApproval,
    clearStreamingState
  };
}
