import { memo } from "react";
import type React from "react";
import type { Components } from "react-markdown";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import {
  ArrowDown,
  BookmarkPlus,
  Brain,
  Check,
  Copy,
  GitFork,
  Minimize2,
  Pencil,
  RotateCcw,
  ShieldAlert,
  ShieldCheck,
  Terminal,
  Undo2,
  User,
  X,
  Zap
} from "lucide-react";
import {
  inferArtifactTitle,
  type InspectedArtifact,
  isRunnableArtifact
} from "../ArtifactPreview";
import { SplitchLogo } from "../SplitchLogo";
import { DiffViewer } from "./ChatCodeBlocks";
import { SwarmCard } from "./SwarmCard";
import type {
  ChatMessageRecord,
  ConversationSummary,
  NodeStatus,
  PendingApproval,
  SwarmRunRecord
} from "../../types";
import type { ThinkingDisplay } from "../../types";

export interface ChatMessageListProps {
  activeId: string | null;
  activeConv: ConversationSummary | null;
  visibleMessages: ChatMessageRecord[];
  messages: ChatMessageRecord[];
  nodes: NodeStatus[];
  streaming: boolean;
  copiedMsgId: string | null;
  toolResultsByCallId: Record<string, ChatMessageRecord>;
  pendingApprovals: Record<string, PendingApproval>;
  thinkingDisplay?: ThinkingDisplay;
  inspectedArtifact: InspectedArtifact | null;
  markdownComponents: Components;
  threadRef: React.RefObject<HTMLDivElement | null>;
  latestMsgRef: React.RefObject<HTMLElement | null>;
  bottomSentinelRef: React.RefObject<HTMLDivElement | null>;
  handleThreadScroll: () => void;
  jumpToBottom: () => void;
  openArtifactInPane: (art: InspectedArtifact) => void;
  resolveApproval: (approval: PendingApproval, approved: boolean) => Promise<void>;
  editAndBranch: (msg: ChatMessageRecord) => Promise<void>;
  onForkFromMessage?: (msg: ChatMessageRecord) => Promise<void>;
  onUndoTurn?: (msg: ChatMessageRecord) => Promise<void>;
  copyMessage: (msg: ChatMessageRecord) => Promise<void>;
  regenerateFromAssistant: (idx: number) => Promise<void>;
  clearCompaction: () => Promise<void>;
  onContinueTurn?: () => void;
  swarmRuns?: SwarmRunRecord[];
  inspectedSwarmAgentId?: string | null;
  onInspectSwarmAgent?: (runId: string, agentId: string) => void;
  onCancelSwarmAgent?: (agentId: string) => Promise<void>;
  enabledMcps?: string[];
  onEnableMcp?: (mcpId: string) => void;
  onOpenMcpTab?: (query?: string) => void;
  enabledSkills?: string[];
  onEnableSkill?: (skillId: string) => void;
  onOpenSkillsTab?: (query?: string) => void;
  onSaveToMemory?: (msg: ChatMessageRecord) => Promise<void>;
  savedMemoryMsgIds?: Record<string, boolean>;
  totalModels?: number;
  onOpenOverviewTab?: () => void;
  onOpenModelsTab?: () => void;
  onQuickPrompt?: (prompt: string) => void;
}

function renderApprovalSandboxBadge(approval: PendingApproval) {
  if (approval.name !== "run_command" && !approval.sandbox) return null;
  const sb = (approval.sandbox || "").trim().toLowerCase();
  if (sb === "bwrap" || sb === "seatbelt") {
    return (
      <span
        className="pill pill--ok"
        title={`Command runs inside OS sandbox (${sb}) with read-only root, masked $HOME/secrets, and no network`}
      >
        <ShieldCheck size={11} aria-hidden="true" /> Sandbox: {sb} (no net)
      </span>
    );
  }
  if (sb === "bwrap+net" || sb === "seatbelt+net") {
    return (
      <span
        className="pill pill--warn"
        title={`Command runs inside OS sandbox (${sb}) with outbound network enabled`}
      >
        <ShieldAlert size={11} aria-hidden="true" /> Sandbox: {sb}
      </span>
    );
  }
  if (sb === "unavailable") {
    return (
      <span
        className="pill pill--err"
        title="Required OS sandbox is unavailable on this node — command will be refused"
      >
        <ShieldAlert size={11} aria-hidden="true" /> Sandbox Unavailable (Blocked)
      </span>
    );
  }
  return (
    <span
      className="pill pill--err"
      title="WARNING: No OS sandbox active — command runs directly on the host shell"
    >
      <ShieldAlert size={11} aria-hidden="true" /> UNSANDBOXED HOST SHELL
    </span>
  );
}

