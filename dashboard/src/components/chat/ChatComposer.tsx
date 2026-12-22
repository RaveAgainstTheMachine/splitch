import { useEffect, useMemo, useState } from "react";
import type React from "react";
import {
  AlertTriangle,
  AtSign,
  Camera,
  Globe,
  ImagePlus,
  ShieldAlert,
  SlidersHorizontal,
  Square,
  Thermometer,
  X
} from "lucide-react";
import type {
  AgentStatusState,
  ArtifactRecord,
  ChatMentionRef,
  McpServerConfig,
  SkillItem,
  SwarmAgentRecord
} from "../../types";
import { ComposerPopover, type ComposerPopoverItem } from "./ComposerPopover";
import { ScreenCaptureModal } from "./ScreenCaptureModal";
import { type DraftChatConfig, fmtTokenCompact } from "./chatHelpers";

export interface SamplingConfig {
  temperature: string;
  topP: string;
  topK: string;
  minP: string;
  repeatPenalty: string;
  maxTokens: string;
  seed: string;
  stop: string;
  reasoningEffort: "" | "off" | "low" | "medium" | "high" | "xhigh";
  enableThinking: "" | "on" | "off";
}

export const DEFAULT_SAMPLING: SamplingConfig = {
  temperature: "",
  topP: "",
  topK: "",
  minP: "",
  repeatPenalty: "",
  maxTokens: "",
  seed: "",
  stop: "",
  reasoningEffort: "",
  enableThinking: ""
};

export interface ChatComposerProps {
  formRef: React.RefObject<HTMLFormElement | null>;
  textareaRef: React.RefObject<HTMLTextAreaElement | null>;
  fileInputRef: React.RefObject<HTMLInputElement | null>;
  composerId: string;
  selectedModelCapabilities?: string[];
  dragActive: boolean;
  setDragActive: (val: boolean) => void;
  attachedImages: string[];
  setAttachedImages: React.Dispatch<React.SetStateAction<string[]>>;
  attachedMentions: ChatMentionRef[];
  setAttachedMentions: React.Dispatch<React.SetStateAction<ChatMentionRef[]>>;
  availableSkills: SkillItem[];
  artifacts: ArtifactRecord[];
  swarmAgents: SwarmAgentRecord[];
  workspaceNodeId: string;
  workspaceSubpath: string;
  composerText: string;
  setComposerText: (val: string) => void;
  streaming: boolean;
  agentStatus?: AgentStatusState | null;
  effectiveConfig: DraftChatConfig;
  updateConfig: (patch: Partial<DraftChatConfig>) => void;
  effectiveSkillCount: number;
  effectiveMcpCount: number;
  activeExternalMcps: McpServerConfig[];
  sampling: SamplingConfig;
  setSampling: React.Dispatch<React.SetStateAction<SamplingConfig>>;
  gamingMode: boolean;
  compactNotice: string | null;
  contextStats: { used: number; max: number; estimated: boolean };
  handleSubmit: (e: React.FormEvent<HTMLFormElement>) => void;
  handleFiles: (files: FileList | File[]) => Promise<void>;
  handleComposerKeyDown: (e: React.KeyboardEvent<HTMLTextAreaElement>) => void;
  handlePaste: (e: React.ClipboardEvent<HTMLTextAreaElement>) => void;
  openContextDialog: () => void;
  stopGeneration: () => void;
}