interface ChatMessageRowProps {
  msg: ChatMessageRecord;
  isLatest: boolean;
  isCompacted: boolean;
  showCompactedDivider: boolean;
  compactedSummary: string | null | undefined;
  nodes: NodeStatus[];
  streaming: boolean;
  isCopied: boolean;
  isSavedMemory: boolean;
  toolResultsByCallId: Record<string, ChatMessageRecord>;
  pendingApprovals: Record<string, PendingApproval>;
  thinkingDisplay: ThinkingDisplay;
  inspectedArtifact: InspectedArtifact | null;
  markdownComponents: Components;
  latestMsgRef: React.RefObject<HTMLElement | null>;
  messages: ChatMessageRecord[];
  openArtifactInPane: (art: InspectedArtifact) => void;
  resolveApproval: (approval: PendingApproval, approved: boolean) => Promise<void>;
  editAndBranch: (msg: ChatMessageRecord) => Promise<void>;
  onForkFromMessage?: (msg: ChatMessageRecord) => Promise<void>;
  onUndoTurn?: (msg: ChatMessageRecord) => Promise<void>;
  copyMessage: (msg: ChatMessageRecord) => Promise<void>;
  regenerateFromAssistant: (idx: number) => Promise<void>;
  clearCompaction: () => Promise<void>;
  onContinueTurn?: () => void;
  enabledMcps?: string[];
  onEnableMcp?: (mcpId: string) => void;
  onOpenMcpTab?: (query?: string) => void;
  enabledSkills?: string[];
  onEnableSkill?: (skillId: string) => void;
  onOpenSkillsTab?: (query?: string) => void;
  onSaveToMemory?: (msg: ChatMessageRecord) => Promise<void>;
}

const ChatMessageRow = memo(
  function ChatMessageRow({
    msg,
    isLatest,
    isCompacted,
    showCompactedDivider,
    compactedSummary,
    nodes,
    streaming,
    isCopied,
    isSavedMemory,
    toolResultsByCallId,
    pendingApprovals,
    thinkingDisplay,
    inspectedArtifact,
    markdownComponents,
    latestMsgRef,
    messages,
    openArtifactInPane,
    resolveApproval,
    editAndBranch,
    onForkFromMessage,
    onUndoTurn,
    copyMessage,
    regenerateFromAssistant,
    clearCompaction,
    onContinueTurn,
    enabledMcps,
    onEnableMcp,
    onOpenMcpTab,
    enabledSkills,
    onEnableSkill,
    onOpenSkillsTab,
    onSaveToMemory
  }: ChatMessageRowProps) {
    const isAssistant = msg.role === "assistant";
    const metaParts: string[] = [];
    if (isAssistant) {
      if (msg.meta.node) {
        const nObj = nodes.find((n) => n.node_id === msg.meta.node);
        metaParts.push(nObj?.display_name ?? msg.meta.node);
      }
      if (msg.meta.ttft_ms != null) metaParts.push(`${msg.meta.ttft_ms}ms TTFT`);
      if (msg.meta.tokens_per_sec != null) metaParts.push(`${msg.meta.tokens_per_sec} t/s`);
      if (msg.meta.model) metaParts.push(msg.meta.model);
    }

    return (
      <div className="chat-msg-slot">
        <article
          ref={isLatest ? latestMsgRef : null}
          className={`chat-msg chat-msg--${msg.role} ${
            isLatest ? "chat-msg--latest" : ""
          } ${isCompacted ? "chat-msg--compacted" : ""}`}
        >
          <div className="chat-msg__avatar" aria-hidden="true">
            {isAssistant ? (
              <SplitchLogo size={22} />
            ) : (
              <span className="chat-user-avatar">
                <User size={13} />
              </span>
            )}
          </div>

          <div className="chat-msg__body">
            {msg.images && msg.images.length > 0 && (
              <div className="chat-msg__images">
                {msg.images.map((src, i) => (
                  <img key={i} src={src} alt={`Attachment ${i + 1}`} />
                ))}
              </div>
            )}

            {isAssistant && msg.reasoning && thinkingDisplay !== "hidden" && (
              <details
                className="chat-disclosure chat-disclosure--pill"
                open={
                  thinkingDisplay === "expanded" ||
                  (streaming && isLatest && !msg.content)
                }
              >
                <summary>
                  <Brain size={12} aria-hidden="true" />
                  <span>Thinking ({msg.reasoning.length} chars)</span>
                      </summary>
                      <div className="chat-disclosure__body">
                        <pre className="chat-reasoning">{msg.reasoning}</pre>
                      </div>
                    </details>
                  )}

                  {isAssistant && msg.tool_calls && msg.tool_calls.length > 0 && (
                    <div className="chat-tools-stack">
                      {msg.tool_calls.map((tc) => {
                        const result = toolResultsByCallId[tc.id];
                        const approval = pendingApprovals[tc.id];
                        return (
                          <div key={tc.id} className="chat-tool-card">
                            {approval && (
                              <div className="approval-card" role="alert">
                                <div className="approval-card__head">
                                  <ShieldAlert size={15} aria-hidden="true" />
                                  <strong>
                                    Approval Required: <code>{approval.name}</code> on{" "}
                                    <span className="node-tag">{approval.exec_node}</span>
                                  </strong>
                                  {renderApprovalSandboxBadge(approval)}
                                </div>
                                <pre className="code-preview">
                                  {JSON.stringify(approval.arguments, null, 2)}
                                </pre>
                                <div className="row-actions">
                                  <button
                                    type="button"
                                    className="btn btn--sm btn--accent"
                                    onClick={() => void resolveApproval(approval, true)}
                                  >
                                    <Check size={12} aria-hidden="true" /> Allow
                                  </button>
                                  <button
                                    type="button"
                                    className="btn btn--sm btn--danger"
                                    onClick={() => void resolveApproval(approval, false)}
                                  >
                                    <X size={12} aria-hidden="true" /> Deny
                                  </button>
                                </div>
                              </div>
                            )}

                            <details
                              className="chat-disclosure"
                              open={Boolean(result?.meta?.diff)}
                            >
                              <summary>
                                <Terminal size={13} aria-hidden="true" />
                                <span>
                                  Tool: <code>{tc.function.name}</code>
                                </span>
                                {result ? (
                                  <>
                                    <span
                                      className={`pill ${
                                        result.meta.ok ? "pill--ok" : "pill--err"
                                      }`}
                                    >
                                      {result.meta.ok ? "OK" : "ERR"}
                                    </span>
                                    {result.meta.sandbox && (
                                      <span
                                        className={`pill ${
                                          result.meta.sandbox.startsWith("bwrap") ||
                                          result.meta.sandbox.startsWith("seatbelt")
                                            ? "pill--ok"
                                            : "pill--warn"
                                        }`}
                                        title={`Command execution sandbox: ${result.meta.sandbox}`}
                                      >
                                        {result.meta.sandbox}
                                      </span>
                                    )}
                                    {result.meta.verification?.checked && (
                                      <span
                                        className={`pill ${
                                          result.meta.verification.ok
                                            ? "pill--ok"
                                            : "pill--warn"
                                        }`}
                                        title={result.meta.verification.output}
                                      >
                                        {result.meta.verification.ok ? "✓" : "✗"}{" "}
                                        {result.meta.verification.checker}
                                      </span>
                                    )}
                                  </>
                                ) : approval ? (
                                  <span className="pill pill--warn">WAITING APPROVAL</span>
                                ) : (
                                  <span className="pill">RUNNING…</span>
                                )}
                              </summary>
                              <div className="chat-disclosure__body">
                                <div className="muted">Arguments</div>
                                <pre className="code-preview">{tc.function.arguments}</pre>
                                {result?.meta?.diff && (
                                  <>
                                    <div className="muted">Unified Diff</div>
                                    <DiffViewer diff={result.meta.diff} />
                                  </>
                                )}
                                {result && (
                                  <>
                                    <div className="muted">Output</div>
                                    <pre className="code-preview">{result.content}</pre>
                                  </>
                                )}
                              </div>
                            </details>

                            {tc.function.name === "write_file" &&
                              (() => {
                                try {
                                  const a = JSON.parse(tc.function.arguments || "{}") as {
                                    path?: string;
                                    content?: string;
                                  };
                                  const p = String(a.path || "");
                                  const c = String(a.content || "");
                                  const ext = p.split(".").pop()?.toLowerCase() || "";
                                  if (c && isRunnableArtifact(ext, c)) {
                                    const isInsp = inspectedArtifact?.code === c;
                                    return (
                                      <button
                                        type="button"
                                        className={`artifact-chip ${
                                          isInsp ? "artifact-chip--active" : ""
                                        }`}
                                        onClick={() =>
                                          openArtifactInPane({
                                            id: `file-${p}`,
                                            lang: ext || "html",
                                            code: c,
                                            label: p || inferArtifactTitle(ext || "html", c)
                                          })
                                        }
                                      >
                                        <span className="artifact-chip__badge">
                                          {(ext || "HTML").toUpperCase()}
                                        </span>
                                        <strong className="artifact-chip__name">
                                          {p || "artifact.html"}
                                        </strong>
                                        <span className="artifact-chip__hint">
                                          •{" "}
                                          {isInsp
                                            ? "Inspecting in split pane"
                                            : "Click to inspect"}
                                        </span>
                                      </button>
                                    );
                                  }
                                } catch {
                                  // ignore invalid json
                                }
                                return null;
                              })()}

                            {(tc.function.name === "suggest_mcp" ||
                              tc.function.name === "suggest_skill") &&
                              result?.meta?.ok &&
                              result.content &&
                              (() => {
                                try {
                                  const isSkill = tc.function.name === "suggest_skill";
                                  const activeList = isSkill ? enabledSkills : enabledMcps;
                                  const onEnable = isSkill ? onEnableSkill : onEnableMcp;
                                  const onOpenTab = isSkill ? onOpenSkillsTab : onOpenMcpTab;
                                  const tabLabel = isSkill ? "Skills Tab" : "MCP Tab";
                                  const rec = JSON.parse(result.content) as {
                                    query?: string;
                                    reason?: string;
                                    local_matches?: Array<{
                                      id: string;
                                      name: string;
                                      description?: string;
                                      enabled_in_chat?: boolean;
                                    }>;
                                    registry_matches?: Array<{
                                      id: string;
                                      name: string;
                                      registry_name?: string;
                                      description?: string;
                                      source?: string;
                                    }>;
                                  };
                                  const locals = rec.local_matches ?? [];
                                  const regs = rec.registry_matches ?? [];
                                  if (locals.length === 0 && regs.length === 0 && !rec.query) return null;
                                  return (
                                    <div className="mcp-rec-card">
                                      <div className="mcp-rec-card__head">
                                        <strong>
                                          {isSkill
                                            ? "Recommended Skills"
                                            : "Recommended MCP Integrations"}
                                        </strong>
                                        {onOpenTab && (
                                          <button
                                            type="button"
                                            className="btn btn--sm btn--ghost"
                                            onClick={() => onOpenTab(rec.query)}
                                          >
                                            Open in {tabLabel}
                                          </button>
                                        )}
                                      </div>
                                      {rec.reason && <p className="muted mcp-rec-card__reason">{rec.reason}</p>}
                                      <div className="mcp-rec-card__list">
                                        {locals.map((m) => {
                                          const isOn =
                                            Boolean(m.enabled_in_chat) ||
                                            Boolean(activeList?.includes(m.id));
                                          return (
                                            <div key={`loc-${m.id}`} className="mcp-rec-item">
                                              <div className="mcp-rec-item__info">
                                                <strong>{m.name}</strong>{" "}
                                                <span className="pill">Installed</span>
                                                {m.description && (
                                                  <div className="muted mcp-rec-item__desc">
                                                    {m.description}
                                                  </div>
                                                )}
                                              </div>
                                              <div className="row-actions">
                                                {onEnable && (
                                                  <button
                                                    type="button"
                                                    className={`btn btn--sm ${isOn ? "" : "btn--accent"}`}
                                                    disabled={isOn}
                                                    onClick={() => onEnable(m.id)}
                                                  >
                                                    {isOn ? "Enabled" : "Enable in Chat"}
                                                  </button>
                                                )}
                                              </div>
                                            </div>
                                          );
                                        })}
                                        {regs.slice(0, 4).map((r) => {
                                          const displayName = r.name || r.registry_name || r.id;
                                          return (
                                            <div key={`reg-${r.source}-${r.id}-${displayName}`} className="mcp-rec-item">
                                              <div className="mcp-rec-item__info">
                                                <strong>{displayName}</strong>{" "}
                                                <span className="pill">{r.source || "registry"}</span>
                                                {r.description && (
                                                  <div className="muted mcp-rec-item__desc">
                                                    {r.description}
                                                  </div>
                                                )}
                                              </div>
                                              {onOpenTab && (
                                                <button
                                                  type="button"
                                                  className="btn btn--sm btn--accent"
                                                  onClick={() => onOpenTab(displayName || rec.query)}
                                                >
                                                  Install in {tabLabel}
                                                </button>
                                              )}
                                            </div>
                                          );
                                        })}
                                      </div>
                                    </div>
                                  );
                                } catch {
                                  return null;
                                }
                              })()}

                            {result?.meta?.media_url && (
                              <div className="chat-media-embed">
                                {result.meta.media_kind === "video" ? (
                                  <video
                                    controls
                                    playsInline
                                    preload="metadata"
                                    width={768}
                                    height={512}
                                    src={result.meta.media_url}
                                    className="chat-media-embed__media"
                                  />
                                ) : (
                                  <a
                                    href={result.meta.media_url}
                                    target="_blank"
                                    rel="noreferrer"
                                  >
                                    <img
                                      src={result.meta.media_url}
                                      alt="Generated media"
                                      className="chat-media-embed__media"
                                    />
                                  </a>
                                )}
                              </div>
                            )}
                          </div>
                        );
                      })}
                    </div>
                  )}

                  {msg.content && (
                    <div className="chat-prose">
                      {isAssistant ? (
                        <ReactMarkdown
                          remarkPlugins={[remarkGfm]}
                          components={markdownComponents}
                        >
                          {msg.content}
                        </ReactMarkdown>
                      ) : (
                        <p className="chat-user-text">{msg.content}</p>
                      )}
                    </div>
                  )}

                  <footer className="chat-msg__foot">
                    {isAssistant && metaParts.length > 0 && (
                      <span className="chat-msg__telemetry">{metaParts.join(" • ")}</span>
                    )}
                    {isAssistant && msg.meta.kv_cache?.restored && (
                      <span
                        className="pill pill--ok"
                        title={`Key: ${msg.meta.kv_cache.key ?? "kv"}${
                          msg.meta.kv_cache.slot_id != null
                            ? ` • Slot ${msg.meta.kv_cache.slot_id}`
                            : ""
                        }${
                          msg.meta.kv_cache.migrated_from
                            ? ` • Migrated from ${msg.meta.kv_cache.migrated_from}`
                            : ""
                        }${
                          msg.meta.kv_affinity_hit ? ` • Routed via ${msg.meta.kv_affinity_hit}` : ""
                        }`}
                      >
                        <Zap size={11} aria-hidden="true" />
                        {msg.meta.kv_cache.migrated_from
                          ? `KV Migrated (${msg.meta.kv_cache.migrated_from})`
                          : msg.meta.kv_cache.kind === "prefix"
                            ? "Prefix Cache"
                            : "KV Restored"}
                        {msg.meta.kv_cache.n_tokens ? ` · ${msg.meta.kv_cache.n_tokens}t` : ""}
                        {msg.meta.kv_cache.elapsed_ms != null
                          ? ` · ${Math.round(msg.meta.kv_cache.elapsed_ms)}ms`
                          : ""}
                      </span>
                    )}
                    {isAssistant && msg.meta.rules_audit && (
                      <span
                        className="chat-msg__rules-badge"
                        title={[
                          ...msg.meta.rules_audit.sources.map(
                            (s) => `${s.label} (~${s.tokens}t, #${s.sha256_short})`
                          ),
                          ...msg.meta.rules_audit.guardrails
                            .filter((g) => g.enforced)
                            .map((g) => `✓ ${g.label}`)
                        ].join("\n")}
                      >
                        <ShieldCheck size={11} aria-hidden="true" />
                        <span>
                          Rules: {msg.meta.rules_audit.sources.length} injected
                          {msg.meta.rules_audit.blocked_count > 0
                            ? ` · ${msg.meta.rules_audit.blocked_count} blocked`
                            : ""}
                          {msg.meta.rules_audit.verified_edits > 0
                            ? ` · ${msg.meta.rules_audit.verified_edits} verified`
                            : ""}
                        </span>
                      </span>
                    )}
                    {isAssistant && msg.meta.fallback_reason && (
                      <span className="pill pill--warn">{msg.meta.fallback_reason}</span>
                    )}
                    {isAssistant && msg.meta.stopped && (
                      <span className="pill pill--warn">STOPPED</span>
                    )}
                    {isAssistant && msg.meta.max_rounds_reached && (
                      <span className="chat-max-rounds-notice">
                        <span
                          className="pill pill--warn"
                          title="Increase Max Agent Tool Steps / Turn in Settings -> Agent & Chat"
                        >
                          Max steps reached ({msg.meta.steps_used ?? msg.meta.max_steps ?? "?"}/
                          {msg.meta.max_steps ?? "?"})
                        </span>
                        {isLatest && !streaming && onContinueTurn && (
                          <button
                            type="button"
                            className="btn btn--sm btn--accent"
                            onClick={onContinueTurn}
                          >
                            Continue
                          </button>
                        )}
                      </span>
                    )}

                    <div className="chat-msg__actions">
                      {msg.role === "user" && !streaming && !msg.id.startsWith("temp-") && (
                        <button
                          type="button"
                          className="btn btn--sm btn--ghost"
                          onClick={() => void editAndBranch(msg)}
                          title="Edit and branch from this message"
                        >
                          <Pencil size={11} aria-hidden="true" />
                          Edit
                        </button>
                      )}
                      {onForkFromMessage &&
                        !streaming &&
                        !msg.id.startsWith("temp-") &&
                        !msg.id.startsWith("stream-") && (
                          <button
                            type="button"
                            className="btn btn--sm btn--ghost"
                            data-action="fork-chat"
                            onClick={() => void onForkFromMessage(msg)}
                            title="Fork into a new chat from this message (clones KV snapshot)"
                          >
                            <GitFork size={11} aria-hidden="true" />
                            Fork
                          </button>
                        )}
                      {isAssistant && !streaming && !msg.id.startsWith("stream-") && (
                        <>
                          {onUndoTurn &&
                            msg.meta.turn_checkpoint?.touched_files &&
                            msg.meta.turn_checkpoint.touched_files.length > 0 &&
                            (msg.meta.turn_checkpoint.undone ? (
                              <span
                                className="pill pill--ok"
                                data-testid="undo-turn-done"
                                title="Turn file edits restored from ephemeral git checkpoint"
                              >
                                <Check size={11} aria-hidden="true" />
                                Undone
                              </span>
                            ) : (
                              <button
                                type="button"
                                className="btn btn--sm btn--ghost"
                                data-testid="undo-turn-btn"
                                onClick={() => void onUndoTurn(msg)}
                                title={`Undo ${msg.meta.turn_checkpoint.touched_files.length} file edit(s) from this turn`}
                              >
                                <Undo2 size={11} aria-hidden="true" />
                                Undo Turn
                              </button>
                            ))}
                          <button
                            type="button"
                            className="btn btn--sm btn--ghost"
                            onClick={() => void copyMessage(msg)}
                            title="Copy response"
                            aria-label="Copy response"
                          >
                            {isCopied ? (
                              <Check size={11} aria-hidden="true" />
                            ) : (
                              <Copy size={11} aria-hidden="true" />
                            )}
                          </button>
                          <button
                            type="button"
                            className="btn btn--sm btn--ghost"
                            onClick={() => {
                              const realIdx = messages.findIndex((x) => x.id === msg.id);
                              if (realIdx >= 0) void regenerateFromAssistant(realIdx);
                            }}
                            title="Regenerate response"
                            aria-label="Regenerate response"
                          >
                            <RotateCcw size={11} aria-hidden="true" />
                          </button>
                          {onSaveToMemory && msg.content.trim() && (
                            <button
                              type="button"
                              className="btn btn--sm btn--ghost"
                              onClick={() => void onSaveToMemory(msg)}
                              title="Save response to Long-Term Memory"
                            >
                              {isSavedMemory ? (
                                <Check size={11} aria-hidden="true" />
                              ) : (
                                <BookmarkPlus size={11} aria-hidden="true" />
                              )}
                            </button>
                          )}
                        </>
                      )}
                    </div>
                  </footer>
                </div>
              </article>
              {showCompactedDivider && compactedSummary && (
                <details className="chat-disclosure chat-compacted-divider">
                  <summary>
                    <Minimize2 size={13} aria-hidden="true" />
                    <span>Messages above compacted into active context summary</span>
                    <button
                      type="button"
                      className="btn btn--sm btn--ghost"
                      style={{ marginInlineStart: "auto" }}
                      onClick={(e) => {
                        e.preventDefault();
                        void clearCompaction();
                      }}
                    >
                      Clear Summary
                    </button>
                  </summary>
                  <div className="chat-disclosure__body chat-prose">
                    <ReactMarkdown remarkPlugins={[remarkGfm]} components={markdownComponents}>
                      {compactedSummary}
                    </ReactMarkdown>
                  </div>
                </details>
              )}
            </div>
    );
  },
  (prev, next) => {
    if (
      prev.msg !== next.msg ||
      prev.isLatest !== next.isLatest ||
      prev.isCompacted !== next.isCompacted ||
      prev.showCompactedDivider !== next.showCompactedDivider ||
      prev.compactedSummary !== next.compactedSummary ||
      prev.isCopied !== next.isCopied ||
      prev.isSavedMemory !== next.isSavedMemory ||
      prev.thinkingDisplay !== next.thinkingDisplay ||
      prev.inspectedArtifact !== next.inspectedArtifact
    ) {
      return false;
    }
    if ((prev.isLatest || next.isLatest) && prev.streaming !== next.streaming) {
      return false;
    }
    if (next.msg.tool_calls && next.msg.tool_calls.length > 0) {
      if (
        prev.pendingApprovals !== next.pendingApprovals ||
        prev.toolResultsByCallId !== next.toolResultsByCallId ||
        prev.enabledMcps !== next.enabledMcps ||
        prev.enabledSkills !== next.enabledSkills
      ) {
        return false;
      }
    }
    return true;
  }
);