export function ChatComposer({
  formRef,
  textareaRef,
  fileInputRef,
  composerId,
  selectedModelCapabilities = [],
  dragActive,
  setDragActive,
  attachedImages,
  setAttachedImages,
  attachedMentions,
  setAttachedMentions,
  availableSkills,
  artifacts,
  swarmAgents,
  workspaceNodeId,
  workspaceSubpath,
  composerText,
  setComposerText,
  streaming,
  agentStatus,
  effectiveConfig,
  updateConfig,
  effectiveSkillCount,
  effectiveMcpCount,
  activeExternalMcps,
  sampling,
  setSampling,
  gamingMode,
  compactNotice,
  contextStats,
  handleSubmit,
  handleFiles,
  handleComposerKeyDown,
  handlePaste,
  openContextDialog,
  stopGeneration
}: ChatComposerProps) {
  const [samplingOpen, setSamplingOpen] = useState(false);
  const [captureOpen, setCaptureOpen] = useState(false);
  const [caretPos, setCaretPos] = useState(0);
  const [selectedIdx, setSelectedIdx] = useState(0);
  const [dismissedKey, setDismissedKey] = useState<string | null>(null);
  const [remoteFiles, setRemoteFiles] = useState<string[]>([]);
  const [filesLoading, setFilesLoading] = useState(false);

  const trigger = useMemo(() => {
    const pos = Math.max(0, Math.min(caretPos, composerText.length));
    const before = composerText.slice(0, pos);
    const slashMatch = /^\/([^\s/]*)$/.exec(before);
    if (slashMatch) {
      return { mode: "slash" as const, query: slashMatch[1], start: 0, end: pos, key: `slash:${before}` };
    }
    const mentionMatch = /(?:^|\s)@([^\s@]*)$/.exec(before);
    if (mentionMatch) {
      const q = mentionMatch[1];
      const atStart = pos - q.length - 1;
      return { mode: "mention" as const, query: q, start: atStart, end: pos, key: `mention:${atStart}:${q}` };
    }
    return null;
  }, [composerText, caretPos]);

  const popoverOpen = Boolean(trigger && trigger.key !== dismissedKey && !streaming);

  useEffect(() => {
    setSelectedIdx(0);
  }, [trigger?.key]);

  useEffect(() => {
    if (!popoverOpen || trigger?.mode !== "mention" || !workspaceNodeId) {
      return;
    }
    let cancelled = false;
    setFilesLoading(true);
    const timer = window.setTimeout(async () => {
      try {
        const url = `/api/nodes/${encodeURIComponent(workspaceNodeId)}/workspace/files?subpath=${encodeURIComponent(
          workspaceSubpath
        )}&q=${encodeURIComponent(trigger.query)}&limit=20`;
        const res = await fetch(url);
        if (!res.ok) return;
        const data = (await res.json()) as { files?: string[] };
        if (!cancelled) {
          setRemoteFiles(Array.isArray(data.files) ? data.files : []);
        }
      } catch {
        // ignore transient fetch errors while typing
      } finally {
        if (!cancelled) setFilesLoading(false);
      }
    }, 140);
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [popoverOpen, trigger?.mode, trigger?.query, workspaceNodeId, workspaceSubpath]);

  const popoverItems = useMemo<ComposerPopoverItem[]>(() => {
    if (!trigger) return [];
    const q = trigger.query.toLowerCase();
    if (trigger.mode === "slash") {
      const actions: ComposerPopoverItem[] = [
        {
          id: "plan",
          kind: "action",
          label: "/plan",
          description: "Switch to read-only Plan Mode",
          badge: "Action",
          value: "/plan "
        },
        {
          id: "build",
          kind: "action",
          label: "/build",
          description: "Switch to Build Mode (full tools)",
          badge: "Action",
          value: "/build "
        },
        {
          id: "compact",
          kind: "action",
          label: "/compact",
          description: "Compact conversation context now",
          badge: "Action",
          value: "/compact"
        },
        {
          id: "remember",
          kind: "action",
          label: "/remember",
          description: "Save a persistent memory fact",
          badge: "Action",
          value: "/remember "
        },
        {
          id: "swarm",
          kind: "action",
          label: "/swarm",
          description: "Enable Swarm multi-agent mode",
          badge: "Action",
          value: "/swarm "
        },
        {
          id: "web",
          kind: "action",
          label: "/web",
          description: "Enable Web Search for this chat",
          badge: "Action",
          value: "/web "
        },
        {
          id: "clear",
          kind: "action",
          label: "/clear",
          description: "Start a new conversation",
          badge: "Action",
          value: "/clear"
        }
      ];
      const skillItems: ComposerPopoverItem[] = availableSkills.map((sk) => ({
        id: sk.id,
        kind: "skill",
        label: `/${sk.id}`,
        description: sk.description || sk.name,
        badge: "Skill",
        value: `/${sk.id} `
      }));
      return [...actions, ...skillItems]
        .filter(
          (it) =>
            !q ||
            it.label.toLowerCase().includes(q) ||
            it.description.toLowerCase().includes(q)
        )
        .slice(0, 16);
    }

    const gitItems: ComposerPopoverItem[] = [
      {
        id: "git_diff:all",
        kind: "git",
        label: "@git-diff",
        description: "Attach current unstaged workspace diff",
        badge: "Git",
        value: "all"
      },
      {
        id: "git_status:status",
        kind: "git",
        label: "@git-status",
        description: "Attach current Git status & branch",
        badge: "Git",
        value: "status"
      }
    ];
    const artItems: ComposerPopoverItem[] = artifacts.map((art) => ({
      id: `artifact:${art.id}`,
      kind: "artifact",
      label: `@${art.slug}`,
      description: `${art.kind} · v${art.current_version}`,
      badge: "Artifact",
      value: art.id
    }));
    const workerItems: ComposerPopoverItem[] = swarmAgents.map((ag) => ({
      id: `worker:${ag.id}`,
      kind: "worker",
      label: `@${ag.role}`,
      description: `${ag.status} · ${ag.model}`,
      badge: "Worker",
      value: ag.id
    }));
    const fileItems: ComposerPopoverItem[] = remoteFiles.map((fp) => ({
      id: `file:${fp}`,
      kind: "file",
      label: fp,
      description: "Workspace file",
      badge: "File",
      value: fp
    }));

    return [...gitItems, ...artItems, ...workerItems, ...fileItems]
      .filter(
        (it) =>
          !q ||
          it.label.toLowerCase().includes(q) ||
          it.value.toLowerCase().includes(q) ||
          it.description.toLowerCase().includes(q)
      )
      .slice(0, 18);
  }, [trigger, availableSkills, artifacts, swarmAgents, remoteFiles]);

  const handleSelectPopoverItem = (item: ComposerPopoverItem) => {
    if (!trigger) return;
    if (trigger.mode === "slash") {
      const nextText = item.value + composerText.slice(trigger.end);
      setComposerText(nextText);
      setDismissedKey(null);
      window.requestAnimationFrame(() => {
        const el = textareaRef.current;
        if (el) {
          el.focus();
          el.setSelectionRange(item.value.length, item.value.length);
          setCaretPos(item.value.length);
        }
      });
      return;
    }

    const mentionKind: ChatMentionRef["kind"] =
      item.kind === "file"
        ? "file"
        : item.kind === "artifact"
          ? "artifact"
          : item.kind === "worker"
            ? "worker"
            : item.id === "git_status:status"
              ? "git_status"
              : "git_diff";
    const nextRef: ChatMentionRef = {
      kind: mentionKind,
      value: item.value,
      label: item.label.replace(/^@/, "")
    };
    setAttachedMentions((prev) => {
      if (prev.some((m) => m.kind === nextRef.kind && m.value === nextRef.value)) return prev;
      return [...prev, nextRef];
    });
    const beforeAt = composerText.slice(0, trigger.start);
    const afterAt = composerText.slice(trigger.end).replace(/^\s+/, "");
    const nextText = beforeAt + (beforeAt && afterAt && !beforeAt.endsWith(" ") ? " " : "") + afterAt;
    setComposerText(nextText);
    setDismissedKey(null);
    window.requestAnimationFrame(() => {
      const el = textareaRef.current;
      if (el) {
        el.focus();
        el.setSelectionRange(beforeAt.length, beforeAt.length);
        setCaretPos(beforeAt.length);
      }
    });
  };

  const handleWrappedKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if (popoverOpen && popoverItems.length > 0) {
      if (e.key === "ArrowDown") {
        e.preventDefault();
        setSelectedIdx((i) => (i + 1) % popoverItems.length);
        return;
      }
      if (e.key === "ArrowUp") {
        e.preventDefault();
        setSelectedIdx((i) => (i - 1 + popoverItems.length) % popoverItems.length);
        return;
      }
      if (e.key === "Tab" || (e.key === "Enter" && !e.shiftKey)) {
        e.preventDefault();
        const chosen = popoverItems[Math.min(selectedIdx, popoverItems.length - 1)];
        if (chosen) handleSelectPopoverItem(chosen);
        return;
      }
      if (e.key === "Escape" && trigger) {
        e.preventDefault();
        setDismissedKey(trigger.key);
        return;
      }
    }
    handleComposerKeyDown(e);
  };

  const hasCustomSampling = Boolean(
    sampling.temperature ||
      sampling.topP ||
      sampling.topK ||
      sampling.minP ||
      sampling.repeatPenalty ||
      sampling.maxTokens ||
      sampling.seed ||
      sampling.stop ||
      sampling.reasoningEffort ||
      sampling.enableThinking
  );

  const samplingSummary = [
    sampling.temperature ? `T=${sampling.temperature}` : null,
    sampling.reasoningEffort ? `Think=${sampling.reasoningEffort}` : null
  ]
    .filter(Boolean)
    .join(" · ");
  const agentPhaseLabel = agentStatus
    ? agentStatus.phase === "routing"
      ? "Routing…"
      : agentStatus.phase === "thinking"
        ? "Thinking…"
        : agentStatus.phase === "generating"
          ? "Generating response…"
          : agentStatus.phase === "tool"
            ? `Running ${agentStatus.toolName || "tool"}…`
            : `Waiting for approval: ${agentStatus.toolName || "tool"}`
    : "";
  return (
    <div className="chat-composer-shell">
      {streaming && agentStatus && (
        <div className="agent-status-bar" role="status" aria-live="polite">
          <span className="agent-status-dot" aria-hidden="true" />
          {agentStatus.maxRounds > 0 && (
            <span className="agent-status-step">
              Step {agentStatus.round}/{agentStatus.maxRounds}
            </span>
          )}
          <span className="agent-status-phase">{agentPhaseLabel}</span>
          {(agentStatus.node || agentStatus.model) && (
            <span className="agent-status-target muted">
              {[agentStatus.node, agentStatus.model].filter(Boolean).join(" · ")}
            </span>
          )}
        </div>
      )}
      <form
        ref={formRef}
        className={`chat-composer ${dragActive ? "chat-composer--drag" : ""}`}
        onSubmit={handleSubmit}
        onDragOver={(e) => {
          e.preventDefault();
          setDragActive(true);
        }}
        onDragLeave={() => setDragActive(false)}
        onDrop={(e) => {
          e.preventDefault();
          setDragActive(false);
          if (e.dataTransfer.files.length > 0) {
            void handleFiles(e.dataTransfer.files);
          }
        }}
      >
        {attachedImages.length > 0 && (
          <div className="chat-attachments">
            {attachedImages.map((src, i) => (
              <div key={i} className="chat-attachment">
                <img src={src} alt={`Upload ${i + 1}`} />
                <button
                  type="button"
                  className="btn btn--sm btn--ghost"
                  aria-label="Remove attachment"
                  onClick={() => setAttachedImages((prev) => prev.filter((_, idx) => idx !== i))}
                >
                  <X size={12} aria-hidden="true" />
                </button>
              </div>
            ))}
          </div>
        )}

        {popoverOpen && trigger && (
          <ComposerPopover
            mode={trigger.mode}
            items={popoverItems}
            selectedIndex={Math.min(selectedIdx, Math.max(0, popoverItems.length - 1))}
            loading={filesLoading}
            onHoverIndex={setSelectedIdx}
            onSelect={handleSelectPopoverItem}
          />
        )}

        {attachedMentions.length > 0 && (
          <div className="composer-mentions" aria-label="Pinned context mentions">
            {attachedMentions.map((m) => (
              <span key={`${m.kind}:${m.value}`} className="composer-mention-chip">
                <AtSign size={11} aria-hidden="true" />
                <span>{m.label || m.value}</span>
                <button
                  type="button"
                  className="composer-mention-chip__rm"
                  aria-label={`Remove mention ${m.label || m.value}`}
                  onClick={() =>
                    setAttachedMentions((prev) =>
                      prev.filter((it) => !(it.kind === m.kind && it.value === m.value))
                    )
                  }
                >
                  <X size={10} aria-hidden="true" />
                </button>
              </span>
            ))}
          </div>
        )}

        {attachedImages.length > 0 &&
          effectiveConfig.model !== "auto" &&
          !selectedModelCapabilities.includes("vision") && (
            <div
              className="composer-vision-warn muted"
              role="status"
              style={{ fontSize: "0.75rem", padding: "0.25rem 0.5rem 0", color: "var(--warn)" }}
            >
              Selected model may not support vision — switch to a vision-capable model (e.g. VL / Qwen4 + mmproj) or <code>auto</code>.
            </div>
          )}

        <label htmlFor={composerId} className="visually-hidden">
          Message Splitch
        </label>
        <textarea
          ref={textareaRef}
          id={composerId}
          className="chat-composer__input"
          value={composerText}
          onChange={(e) => {
            setComposerText(e.target.value);
            setCaretPos(e.target.selectionStart ?? e.target.value.length);
            setDismissedKey(null);
          }}
          onSelect={(e) => setCaretPos(e.currentTarget.selectionStart ?? composerText.length)}
          onKeyDown={handleWrappedKeyDown}
          onPaste={handlePaste}
          placeholder="Message Splitch… (/ for actions & skills, @ for context)"
          disabled={streaming}
        />

        <div className="chat-composer__bar">
          <div className="row-actions">
            <input
              ref={fileInputRef}
              type="file"
              accept="image/*"
              multiple
              hidden
              onChange={(e) => {
                if (e.target.files) void handleFiles(e.target.files);
                e.target.value = "";
              }}
            />
            <button
              type="button"
              className="btn btn--sm composer-chip"
              disabled={streaming}
              onClick={() => fileInputRef.current?.click()}
              title="Attach image for vision models"
            >
              <ImagePlus size={13} aria-hidden="true" />
              Image
            </button>
            <button
              type="button"
              className="btn btn--sm composer-chip"
              data-action="capture-screen"
              disabled={streaming}
              onClick={() => setCaptureOpen(true)}
              title="Capture and annotate screen/window for visual context"
            >
              <Camera size={13} aria-hidden="true" />
              Capture
            </button>

            <button
              type="button"
              className={`btn btn--sm composer-chip ${
                effectiveConfig.web_search_enabled ? "composer-chip--active" : ""
              }`}
              aria-pressed={effectiveConfig.web_search_enabled}
              disabled={streaming}
              onClick={() =>
                updateConfig({ web_search_enabled: !effectiveConfig.web_search_enabled })
              }
              title="Enable web_search and web_fetch tools for live web lookups"
            >
              <Globe size={13} aria-hidden="true" />
              Web Search
            </button>

            <div
              className="composer-mode-group"
              role="group"
              aria-label="Agent Mode"
            >
              <button
                type="button"
                className={`btn btn--sm composer-chip ${
                  effectiveConfig.agent_mode === "plan" ? "composer-chip--active" : ""
                }`}
                disabled={streaming}
                aria-pressed={effectiveConfig.agent_mode === "plan"}
                onClick={() => updateConfig({ agent_mode: "plan" })}
                title="Plan Mode (read-only exploration + write_artifact)"
              >
                Plan
              </button>
              <button
                type="button"
                className={`btn btn--sm composer-chip ${
                  effectiveConfig.agent_mode !== "plan" ? "composer-chip--active" : ""
                }`}
                disabled={streaming}
                aria-pressed={effectiveConfig.agent_mode !== "plan"}
                onClick={() => updateConfig({ agent_mode: "build" })}
                title="Build Mode (full workspace editing & shell)"
              >
                Build
              </button>
            </div>

            <button
              type="button"
              className="btn btn--sm composer-chip"
              disabled={streaming}
              onClick={openContextDialog}
              title="Configure System Prompt, Skills, MCP Servers & Context Compaction"
            >
              <SlidersHorizontal size={13} aria-hidden="true" />
              Context
              {effectiveSkillCount + effectiveMcpCount > 0 && (
                <span>({effectiveSkillCount + effectiveMcpCount})</span>
              )}
            </button>

            {activeExternalMcps.length > 0 && (
              <span
                className="pill pill--warn"
                title={`External MCP active (${activeExternalMcps.map((m) => m.name).join(", ")}) — tool calls send data outside your local network and pause for approval`}
              >
                <ShieldAlert size={11} aria-hidden="true" /> Ext MCP ({activeExternalMcps.length})
              </span>
            )}

            <div className="sampling-anchor">
              <button
                type="button"
                className={`btn btn--sm composer-chip ${
                  hasCustomSampling ? "composer-chip--active" : ""
                }`}
                aria-expanded={samplingOpen}
                disabled={streaming}
                onClick={() => setSamplingOpen((v) => !v)}
                title="Sampling & Reasoning Effort controls"
              >
                <Thermometer size={12} aria-hidden="true" />
                {samplingSummary || "Sampling"}
              </button>

              {samplingOpen && (
                <div className="sampling-popover" role="region" aria-label="Sampling & Reasoning">
                  <div className="panel-head" style={{ marginBottom: "0.5rem" }}>
                    <strong>Sampling &amp; Reasoning</strong>
                    <div className="row-actions" style={{ flexWrap: "wrap" }}>
                      <button
                        type="button"
                        className="btn btn--sm"
                        onClick={() =>
                          setSampling({
                            ...DEFAULT_SAMPLING,
                            temperature: "0.2",
                            topP: "0.9"
                          })
                        }
                      >
                        Coding
                      </button>
                      <button
                        type="button"
                        className="btn btn--sm"
                        onClick={() =>
                          setSampling({
                            ...DEFAULT_SAMPLING,
                            temperature: "0.7",
                            topP: "0.95"
                          })
                        }
                      >
                        Balanced
                      </button>
                      <button
                        type="button"
                        className="btn btn--sm"
                        onClick={() =>
                          setSampling({
                            ...DEFAULT_SAMPLING,
                            temperature: "1.0",
                            minP: "0.05"
                          })
                        }
                      >
                        Creative
                      </button>
                      <button
                        type="button"
                        className="btn btn--sm"
                        onClick={() =>
                          setSampling({
                            ...DEFAULT_SAMPLING,
                            temperature: "0.6",
                            reasoningEffort: "high",
                            enableThinking: "on"
                          })
                        }
                      >
                        Reasoning
                      </button>
                      <button
                        type="button"
                        className="btn btn--sm btn--ghost"
                        onClick={() => setSampling(DEFAULT_SAMPLING)}
                      >
                        Reset
                      </button>
                    </div>
                  </div>

                  <div className="two-col" style={{ gap: "0.45rem" }}>
                    <label className="media-field">
                      <span>Temperature</span>
                      <input
                        type="number"
                        min={0}
                        max={2}
                        step={0.05}
                        value={sampling.temperature}
                        onChange={(e) => setSampling((p) => ({ ...p, temperature: e.target.value }))}
                        placeholder="auto"
                      />
                    </label>
                    <label className="media-field">
                      <span>Top P</span>
                      <input
                        type="number"
                        min={0}
                        max={1}
                        step={0.05}
                        value={sampling.topP}
                        onChange={(e) => setSampling((p) => ({ ...p, topP: e.target.value }))}
                        placeholder="auto"
                      />
                    </label>
                    <label className="media-field">
                      <span>Top K</span>
                      <input
                        type="number"
                        min={0}
                        max={500}
                        value={sampling.topK}
                        onChange={(e) => setSampling((p) => ({ ...p, topK: e.target.value }))}
                        placeholder="auto"
                      />
                    </label>
                    <label className="media-field">
                      <span>Min P</span>
                      <input
                        type="number"
                        min={0}
                        max={1}
                        step={0.01}
                        value={sampling.minP}
                        onChange={(e) => setSampling((p) => ({ ...p, minP: e.target.value }))}
                        placeholder="auto"
                      />
                    </label>
                    <label className="media-field">
                      <span>Repeat Penalty</span>
                      <input
                        type="number"
                        min={0.5}
                        max={2.5}
                        step={0.05}
                        value={sampling.repeatPenalty}
                        onChange={(e) =>
                          setSampling((p) => ({ ...p, repeatPenalty: e.target.value }))
                        }
                        placeholder="auto"
                      />
                    </label>
                    <label className="media-field">
                      <span>Max Tokens</span>
                      <input
                        type="number"
                        min={1}
                        max={262144}
                        value={sampling.maxTokens}
                        onChange={(e) => setSampling((p) => ({ ...p, maxTokens: e.target.value }))}
                        placeholder="auto"
                      />
                    </label>
                    <label className="media-field">
                      <span>Reasoning Effort</span>
                      <select
                        value={sampling.reasoningEffort}
                        onChange={(e) =>
                          setSampling((p) => ({
                            ...p,
                            reasoningEffort: e.target.value as SamplingConfig["reasoningEffort"]
                          }))
                        }
                      >
                        <option value="">Auto</option>
                        <option value="off">Off</option>
                        <option value="low">Low</option>
                        <option value="medium">Medium</option>
                        <option value="high">High</option>
                        <option value="xhigh">Extra High</option>
                      </select>
                    </label>
                    <label className="media-field">
                      <span>Thinking Tokens</span>
                      <select
                        value={sampling.enableThinking}
                        onChange={(e) =>
                          setSampling((p) => ({
                            ...p,
                            enableThinking: e.target.value as SamplingConfig["enableThinking"]
                          }))
                        }
                      >
                        <option value="">Auto</option>
                        <option value="on">Enable Thinking</option>
                        <option value="off">Disable Thinking</option>
                      </select>
                    </label>
                    <label className="media-field">
                      <span>Seed</span>
                      <input
                        type="number"
                        value={sampling.seed}
                        onChange={(e) => setSampling((p) => ({ ...p, seed: e.target.value }))}
                        placeholder="random"
                      />
                    </label>
                    <label className="media-field">
                      <span>Stop Sequences (comma)</span>
                      <input
                        value={sampling.stop}
                        onChange={(e) => setSampling((p) => ({ ...p, stop: e.target.value }))}
                        placeholder="END, ###"
                      />
                    </label>
                  </div>
                </div>
              )}
            </div>

            {gamingMode && (
              <span className="pill pill--warn">
                <AlertTriangle size={11} aria-hidden="true" /> Gaming Yield
              </span>
            )}
          </div>

          <div className="row-actions">
            {compactNotice && <span className="pill pill--ok">{compactNotice}</span>}
            <button
              type="button"
              className="composer-tokens"
              onClick={openContextDialog}
              title={`Context window: ${contextStats.used.toLocaleString()} / ${contextStats.max.toLocaleString()} tokens (${
                effectiveConfig.auto_compact ? "Auto-Compact ON" : "Auto-Compact OFF"
              }) — click to configure or compact`}
            >
              {fmtTokenCompact(contextStats.used)} / {fmtTokenCompact(contextStats.max)}
            </button>
            {streaming ? (
              <button type="button" className="btn btn--danger" onClick={stopGeneration}>
                <Square size={13} aria-hidden="true" />
                Stop
              </button>
            ) : (
              <button
                type="submit"
                className="btn btn--accent chat-send-btn"
                disabled={!composerText.trim() && attachedImages.length === 0}
              >
                Send
              </button>
            )}
          </div>
        </div>
      </form>
      {captureOpen && (
        <ScreenCaptureModal
          open={captureOpen}
          onClose={() => setCaptureOpen(false)}
          onAttachImage={(dataUrl) =>
            setAttachedImages((prev) => (prev.length < 4 ? [...prev, dataUrl] : prev))
          }
        />
      )}
      <p className="chat-disclaimer">
        Splitch is AI and can make mistakes — including in text, code, images and video. Check important output.
      </p>
    </div>
  );
}