export function ChatMessageList({
  activeId,
  activeConv,
  visibleMessages,
  messages,
  nodes,
  streaming,
  copiedMsgId,
  toolResultsByCallId,
  pendingApprovals,
  thinkingDisplay = "collapsed",
  inspectedArtifact,
  markdownComponents,
  threadRef,
  latestMsgRef,
  bottomSentinelRef,
  handleThreadScroll,
  jumpToBottom,
  openArtifactInPane,
  resolveApproval,
  editAndBranch,
  onForkFromMessage,
  onUndoTurn,
  copyMessage,
  regenerateFromAssistant,
  clearCompaction,
  onContinueTurn,
  swarmRuns,
  inspectedSwarmAgentId,
  onInspectSwarmAgent,
  onCancelSwarmAgent,
  enabledMcps,
  onEnableMcp,
  onOpenMcpTab,
  enabledSkills,
  onEnableSkill,
  onOpenSkillsTab,
  onSaveToMemory,
  savedMemoryMsgIds,
  totalModels,
  onOpenOverviewTab,
  onOpenModelsTab,
  onQuickPrompt
}: ChatMessageListProps) {
  const onlineNodeCount = nodes.filter((n) => n.online).length;
  const effectiveModelCount =
    totalModels ??
    new Set(
      nodes
        .filter((n) => n.online)
        .flatMap((n) => (n.telemetry?.models ?? []).map((m) => m.id))
    ).size;
  const starterPrompts = [
    "Summarize cluster health & active models",
    "Review recent code changes in workspace",
    "Explain a complex concept concisely"
  ];
  return (
    <div
      key={activeId ?? "empty"}
      ref={threadRef}
      tabIndex={-1}
      className="chat-thread"
      aria-live="polite"
      onScroll={handleThreadScroll}
    >
      {activeConv?.parent_conversation_id && (
        <div className="chat-fork-banner" data-testid="chat-fork-banner">
          <GitFork size={12} aria-hidden="true" />
          <span>Forked branch</span>
        </div>
      )}
      {visibleMessages.length === 0 ? (
        <div className="chat-empty" data-testid="chat-empty-state">
          <SplitchLogo size={44} />
          {onlineNodeCount === 0 ? (
            <>
              <p className="chat-empty__hint">No online nodes detected.</p>
              {onOpenOverviewTab && (
                <div className="chat-empty__actions">
                  <button
                    type="button"
                    className="btn btn--sm btn--accent"
                    onClick={onOpenOverviewTab}
                  >
                    Open Overview
                  </button>
                </div>
              )}
            </>
          ) : effectiveModelCount === 0 ? (
            <>
              <p className="chat-empty__hint">No models available on online nodes.</p>
              {onOpenModelsTab && (
                <div className="chat-empty__actions">
                  <button
                    type="button"
                    className="btn btn--sm btn--accent"
                    onClick={onOpenModelsTab}
                  >
                    Browse Models
                  </button>
                </div>
              )}
            </>
          ) : (
            onQuickPrompt && (
              <div className="chat-empty__actions">
                {starterPrompts.map((prompt) => (
                  <button
                    key={prompt}
                    type="button"
                    className="chat-empty__chip"
                    onClick={() => onQuickPrompt(prompt)}
                  >
                    {prompt}
                  </button>
                ))}
              </div>
            )
          )}
        </div>
      ) : (
        visibleMessages.map((msg, idx) => {
          const isLatest = idx === visibleMessages.length - 1;
          const watermark = activeConv?.compacted_through_ts ?? 0;
          const isCompacted = watermark > 0 && msg.created_at <= watermark;
          const nextMsg = visibleMessages[idx + 1];
          const showCompactedDivider =
            Boolean(activeConv?.compacted_summary) &&
            isCompacted &&
            (!nextMsg || nextMsg.created_at > watermark);

          return (
            <ChatMessageRow
              key={msg.id}
              msg={msg}
              isLatest={isLatest}
              isCompacted={isCompacted}
              showCompactedDivider={showCompactedDivider}
              compactedSummary={activeConv?.compacted_summary}
              nodes={nodes}
              streaming={streaming}
              isCopied={copiedMsgId === msg.id}
              isSavedMemory={Boolean(savedMemoryMsgIds?.[msg.id])}
              toolResultsByCallId={toolResultsByCallId}
              pendingApprovals={pendingApprovals}
              thinkingDisplay={thinkingDisplay}
              inspectedArtifact={inspectedArtifact}
              markdownComponents={markdownComponents}
              latestMsgRef={latestMsgRef}
              messages={messages}
              openArtifactInPane={openArtifactInPane}
              resolveApproval={resolveApproval}
              editAndBranch={editAndBranch}
              onForkFromMessage={onForkFromMessage}
              onUndoTurn={onUndoTurn}
              copyMessage={copyMessage}
              regenerateFromAssistant={regenerateFromAssistant}
              clearCompaction={clearCompaction}
              onContinueTurn={onContinueTurn}
              enabledMcps={enabledMcps}
              onEnableMcp={onEnableMcp}
              onOpenMcpTab={onOpenMcpTab}
              enabledSkills={enabledSkills}
              onEnableSkill={onEnableSkill}
              onOpenSkillsTab={onOpenSkillsTab}
              onSaveToMemory={onSaveToMemory}
            />
          );
        })
      )}
      {swarmRuns &&
        swarmRuns.length > 0 &&
        onInspectSwarmAgent &&
        onCancelSwarmAgent &&
        swarmRuns.map((run) => (
          <SwarmCard
            key={run.id}
            run={run}
            pendingApprovals={pendingApprovals}
            inspectedAgentId={inspectedSwarmAgentId ?? null}
            onInspectAgent={onInspectSwarmAgent}
            onCancelAgent={onCancelSwarmAgent}
            onResolveApproval={resolveApproval}
          />
        ))}
      <div ref={bottomSentinelRef} className="scroll-sentinel" aria-hidden="true" />
      {visibleMessages.length > 0 && (
        <button
          type="button"
          className="btn btn--sm jump-to-bottom"
          onClick={jumpToBottom}
          onBlur={(e) => {
            if (!e.relatedTarget && threadRef.current) {
              threadRef.current.focus({ preventScroll: true });
            }
          }}
          aria-label="Scroll to latest message"
        >
          <ArrowDown size={13} aria-hidden="true" />
          Latest
        </button>
      )}
    </div>
  );
}
