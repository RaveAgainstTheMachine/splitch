import { useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { Components } from "react-markdown";
import { ArtifactSplitPane, type InspectedArtifact } from "./ArtifactPreview";
import type { ConfirmState } from "./ConfirmDialog";
import { useDialogLightDismiss } from "../utils/dialog";
import { classifyClientMcpEgress } from "../utils/mcp";
import { formatModelDisplayName, isNonFirstShardModel } from "../utils/paths";
import { AgentStepsBar } from "./chat/AgentStepsBar";
import { ArtifactPane } from "./chat/ArtifactPane";
import { CodeBlock } from "./chat/ChatCodeBlocks";
import { ChatComposer, DEFAULT_SAMPLING, type SamplingConfig } from "./chat/ChatComposer";
import { ContextMemoryDialog, WorkspaceBrowserDialog } from "./chat/ChatDialogs";
import { ChatMessageList } from "./chat/ChatMessageList";
import { ChatSidebar, type SidebarMode } from "./chat/ChatSidebar";
import { ChatToolbar } from "./chat/ChatToolbar";
import { SecondOpinionDialog } from "./chat/SecondOpinionDialog";
import { useChatStream } from "../hooks/useChatStream";
import { useConversations } from "../hooks/useConversations";
import { useSwarmSession } from "../hooks/useSwarmSession";
import { useWorkspaceDrawer } from "../hooks/useWorkspaceDrawer";
import { SecondaryChatPane } from "./chat/SecondaryChatPane";
import { SwarmInspectorPane } from "./chat/SwarmInspectorPane";
import { SwarmTileGrid } from "./chat/SwarmTileGrid";
import { WorkspaceViewerPane } from "./chat/WorkspaceViewerPane";
import {
  DEFAULT_DRAFT,
  ROLE_PRESETS,
  type DraftChatConfig,
  inferRolePresetId,
  readFileAsDataUrl
} from "./chat/chatHelpers";
import type {
  ArtifactRecord,
  ChatMentionRef,
  ChatMessageRecord,
  ConversationSummary,
  DashboardSnapshot,
  McpServerConfig,
  RulesAuditSnapshot,
  ScopedExtensionsConfig,
  SkillItem,
  WorkspaceDirListing
} from "../types";

interface Props {
  snapshot: DashboardSnapshot | null;
  onError: (msg: string | null) => void;
  onConfirm: (state: ConfirmState) => void;
  onOpenMcpTab?: (query?: string) => void;
  onOpenSkillsTab?: (query?: string) => void;
  onOpenOverviewTab?: () => void;
  onOpenModelsTab?: () => void;
}

export function ChatTab({
  snapshot,
  onError,
  onConfirm,
  onOpenMcpTab,
  onOpenSkillsTab,
  onOpenOverviewTab,
  onOpenModelsTab
}: Props) {
  const [messages, setMessages] = useState<ChatMessageRecord[]>([]);
  const [draftConfig, setDraftConfig] = useState<DraftChatConfig>(DEFAULT_DRAFT);
  const streamingRef = useRef(false);
  const clearStreamingRef = useRef<() => void>(() => {});
  const {
    conversations,
    setConversations,
    trash,
    sidebarView,
    selectMode,
    setSelectMode,
    selectedIds,
    activeId,
    setActiveId,
    sidebarQuery,
    setSidebarQuery,
    compacting,
    setCompacting,
    compactNotice,
    setCompactNotice,
    selectAllRef,
    shiftHeldRef,
    activeConv,
    filteredConversations,
    visibleSelectedCount,
    allVisibleSelected,
    loadConversations,
    createConversation,
    patchConversation,
    requestTrashConversation,
    restoreConversation,
    requestPermanentDelete,
    requestEmptyTrash,
    exitSelectMode,
    switchSidebarView,
    handleSelectChange,
    toggleSelectAllVisible,
    requestBulkTrash,
    bulkRestoreSelected,
    requestBulkPermanentDelete,
    compactNow,
    clearCompaction
  } = useConversations({
    draftConfig,
    streamingRef,
    onError,
    onConfirm,
    setMessages,
    clearStreamingRef
  });
  const effectiveConfig: DraftChatConfig = activeConv ?? draftConfig;

  const [skills, setSkills] = useState<SkillItem[]>([]);
  const [mcps, setMcps] = useState<McpServerConfig[]>([]);
  const [scopedConfig, setScopedConfig] = useState<ScopedExtensionsConfig>({
    global_scope: { skills: [], mcps: [] },
    workspaces: {}
  });
  const [contextScopeTarget, setContextScopeTarget] = useState<"chat" | "workspace" | "global">(
    "chat"
  );

  const [composerText, setComposerText] = useState("");
  const [attachedImages, setAttachedImages] = useState<string[]>([]);
  const [attachedMentions, setAttachedMentions] = useState<ChatMentionRef[]>([]);
  const [sampling, setSampling] = useState<SamplingConfig>(DEFAULT_SAMPLING);
  const [dragActive, setDragActive] = useState(false);

  const [copiedMsgId, setCopiedMsgId] = useState<string | null>(null);
  const [savedMemoryMsgIds, setSavedMemoryMsgIds] = useState<Record<string, boolean>>({});
  const [thinkingDisplay, setThinkingDisplay] = useState<"collapsed" | "expanded" | "hidden">(
    "collapsed"
  );
  const [completionNotifications, setCompletionNotifications] = useState(false);
  const {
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
  } = useSwarmSession({
    activeId,
    onError,
    onBeforeInspect: () => {
      setWorkspaceInspect(null);
      setInspectedArtifact(null);
    }
  });
  const [chatLayout, setChatLayout] = useState<"single" | "split" | "tile">("single");
  const [secondaryPaneIds, setSecondaryPaneIds] = useState<string[]>([]);
  const [focusedPaneIdx, setFocusedPaneIdx] = useState<number>(0);
  const [broadcastMode, setBroadcastMode] = useState<boolean>(false);
  const [secondOpinionOpen, setSecondOpinionOpen] = useState<boolean>(false);
  const [toolbarMenuOpen, setToolbarMenuOpen] = useState<boolean>(false);
  const [rulesAudit, setRulesAudit] = useState<RulesAuditSnapshot | null>(null);
  const [swarmSplitWidth, setSwarmSplitWidth] = useState<number>(() => {
    try {
      const saved = Number(localStorage.getItem("splitch_swarm_split_width"));
      return Number.isFinite(saved) && saved >= 280 && saved <= 760 ? saved : 440;
    } catch {
      return 440;
    }
  });
  const [convArtifacts, setConvArtifacts] = useState<ArtifactRecord[]>([]);
  const [artifactPaneOpen, setArtifactPaneOpen] = useState(false);
  const [selectedArtifactId, setSelectedArtifactId] = useState<string | null>(null);
  const swarmDefaultAppliedRef = useRef(false);

  useEffect(() => {
    if (!activeId) {
      setConvArtifacts([]);
      setArtifactPaneOpen(false);
      setSelectedArtifactId(null);
      return;
    }
    let cancelled = false;
    void (async () => {
      try {
        const res = await fetch(`/api/chat/conversations/${encodeURIComponent(activeId)}/artifacts`);
        if (res.ok && !cancelled) {
          const list = (await res.json()) as ArtifactRecord[];
          setConvArtifacts(list);
          if (list.length > 0 && !selectedArtifactId) {
            setSelectedArtifactId(list[0].id);
          }
        }
      } catch {
        // ignore transient errors
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [activeId]);

  useEffect(() => {
    void (async () => {
      try {
        const res = await fetch("/api/settings");
        if (res.ok) {
          const s = (await res.json()) as {
            thinking_display?: "collapsed" | "expanded" | "hidden";
            completion_notifications?: boolean;
          };
          if (s.thinking_display) setThinkingDisplay(s.thinking_display);
          if (typeof s.completion_notifications === "boolean") {
            setCompletionNotifications(s.completion_notifications);
          }
        }
      } catch {
        // ignore
      }
    })();
  }, []);

  // Context & Skills/MCP settings modal state
  const [settingsPrompt, setSettingsPrompt] = useState("");
  const [settingsSkills, setSettingsSkills] = useState<string[]>([]);
  const [settingsMcps, setSettingsMcps] = useState<string[]>([]);

  // Workspace folder browser modal state
  const [wsBrowseNode, setWsBrowseNode] = useState<string>("");
  const [wsListing, setWsListing] = useState<WorkspaceDirListing | null>(null);
  const [wsLoading, setWsLoading] = useState(false);
  const [wsError, setWsError] = useState<string | null>(null);

  const [messagesLoadedTick, setMessagesLoadedTick] = useState(0);
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  const [sidebarMode, setSidebarMode] = useState<SidebarMode>("chats");
  const [searchOpen, setSearchOpen] = useState(false);
  const [inspectedArtifact, setInspectedArtifact] = useState<InspectedArtifact | null>(null);
  const [lastArtifact, setLastArtifact] = useState<InspectedArtifact | null>(null);
  const [paneWidth, setPaneWidth] = useState<number>(400);
  const [isResizingPane, setIsResizingPane] = useState(false);
  const [sidebarWidth, setSidebarWidth] = useState<number>(() => {
    try {
      const saved = Number(localStorage.getItem("splitch_chat_sidebar_width"));
      if (Number.isFinite(saved) && saved >= 172 && saved <= 360) {
        return Math.round(saved);
      }
    } catch {
      // ignore storage errors
    }
    return 210;
  });
  const [isResizingSidebar, setIsResizingSidebar] = useState(false);

  const layoutRef = useRef<HTMLDivElement | null>(null);
  const searchInputRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    try {
      localStorage.setItem("splitch_chat_sidebar_width", String(sidebarWidth));
    } catch {
      // ignore storage errors
    }
  }, [sidebarWidth]);

  const openArtifactInPane = (art: InspectedArtifact) => {
    setWorkspaceInspect(null);
    setInspectedArtifact(art);
    setLastArtifact(art);
    if (typeof window !== "undefined" && window.innerWidth < 1380) {
      setSidebarCollapsed(true);
    }
  };

  const clampSidebarWidth = (rawW: number) => {
    const rect = layoutRef.current?.getBoundingClientRect();
    const totalWidth = rect ? rect.width : window.innerWidth;
    const rightOpen = Boolean(inspectedArtifact || workspaceInspect || inspectedSwarm);
    const rightW = rightOpen ? paneWidth + 6 : 0;
    const minChatW = 340;
    const maxW = Math.max(196, Math.min(360, totalWidth - rightW - minChatW));
    return Math.max(172, Math.min(maxW, Math.round(rawW)));
  };

  const clampPaneWidth = (rawW: number) => {
    const rect = layoutRef.current?.getBoundingClientRect();
    const totalWidth = rect ? rect.width : window.innerWidth;
    const sidebarW = sidebarCollapsed ? 0 : sidebarWidth + 6;
    const minChatW = 340;
    const maxW = Math.max(
      300,
      Math.min(Math.floor(totalWidth * 0.68), totalWidth - sidebarW - minChatW)
    );
    return Math.max(280, Math.min(maxW, Math.round(rawW)));
  };

  useEffect(() => {
    if (!swarmDefaultAppliedRef.current && snapshot?.nodes) {
      swarmDefaultAppliedRef.current = true;
      if (snapshot.nodes.length > 1) {
        setDraftConfig((prev) => ({ ...prev, swarm_enabled: true }));
      }
    }
  }, [snapshot?.nodes]);

  const startSidebarResize = (e: React.PointerEvent<HTMLDivElement>) => {
    if (e.button !== 0) return;
    e.preventDefault();
    const splitter = e.currentTarget;
    const pointerId = e.pointerId;
    try {
      splitter.setPointerCapture(pointerId);
    } catch {
      // Synthetic pointer events in tests may not have an active pointerId
    }
    setIsResizingSidebar(true);

    const onMove = (ev: PointerEvent) => {
      const rect = layoutRef.current?.getBoundingClientRect();
      const leftEdge = rect ? rect.left : 0;
      setSidebarWidth(clampSidebarWidth(ev.clientX - leftEdge));
    };
    const onEnd = () => {
      setIsResizingSidebar(false);
      try {
        if (splitter.hasPointerCapture(pointerId)) {
          splitter.releasePointerCapture(pointerId);
        }
      } catch {
        // ignore
      }
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", onEnd);
      window.removeEventListener("pointercancel", onEnd);
    };
    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", onEnd);
    window.addEventListener("pointercancel", onEnd);
  };

  const startPaneResize = (e: React.PointerEvent<HTMLDivElement>) => {
    if (e.button !== 0) return;
    e.preventDefault();
    const splitter = e.currentTarget;
    const pointerId = e.pointerId;
    try {
      splitter.setPointerCapture(pointerId);
    } catch {
      // Synthetic pointer events in tests may not have an active pointerId
    }
    setIsResizingPane(true);

    const onMove = (ev: PointerEvent) => {
      const rect = layoutRef.current?.getBoundingClientRect();
      const rightEdge = rect ? rect.right : window.innerWidth;
      setPaneWidth(clampPaneWidth(rightEdge - ev.clientX));
    };
    const onEnd = () => {
      setIsResizingPane(false);
      try {
        if (splitter.hasPointerCapture(pointerId)) {
          splitter.releasePointerCapture(pointerId);
        }
      } catch {
        // ignore
      }
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", onEnd);
      window.removeEventListener("pointercancel", onEnd);
    };
    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", onEnd);
    window.addEventListener("pointercancel", onEnd);
  };

  const markdownComponents = useMemo<Components>(
    () => ({
      a({ href, children, ...props }) {
        return (
          <a href={href} target="_blank" rel="noopener noreferrer" {...props}>
            {children}
          </a>
        );
      },
      code({ className, children }) {
        return (
          <CodeBlock
            className={className}
            onInspect={openArtifactInPane}
            activeArtifactCode={inspectedArtifact?.code ?? null}
          >
            {children}
          </CodeBlock>
        );
      }
    }),
    [inspectedArtifact?.code]
  );

  const formRef = useRef<HTMLFormElement | null>(null);
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const threadRef = useRef<HTMLDivElement | null>(null);
  const latestMsgRef = useRef<HTMLElement | null>(null);
  const bottomSentinelRef = useRef<HTMLDivElement | null>(null);
  const userScrolledUpRef = useRef(false);
  const settingsDialogRef = useRef<HTMLDialogElement | null>(null);
  const wsDialogRef = useRef<HTMLDialogElement | null>(null);
  useDialogLightDismiss(settingsDialogRef);
  useDialogLightDismiss(wsDialogRef);

  const composerId = useId();
  const modelSelectId = useId();
  const execNodeId = useId();
  const workspaceId = useId();
  const wsTitleId = useId();
  const selectAllId = useId();
  const selectRowPrefix = useId();
  const supportsHasSelector = useMemo(
    () => typeof CSS !== "undefined" && typeof CSS.supports === "function" && CSS.supports("selector(:has(*))"),
    []
  );

  const fetchRulesAudit = async () => {
    try {
      const params = new URLSearchParams({
        conv_id: activeId ?? "",
        workspace_subpath: effectiveConfig.workspace_subpath || "",
        agent_mode: effectiveConfig.agent_mode ?? "build",
        tools_enabled: String(effectiveConfig.tools_enabled),
        auto_approve: String(effectiveConfig.auto_approve)
      });
      const res = await fetch(`/api/chat/rules/audit?${params.toString()}`);
      if (res.ok) {
        const snap = (await res.json()) as RulesAuditSnapshot;
        setRulesAudit(snap);
      }
    } catch {
      // ignore audit fetch errors
    }
  };

  useEffect(() => {
    void fetchRulesAudit();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [
    activeId,
    effectiveConfig.workspace_subpath,
    effectiveConfig.agent_mode,
    effectiveConfig.tools_enabled,
    effectiveConfig.auto_approve
  ]);
  const activeWorkspaceKey = useMemo(
    () => (effectiveConfig.workspace_subpath || "").trim().replace(/^\/+|\/+$/g, "") || ".",
    [effectiveConfig.workspace_subpath]
  );

  const effectiveSkillIds = useMemo(() => {
    const wsRule = scopedConfig.workspaces[activeWorkspaceKey];
    return Array.from(
      new Set([
        ...(scopedConfig.global_scope.skills ?? []),
        ...(wsRule?.skills ?? []),
        ...(effectiveConfig.enabled_skills ?? [])
      ])
    );
  }, [scopedConfig, activeWorkspaceKey, effectiveConfig.enabled_skills]);

  const effectiveMcpIds = useMemo(() => {
    const wsRule = scopedConfig.workspaces[activeWorkspaceKey];
    return Array.from(
      new Set([
        ...(scopedConfig.global_scope.mcps ?? []),
        ...(wsRule?.mcps ?? []),
        ...(effectiveConfig.enabled_mcps ?? [])
      ])
    );
  }, [scopedConfig, activeWorkspaceKey, effectiveConfig.enabled_mcps]);

  const activeExternalMcps = useMemo(() => {
    return mcps.filter((m) => {
      if (!effectiveMcpIds.includes(m.id)) return false;
      const eg =
        m.egress ??
        classifyClientMcpEgress({
          transport: m.transport,
          command: m.command,
          args: m.args,
          url: m.url,
          envKeys: Object.keys(m.env)
        }).kind;
      return eg !== "local";
    });
  }, [mcps, effectiveMcpIds]);

  const modelOptions = useMemo(() => {
    const capLookup = new Map<string, string[]>();
    for (const n of snapshot?.nodes ?? []) {
      for (const m of [...(n.telemetry?.models ?? []), ...(n.telemetry?.strata_models ?? []), ...(n.telemetry?.mlx_models ?? [])]) {
        if (m.capabilities && m.capabilities.length > 0) {
          capLookup.set(`${n.node_id}:${m.id}`, m.capabilities);
        }
      }
    }
    const autoCaps = new Set<string>();
    const activeRoleNames: string[] = [];
    for (const a of snapshot?.aliases ?? []) {
      activeRoleNames.push(a.alias);
      const primaryCaps = capLookup.get(`${a.primary_node}:${a.primary_model}`) ?? [];
      const fallbackCaps =
        a.fallback_node && a.fallback_model
          ? (capLookup.get(`${a.fallback_node}:${a.fallback_model}`) ?? [])
          : [];
      for (const c of primaryCaps) {
        autoCaps.add(c);
      }
      if (
        a.task_kind === "vision" &&
        (primaryCaps.includes("vision") || fallbackCaps.includes("vision"))
      ) {
        autoCaps.add("vision");
      }
      if (a.task_kind === "code") autoCaps.add("coder");
      if (a.task_kind === "embed") autoCaps.add("embed");
      if (a.alias === "reasoning") autoCaps.add("reasoning");
    }
    const autoPreview =
      activeRoleNames.length > 0
        ? `auto (${activeRoleNames.slice(0, 4).join("/")}${activeRoleNames.length > 4 ? "…" : ""})`
        : "auto";
    const opts: Array<{
      value: string;
      label: string;
      group: string;
      capabilities?: string[];
    }> = [
      {
        value: "auto",
        label: autoPreview,
        group: "Routing",
        capabilities: Array.from(autoCaps)
      }
    ];
    for (const a of snapshot?.aliases ?? []) {
      opts.push({
        value: a.alias,
        label: `${a.alias}${a.managed_by === "auto" ? " [auto]" : ""} → ${a.primary_node}/${formatModelDisplayName(a.primary_model)}`,
        group: "Aliases",
        capabilities: capLookup.get(`${a.primary_node}:${a.primary_model}`)
      });
    }
    for (const n of snapshot?.nodes ?? []) {
      for (const m of [...(n.telemetry?.models ?? []), ...(n.telemetry?.strata_models ?? []), ...(n.telemetry?.mlx_models ?? [])]) {
        if (isNonFirstShardModel(m.id)) continue;
        opts.push({
          value: `${n.node_id}/${m.id}`,
          label: `${n.node_id}/${formatModelDisplayName(m.id)} (${m.status})`,
          group: n.display_name,
          capabilities: m.capabilities
        });
      }
    }
    return opts;
  }, [snapshot]);

  const selectedModelCaps = useMemo(
    () => modelOptions.find((o) => o.value === effectiveConfig.model)?.capabilities ?? [],
    [modelOptions, effectiveConfig.model]
  );

  const loadMessages = async (convId: string) => {
    try {
      const res = await fetch(`/api/chat/conversations/${encodeURIComponent(convId)}/messages`);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const list = (await res.json()) as ChatMessageRecord[];
      setMessages(list);
      setMessagesLoadedTick((t) => t + 1);
    } catch (err) {
      onError(err instanceof Error ? err.message : "Failed to load messages");
    }
  };

  const loadContextCatalog = async () => {
    try {
      const [sRes, mRes, scRes] = await Promise.all([
        fetch("/api/skills"),
        fetch("/api/mcp"),
        fetch("/api/chat/scopes")
      ]);
      if (sRes.ok) setSkills((await sRes.json()) as SkillItem[]);
      if (mRes.ok) setMcps((await mRes.json()) as McpServerConfig[]);
      if (scRes.ok) setScopedConfig((await scRes.json()) as ScopedExtensionsConfig);
    } catch {
      // non-fatal
    }
  };

  useEffect(() => {
    void loadConversations(true);
    void loadContextCatalog();
  }, []);

  useEffect(() => {
    const onOpenConv = (e: Event) => {
      const convId = (e as CustomEvent<{ id?: string }>).detail?.id;
      if (!convId) return;
      void loadConversations().then(() => setActiveId(convId));
    };
    window.addEventListener("splitch:open-conversation", onOpenConv);
    return () => window.removeEventListener("splitch:open-conversation", onOpenConv);
  }, []);

  useEffect(() => {
    userScrolledUpRef.current = false;
    if (!activeId) {
      setMessages([]);
      return;
    }
    void loadMessages(activeId);
  }, [activeId]);

  // Open chats scrolled to the bottom by default unless user has manually scrolled up
  useLayoutEffect(() => {
    const el = threadRef.current;
    if (!el || userScrolledUpRef.current) return;
    el.scrollTop = el.scrollHeight;
  }, [activeId, messagesLoadedTick, messages.length]);

  // IntersectionObserver fallback for floating Jump-to-Bottom when scroll-state queries unsupported
  useEffect(() => {
    if (CSS.supports("container-type", "scroll-state")) return;
    const scroller = threadRef.current;
    const sentinel = bottomSentinelRef.current;
    if (!scroller || !sentinel) return;
    const observer = new IntersectionObserver(
      (entries) => {
        for (const entry of entries) {
          scroller.classList.toggle("is-scrolled-up", !entry.isIntersecting);
        }
      },
      { root: scroller, threshold: 0.1 }
    );
    observer.observe(sentinel);
    return () => observer.disconnect();
  }, [activeId, messages.length]);

  const handleThreadScroll = () => {
    const el = threadRef.current;
    if (!el) return;
    const distFromBottom = el.scrollHeight - el.scrollTop - el.clientHeight;
    userScrolledUpRef.current = distFromBottom > 64;
  };

  const jumpToBottom = () => {
    userScrolledUpRef.current = false;
    const el = threadRef.current;
    if (!el) return;
    const reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    el.scrollTo({ top: el.scrollHeight, behavior: reduced ? "instant" : "smooth" });
  };

  const updateConfig = (patch: Partial<DraftChatConfig>) => {
    if (activeConv) {
      void patchConversation(activeConv.id, patch);
    } else {
      setDraftConfig((prev) => ({ ...prev, ...patch }));
    }
  };

  const selectScopeTarget = (target: "chat" | "workspace" | "global", sc = scopedConfig) => {
    setContextScopeTarget(target);
    if (target === "global") {
      setSettingsSkills(sc.global_scope.skills ?? []);
      setSettingsMcps(sc.global_scope.mcps ?? []);
    } else if (target === "workspace") {
      const rule = sc.workspaces[activeWorkspaceKey];
      setSettingsSkills(rule?.skills ?? []);
      setSettingsMcps(rule?.mcps ?? []);
    } else {
      setSettingsSkills(effectiveConfig.enabled_skills || []);
      setSettingsMcps(effectiveConfig.enabled_mcps || []);
    }
  };

  const openContextDialog = () => {
    void loadContextCatalog();
    setSettingsPrompt(effectiveConfig.system_prompt || "");
    selectScopeTarget("chat");
    settingsDialogRef.current?.showModal();
  };

  const saveContextSettings = async (e: React.FormEvent) => {
    e.preventDefault();
    try {
      if (contextScopeTarget === "global") {
        const res = await fetch("/api/chat/scopes/global", {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ skills: settingsSkills, mcps: settingsMcps })
        });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        setScopedConfig((await res.json()) as ScopedExtensionsConfig);
        if (settingsPrompt !== (effectiveConfig.system_prompt || "")) {
          updateConfig({ system_prompt: settingsPrompt });
        }
      } else if (contextScopeTarget === "workspace") {
        const res = await fetch("/api/chat/scopes/workspace", {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            workspace: activeWorkspaceKey,
            skills: settingsSkills,
            mcps: settingsMcps
          })
        });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        setScopedConfig((await res.json()) as ScopedExtensionsConfig);
        if (settingsPrompt !== (effectiveConfig.system_prompt || "")) {
          updateConfig({ system_prompt: settingsPrompt });
        }
      } else {
        updateConfig({
          system_prompt: settingsPrompt,
          enabled_skills: settingsSkills,
          enabled_mcps: settingsMcps
        });
      }
      settingsDialogRef.current?.close();
    } catch (err) {
      onError(err instanceof Error ? err.message : "Failed to save scoped context settings");
    }
  };

  const fetchWorkspaceDirs = async (nodeId: string, subpath: string) => {
    setWsLoading(true);
    setWsError(null);
    try {
      const res = await fetch(
        `/api/nodes/${encodeURIComponent(nodeId)}/dirs?subpath=${encodeURIComponent(subpath)}`
      );
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        throw new Error(body.detail || `HTTP ${res.status}`);
      }
      setWsListing((await res.json()) as WorkspaceDirListing);
    } catch (err) {
      setWsListing(null);
      setWsError(err instanceof Error ? err.message : "Failed to browse workspace");
    } finally {
      setWsLoading(false);
    }
  };

  const openWorkspaceBrowser = () => {
    const nodes = snapshot?.nodes ?? [];
    const target =
      effectiveConfig.exec_node ||
      nodes.find((n) => n.online && n.telemetry?.tools_enabled)?.node_id ||
      nodes.find((n) => n.online)?.node_id ||
      "";
    setWsBrowseNode(target);
    wsDialogRef.current?.showModal();
    if (target) {
      void fetchWorkspaceDirs(target, effectiveConfig.workspace_subpath || "");
    } else {
      setWsListing(null);
      setWsError("No online node available to browse.");
    }
  };

  const handleFiles = async (files: FileList | File[]) => {
    const imgs = Array.from(files).filter((f) => f.type.startsWith("image/"));
    if (imgs.length === 0) return;
    try {
      const urls = await Promise.all(imgs.slice(0, 4).map(readFileAsDataUrl));
      setAttachedImages((prev) => [...prev, ...urls].slice(0, 6));
    } catch (err) {
      onError(err instanceof Error ? err.message : "Image read failed");
    }
  };

  const handlePaste = (e: React.ClipboardEvent<HTMLTextAreaElement>) => {
    const items = Array.from(e.clipboardData.items);
    const imgFiles = items
      .filter((it) => it.type.startsWith("image/"))
      .map((it) => it.getAsFile())
      .filter((f): f is File => f !== null);
    if (imgFiles.length > 0) {
      e.preventDefault();
      void handleFiles(imgFiles);
    }
  };

  const {
    streaming,
    agentStatus,
    streamingDraft,
    streamingTools,
    pendingApprovals,
    sendPrompt,
    stopGeneration,
    resolveApproval,
    clearStreamingState
  } = useChatStream({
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
  });
  streamingRef.current = streaming;
  clearStreamingRef.current = clearStreamingState;

  // Live context window progress metrics (accounts for non-destructive compaction watermark)
  const contextStats = useMemo(() => {
    const watermark = activeConv?.compacted_through_ts ?? 0;
    const summaryText = activeConv?.compacted_summary ?? "";
    const allMsgs = streamingDraft ? [...messages, streamingDraft, ...streamingTools] : messages;
    const activeMsgs =
      watermark > 0 ? allMsgs.filter((m) => m.created_at > watermark) : allMsgs;

    let lastRealIdx = -1;
    let lastRealTotal = 0;
    let maxTokens = 0;

    for (let i = activeMsgs.length - 1; i >= 0; i -= 1) {
      const meta = activeMsgs[i].meta;
      if (meta?.context_window && !maxTokens) {
        maxTokens = meta.context_window;
      }
      if (meta?.total_tokens && lastRealIdx === -1) {
        lastRealIdx = i;
        lastRealTotal = meta.total_tokens;
      }
    }

    if (!maxTokens) {
      const nodes = snapshot?.nodes ?? [];
      const targetNode =
        nodes.find((n) => n.node_id === effectiveConfig.exec_node && n.telemetry?.context_length) ??
        nodes.find((n) => n.online && n.telemetry?.context_length);
      maxTokens = targetNode?.telemetry?.context_length ?? 32768;
    }

    let deltaChars = composerText.length;
    if (lastRealIdx >= 0 && watermark === 0) {
      for (let i = lastRealIdx + 1; i < activeMsgs.length; i += 1) {
        deltaChars += (activeMsgs[i].content?.length ?? 0) + (activeMsgs[i].reasoning?.length ?? 0);
      }
      return {
        used: lastRealTotal + Math.ceil(deltaChars / 4),
        max: maxTokens,
        estimated: deltaChars > 0
      };
    }

    let baseChars = 180 + (effectiveConfig.system_prompt?.length ?? 0) + summaryText.length;
    for (const sid of effectiveSkillIds) {
      const sk = skills.find((s) => s.id === sid);
      if (sk) baseChars += Math.min(sk.content.length, 8000);
    }
    for (const m of activeMsgs) {
      baseChars += (m.content?.length ?? 0) + (m.reasoning?.length ?? 0);
    }
    return {
      used: Math.ceil((baseChars + deltaChars) / 4),
      max: maxTokens,
      estimated: true
    };
  }, [activeConv, messages, streamingDraft, streamingTools, composerText, effectiveConfig, effectiveSkillIds, skills, snapshot]);

  // Keep viewport pinned to bottom during streaming unless user scrolled up
  useLayoutEffect(() => {
    const el = threadRef.current;
    if (!el || !streaming || userScrolledUpRef.current) return;
    el.scrollTop = el.scrollHeight;
  }, [streaming, streamingDraft?.content, streamingDraft?.reasoning, streamingTools.length]);

  const setChatLayoutMode = async (mode: "single" | "split" | "tile"): Promise<string[]> => {
    setChatLayout(mode);
    if (mode === "single") {
      setFocusedPaneIdx(0);
      return [];
    }
    if (typeof window !== "undefined") {
      if (window.innerWidth < 1500) {
        setSidebarCollapsed(true);
      }
      if (window.innerWidth < 1600) {
        setArtifactPaneOpen(false);
      }
    }
    const desiredExtra = mode === "split" ? 1 : 3;
    const current = secondaryPaneIds.filter((id) => id && id !== activeId);
    if (current.length >= desiredExtra) {
      const sliced = current.slice(0, desiredExtra);
      setSecondaryPaneIds(sliced);
      return sliced;
    }
    const pool = conversations
      .map((c) => c.id)
      .filter((id) => id !== activeId && !current.includes(id));
    const next = [...current];
    while (next.length < desiredExtra) {
      if (pool.length > 0) {
        const candidate = pool.shift();
        if (candidate) next.push(candidate);
        continue;
      }
      try {
        const res = await fetch("/api/chat/conversations", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ title: `Split Chat ${next.length + 1}` })
        });
        if (!res.ok) break;
        const created = (await res.json()) as ConversationSummary;
        setConversations((prev) => [created, ...prev]);
        next.push(created.id);
      } catch {
        break;
      }
    }
    setSecondaryPaneIds(next);
    return next;
  };

  const handleCompareModels = async () => {
    const modelValues = modelOptions.map((m) => m.value);
    const primaryModel = modelValues.includes("coder")
      ? "coder"
      : (activeConv?.model || modelValues[0] || "auto");
    const secondaryModel = modelValues.includes("fast") && primaryModel !== "fast"
      ? "fast"
      : (modelValues.find((m) => m !== primaryModel) ?? primaryModel);

    const panes = await setChatLayoutMode("split");
    setBroadcastMode(true);

    if (activeId) {
      void updateConfig({ model: primaryModel });
    }
    const secondId = panes[0];
    if (secondId) {
      try {
        const res = await fetch(`/api/chat/conversations/${secondId}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ model: secondaryModel })
        });
        if (res.ok) {
          const updated = (await res.json()) as ConversationSummary;
          setConversations((prev) => prev.map((c) => (c.id === secondId ? updated : c)));
        }
      } catch {
        // ignore secondary model patch failure
      }
    }
  };

  const handleSubmit = (e: React.FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    if (streaming) return;
    const text = composerText;
    const imgs = attachedImages;
    const mentions = attachedMentions;
    if (!text.trim() && imgs.length === 0 && mentions.length === 0) return;
    setComposerText("");
    setAttachedImages([]);
    setAttachedMentions([]);
    if (broadcastMode && chatLayout !== "single" && secondaryPaneIds.length > 0) {
      window.dispatchEvent(
        new CustomEvent("splitch:broadcast-prompt", {
          detail: { text, images: imgs, mentions }
        })
      );
    }
    void sendPrompt(text, imgs, undefined, mentions);
  };

  const handleComposerKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      if (e.nativeEvent.isComposing || e.keyCode === 229) return;
      formRef.current?.requestSubmit();
    }
  };

  const forkFromMessage = async (msg: ChatMessageRecord) => {
    if (streaming || !activeId) return;
    try {
      const res = await fetch(
        `/api/chat/conversations/${encodeURIComponent(activeId)}/fork`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ from_message_id: msg.id, fork_kv: true })
        }
      );
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = (await res.json()) as {
        conversation?: ConversationSummary;
        kv_forked?: boolean;
      };
      await loadConversations();
      if (data.conversation?.id) {
        setActiveId(data.conversation.id);
        await loadMessages(data.conversation.id);
      }
    } catch (err) {
      onError(err instanceof Error ? err.message : "Failed to fork conversation");
    }
  };

  const undoTurn = async (msg: ChatMessageRecord) => {
    if (streaming || !activeId) return;
    try {
      const res = await fetch(
        `/api/chat/conversations/${encodeURIComponent(activeId)}/messages/${encodeURIComponent(msg.id)}/undo-turn`,
        { method: "POST" }
      );
      if (!res.ok) {
        let detail = `HTTP ${res.status}`;
        try {
          const body = (await res.json()) as { detail?: string };
          if (body?.detail) detail = body.detail;
        } catch {
          // ignore
        }
        throw new Error(detail);
      }
      const data = (await res.json()) as { backup_stash_sha?: string };
      setMessages((prev) =>
        prev.map((m) =>
          m.id === msg.id
            ? {
                ...m,
                meta: {
                  ...m.meta,
                  turn_checkpoint: {
                    ...(m.meta.turn_checkpoint ?? {}),
                    undone: true,
                    backup_stash_sha: data.backup_stash_sha
                  }
                }
              }
            : m
        )
      );
    } catch (err) {
      onError(err instanceof Error ? err.message : "Failed to undo turn");
    }
  };

  const editAndBranch = async (msg: ChatMessageRecord) => {
    if (streaming) return;
    try {
      const res = await fetch(`/api/chat/messages/${encodeURIComponent(msg.id)}`, {
        method: "DELETE"
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      if (activeId) await loadMessages(activeId);
      setComposerText(msg.content);
      setAttachedImages(msg.images || []);
      textareaRef.current?.focus();
    } catch (err) {
      onError(err instanceof Error ? err.message : "Failed to branch message");
    }
  };

  const regenerateFromAssistant = async (asstIndex: number) => {
    if (streaming || !activeId) return;
    let prevUser: ChatMessageRecord | null = null;
    for (let i = asstIndex - 1; i >= 0; i -= 1) {
      if (messages[i].role === "user") {
        prevUser = messages[i];
        break;
      }
    }
    if (!prevUser) return;
    try {
      const res = await fetch(`/api/chat/messages/${encodeURIComponent(prevUser.id)}`, {
        method: "DELETE"
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      await loadMessages(activeId);
      await sendPrompt(prevUser.content, prevUser.images || [], activeId);
    } catch (err) {
      onError(err instanceof Error ? err.message : "Regenerate failed");
    }
  };

  const copyMessage = async (msg: ChatMessageRecord) => {
    try {
      await navigator.clipboard.writeText(msg.content);
      setCopiedMsgId(msg.id);
      window.setTimeout(() => setCopiedMsgId(null), 1500);
    } catch {
      // clipboard unavailable
    }
  };

  const exportMarkdown = () => {
    if (!activeConv) return;
    const lines: string[] = [
      `# ${activeConv.title}`,
      "",
      `- **Model:** \`${activeConv.model}\``,
      `- **Exec Node:** \`${activeConv.exec_node || "auto"}\``,
      `- **Workspace:** \`${activeConv.workspace_subpath || "."}\``,
      ""
    ];
    for (const m of messages) {
      if (m.role === "user") {
        lines.push(`## User`, "", m.content, "");
      } else if (m.role === "assistant") {
        const tag = m.meta.node ? ` (${m.meta.node}/${m.meta.model})` : "";
        lines.push(`## Assistant${tag}`, "");
        if (m.reasoning) {
          lines.push("<details><summary>Thinking</summary>", "", m.reasoning, "", "</details>", "");
        }
        if (m.content) lines.push(m.content, "");
      } else if (m.role === "tool") {
        lines.push(`### Tool: \`${m.tool_name || "tool"}\``, "", "```", m.content, "```", "");
      }
    }
    const blob = new Blob([lines.join("\n")], { type: "text/markdown;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    const slug = activeConv.title.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "");
    a.download = `${slug || "splitch-chat"}.md`;
    a.click();
    URL.revokeObjectURL(url);
  };

  const displayMessages = useMemo(() => {
    const combined = [...messages];
    if (streamingDraft) combined.push(streamingDraft);
    if (streamingTools.length > 0) combined.push(...streamingTools);
    return combined;
  }, [messages, streamingDraft, streamingTools]);

  const toolResultsByCallId = useMemo(() => {
    const map: Record<string, ChatMessageRecord> = {};
    for (const m of displayMessages) {
      if (m.role === "tool" && m.tool_call_id) {
        map[m.tool_call_id] = m;
      }
    }
    return map;
  }, [displayMessages]);

  const visibleMessages = useMemo(
    () => displayMessages.filter((m) => m.role !== "tool"),
    [displayMessages]
  );

  const toggleSelection = (list: string[], id: string, setter: (v: string[]) => void) => {
    setter(list.includes(id) ? list.filter((x) => x !== id) : [...list, id]);
  };

  const activeWorkspaceNode = useMemo(() => {
    const nodes = snapshot?.nodes ?? [];
    if (effectiveConfig.exec_node) {
      return nodes.find((n) => n.node_id === effectiveConfig.exec_node) ?? null;
    }
    return nodes.find((n) => n.online && n.telemetry?.tools_enabled) ?? null;
  }, [snapshot?.nodes, effectiveConfig.exec_node]);

  const wsNodeId = activeWorkspaceNode?.node_id ?? "";
  const wsToolsEnabled = Boolean(
    activeWorkspaceNode?.online && activeWorkspaceNode?.telemetry?.tools_enabled
  );

  const {
    workspaceInspect,
    setWorkspaceInspect,
    gitStatus,
    gitLoading,
    refreshGitStatus,
    openWorkspaceFile,
    openWorkspaceDiff
  } = useWorkspaceDrawer({
    wsNodeId,
    wsToolsEnabled,
    workspaceSubpath: effectiveConfig.workspace_subpath,
    streaming,
    onError,
    onBeforeOpen: () => setInspectedArtifact(null),
    onAutoCollapseSidebar: () => setSidebarCollapsed(true)
  });

  const attachWorkspacePath = (relPath: string) => {
    const token = `@${relPath}`;
    setComposerText((prev) => {
      if (!prev.trim()) return `${token} `;
      return prev.endsWith(" ") || prev.endsWith("\n") ? `${prev}${token} ` : `${prev} ${token} `;
    });
    textareaRef.current?.focus();
  };

  const rightPaneOpen = Boolean(
    artifactPaneOpen || inspectedArtifact || workspaceInspect || inspectedSwarm
  );

  return (
    <div
      ref={layoutRef}
      className={`chat-layout ${sidebarCollapsed ? "chat-layout--sidebar-collapsed" : ""} ${
        rightPaneOpen ? "chat-layout--with-artifact" : ""
      } ${isResizingPane || isResizingSidebar ? "chat-layout--resizing" : ""}`}
      style={
        {
          "--sidebar-width": `${sidebarWidth}px`,
          ...(rightPaneOpen ? { "--artifact-pane-width": `${paneWidth}px` } : {})
        } as React.CSSProperties
      }
    >
      <ChatSidebar
        sidebarCollapsed={sidebarCollapsed}
        sidebarMode={sidebarMode}
        setSidebarMode={setSidebarMode}
        dirtyCount={gitStatus?.changes?.length ?? 0}
        workspaceProps={{
          nodeId: wsNodeId,
          subpath: effectiveConfig.workspace_subpath,
          model: effectiveConfig.model,
          toolsEnabled: wsToolsEnabled,
          gitStatus,
          gitLoading,
          onRefreshGit: refreshGitStatus,
          onOpenFile: (p) => void openWorkspaceFile(p),
          onOpenDiff: (p, st) => void openWorkspaceDiff(p, st),
          onAttachPath: attachWorkspacePath,
          onOpenWorkspaceDialog: openWorkspaceBrowser,
          onConfirm,
          onError
        }}
        streaming={streaming}
        searchOpen={searchOpen}
        setSearchOpen={setSearchOpen}
        sidebarQuery={sidebarQuery}
        setSidebarQuery={setSidebarQuery}
        searchInputRef={searchInputRef}
        selectMode={selectMode}
        setSelectMode={setSelectMode}
        exitSelectMode={exitSelectMode}
        sidebarView={sidebarView}
        switchSidebarView={switchSidebarView}
        conversations={conversations}
        trash={trash}
        filteredConversations={filteredConversations}
        activeId={activeId}
        setActiveId={setActiveId}
        selectAllId={selectAllId}
        selectAllRef={selectAllRef}
        selectRowPrefix={selectRowPrefix}
        supportsHasSelector={supportsHasSelector}
        shiftHeldRef={shiftHeldRef}
        allVisibleSelected={allVisibleSelected}
        visibleSelectedCount={visibleSelectedCount}
        selectedIds={selectedIds}
        toggleSelectAllVisible={toggleSelectAllVisible}
        handleSelectChange={handleSelectChange}
        createConversation={createConversation}
        patchConversation={patchConversation}
        requestTrashConversation={requestTrashConversation}
        restoreConversation={restoreConversation}
        requestPermanentDelete={requestPermanentDelete}
        requestBulkTrash={requestBulkTrash}
        bulkRestoreSelected={bulkRestoreSelected}
        requestBulkPermanentDelete={requestBulkPermanentDelete}
        requestEmptyTrash={requestEmptyTrash}
      />

      {!sidebarCollapsed && (
        <div
          className="chat-splitter chat-splitter--left"
          role="separator"
          tabIndex={0}
          aria-orientation="vertical"
          aria-label="Resize sidebar pane"
          aria-valuemin={180}
          aria-valuemax={520}
          aria-valuenow={sidebarWidth}
          title="Drag to resize • Double-click to reset width"
          onPointerDown={startSidebarResize}
          onDoubleClick={() => setSidebarWidth(210)}
          onKeyDown={(e) => {
            if (e.key === "ArrowRight") {
              e.preventDefault();
              setSidebarWidth((w) => clampSidebarWidth(w + 24));
            } else if (e.key === "ArrowLeft") {
              e.preventDefault();
              setSidebarWidth((w) => clampSidebarWidth(w - 24));
            }
          }}
        />
      )}

      <section className="chat-main" aria-label="Agent Chat Workspace">
        <ChatToolbar
          sidebarCollapsed={sidebarCollapsed}
          onToggleSidebar={() => setSidebarCollapsed((v) => !v)}
          modelSelectId={modelSelectId}
          execNodeId={execNodeId}
          effectiveConfig={effectiveConfig}
          streaming={streaming}
          modelOptions={modelOptions}
          snapshot={snapshot}
          updateConfig={updateConfig}
          openWorkspaceBrowser={openWorkspaceBrowser}
          chatLayout={chatLayout}
          onSetChatLayoutMode={(mode) => void setChatLayoutMode(mode)}
          onCompareModels={() => void handleCompareModels()}
          onOpenSecondOpinion={() => setSecondOpinionOpen(true)}
          broadcastMode={broadcastMode}
          onToggleBroadcastMode={() => setBroadcastMode((v) => !v)}
          swarmRuns={swarmRuns}
          latestSwarmRun={latestSwarmRun}
          swarmLayout={swarmLayout}
          onSetSwarmLayout={setSwarmLayout}
          onInspectSwarmAgent={handleInspectSwarmAgent}
          convArtifacts={convArtifacts}
          artifactPaneOpen={artifactPaneOpen}
          onToggleArtifactPane={() => setArtifactPaneOpen((v) => !v)}
          inspectedArtifact={inspectedArtifact}
          lastArtifact={lastArtifact}
          onOpenArtifactInPane={openArtifactInPane}
          rulesAudit={rulesAudit}
          onRefreshRulesAudit={() => void fetchRulesAudit()}
          toolbarMenuOpen={toolbarMenuOpen}
          onToggleToolbarMenu={() => setToolbarMenuOpen((v) => !v)}
          onCloseToolbarMenu={() => setToolbarMenuOpen(false)}
          activeConv={activeConv}
          hasMessages={messages.length > 0}
          onExportMarkdown={exportMarkdown}
        />

        {swarmLayout === "tile" && latestSwarmRun ? (
          <SwarmTileGrid
            run={latestSwarmRun}
            posts={swarmBoardPosts}
            worktreeItems={worktreeItems}
            worktreeLoading={worktreeLoading}
            liveTextByAgent={swarmLiveText}
            liveReasoningByAgent={swarmLiveReasoning}
            pulseAgentIds={swarmPulseAgents}
            wsConnected={swarmWsConnected}
            onClose={() => setSwarmLayout("single")}
            onCancelAgent={handleCancelSwarmAgent}
            onSteerAgent={handleSteerSwarmAgent}
            onPostBoard={handlePostSwarmBoard}
            onRefreshWorktrees={() => void fetchWorktrees(latestSwarmRun.id)}
            onMergeWorktree={handleMergeWorktree}
            onDiscardWorktree={handleDiscardWorktree}
            onOpenWorktreeDiff={(_wtSub, filePath) => void openWorkspaceDiff(filePath, false)}
          />
        ) : (
          <div
            className={
              swarmLayout === "split" && latestSwarmRun
                ? "chat-swarm-split"
                : chatLayout !== "single" && secondaryPaneIds.length > 0
                  ? chatLayout === "tile"
                    ? "chat-multi-tile"
                    : "chat-multi-split"
                  : "chat-swarm-single"
            }
          >
            <div
              className={`chat-swarm-split__thread ${
                chatLayout !== "single" && focusedPaneIdx === 0 ? "chat-pane-primary--focused" : ""
              }`}
              onMouseDown={() => setFocusedPaneIdx(0)}
            >
              {chatLayout !== "single" && secondaryPaneIds.length > 0 && (
                <div className="chat-pane-primary__head">
                  <strong className="chat-pane-primary__title">
                    {activeConv?.title || "Primary Chat"}
                  </strong>
                  <select
                    className="chat-pane-card__select"
                    value={inferRolePresetId(effectiveConfig.system_prompt)}
                    aria-label="Primary pane role"
                    disabled={streaming}
                    title="Assign role preset to primary pane"
                    onChange={(e) => {
                      const preset = ROLE_PRESETS.find((r) => r.id === e.target.value);
                      if (preset) {
                        updateConfig({ system_prompt: preset.systemPrompt });
                      }
                    }}
                  >
                    {ROLE_PRESETS.map((r) => (
                      <option key={r.id} value={r.id}>
                        {r.label}
                      </option>
                    ))}
                    {inferRolePresetId(effectiveConfig.system_prompt) === "custom" && (
                      <option value="custom">Role: Custom</option>
                    )}
                  </select>
                </div>
              )}
              <ChatMessageList
          activeId={activeId}
          activeConv={activeConv}
          visibleMessages={visibleMessages}
          messages={messages}
          nodes={snapshot?.nodes ?? []}
          streaming={streaming}
          copiedMsgId={copiedMsgId}
          toolResultsByCallId={toolResultsByCallId}
          pendingApprovals={pendingApprovals}
          thinkingDisplay={thinkingDisplay}
          inspectedArtifact={inspectedArtifact}
          markdownComponents={markdownComponents}
          threadRef={threadRef}
          latestMsgRef={latestMsgRef}
          bottomSentinelRef={bottomSentinelRef}
          handleThreadScroll={handleThreadScroll}
          jumpToBottom={jumpToBottom}
          openArtifactInPane={openArtifactInPane}
          resolveApproval={resolveApproval}
          editAndBranch={editAndBranch}
          onForkFromMessage={forkFromMessage}
          onUndoTurn={undoTurn}
          copyMessage={copyMessage}
          regenerateFromAssistant={regenerateFromAssistant}
          clearCompaction={clearCompaction}
          onContinueTurn={() => void sendPrompt("Continue", [])}
          swarmRuns={swarmRuns}
          inspectedSwarmAgentId={inspectedSwarm?.agentId ?? null}
          onInspectSwarmAgent={handleInspectSwarmAgent}
          onCancelSwarmAgent={handleCancelSwarmAgent}
          enabledMcps={effectiveConfig.enabled_mcps}
          onEnableMcp={(mcpId) => {
            const next = Array.from(new Set([...(effectiveConfig.enabled_mcps ?? []), mcpId]));
            updateConfig({ enabled_mcps: next });
          }}
          onOpenMcpTab={onOpenMcpTab}
          enabledSkills={effectiveConfig.enabled_skills}
          onEnableSkill={(skillId) => {
            const next = Array.from(new Set([...(effectiveConfig.enabled_skills ?? []), skillId]));
            updateConfig({ enabled_skills: next });
          }}
          onOpenSkillsTab={onOpenSkillsTab}
          savedMemoryMsgIds={savedMemoryMsgIds}
          onOpenOverviewTab={onOpenOverviewTab}
          onOpenModelsTab={onOpenModelsTab}
          onQuickPrompt={(prompt) => {
            setComposerText(prompt);
            textareaRef.current?.focus();
          }}
          onSaveToMemory={async (msg) => {
            const snippet = msg.content.trim().slice(0, 1200);
            if (!snippet) return;
            const res = await fetch("/api/memories", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({
                scope: `project:${activeWorkspaceKey || "default"}`,
                kind: "fact",
                content: snippet,
                importance: 0.7
              })
            });
            if (res.ok) {
              setSavedMemoryMsgIds((prev) => ({ ...prev, [msg.id]: true }));
              setCompactNotice("Saved response to Long-Term Memory");
              window.setTimeout(() => setCompactNotice(null), 3500);
            }
          }}
        />
            </div>
            {swarmLayout === "split" && latestSwarmRun ? (
              <>
                <div
                  className="chat-splitter"
                  role="separator"
                  tabIndex={0}
                  aria-orientation="vertical"
                  aria-label="Resize Swarm split pane"
                  onPointerDown={(e) => {
                    e.preventDefault();
                    const splitter = e.currentTarget;
                    const startX = e.clientX;
                    const startW = swarmSplitWidth;
                    splitter.setPointerCapture(e.pointerId);
                    const onMove = (mv: PointerEvent) => {
                      const next = Math.max(280, Math.min(760, startW - (mv.clientX - startX)));
                      setSwarmSplitWidth(next);
                    };
                    const onUp = (up: PointerEvent) => {
                      if (splitter.hasPointerCapture(up.pointerId)) {
                        splitter.releasePointerCapture(up.pointerId);
                      }
                      window.removeEventListener("pointermove", onMove);
                      window.removeEventListener("pointerup", onUp);
                      try {
                        localStorage.setItem("splitch_swarm_split_width", String(swarmSplitWidth));
                      } catch {
                        // ignore storage errors
                      }
                    };
                    window.addEventListener("pointermove", onMove);
                    window.addEventListener("pointerup", onUp);
                  }}
                />
                <div
                  className="chat-swarm-split__pane"
                  style={{ width: `${swarmSplitWidth}px` }}
                >
                  <SwarmTileGrid
                    run={latestSwarmRun}
                    posts={swarmBoardPosts}
                    worktreeItems={worktreeItems}
                    worktreeLoading={worktreeLoading}
                    liveTextByAgent={swarmLiveText}
                    liveReasoningByAgent={swarmLiveReasoning}
                    pulseAgentIds={swarmPulseAgents}
                    wsConnected={swarmWsConnected}
                    onClose={() => setSwarmLayout("single")}
                    onCancelAgent={handleCancelSwarmAgent}
                    onSteerAgent={handleSteerSwarmAgent}
                    onPostBoard={handlePostSwarmBoard}
                    onRefreshWorktrees={() => void fetchWorktrees(latestSwarmRun.id)}
                    onMergeWorktree={handleMergeWorktree}
                    onDiscardWorktree={handleDiscardWorktree}
                    onOpenWorktreeDiff={(_wtSub, filePath) => void openWorkspaceDiff(filePath, false)}
                  />
                </div>
              </>
            ) : (
              chatLayout !== "single" &&
              secondaryPaneIds.map((pid, idx) => (
                <SecondaryChatPane
                  key={`${pid}:${idx}`}
                  convId={pid}
                  conversations={conversations}
                  snapshot={snapshot}
                  focused={focusedPaneIdx === idx + 1}
                  onFocus={() => setFocusedPaneIdx(idx + 1)}
                  onChangeConv={(nextId) =>
                    setSecondaryPaneIds((prev) =>
                      prev.map((oldId, i) => (i === idx ? nextId : oldId))
                    )
                  }
                  onConvUpdated={(updated) =>
                    setConversations((prev) =>
                      prev.map((c) => (c.id === updated.id ? updated : c))
                    )
                  }
                  onClose={() => {
                    const remaining = secondaryPaneIds.filter((_, i) => i !== idx);
                    setSecondaryPaneIds(remaining);
                    if (remaining.length === 0) {
                      setChatLayout("single");
                      setFocusedPaneIdx(0);
                    }
                  }}
                  onError={onError}
                />
              ))
            )}
          </div>
        )}

        <AgentStepsBar steps={activeConv?.steps ?? []} />

        <ChatComposer
          formRef={formRef}
          textareaRef={textareaRef}
          fileInputRef={fileInputRef}
          composerId={composerId}
          selectedModelCapabilities={selectedModelCaps}
          dragActive={dragActive}
          setDragActive={setDragActive}
          attachedImages={attachedImages}
          setAttachedImages={setAttachedImages}
          attachedMentions={attachedMentions}
          setAttachedMentions={setAttachedMentions}
          availableSkills={skills}
          artifacts={convArtifacts}
          swarmAgents={latestSwarmRun?.agents ?? []}
          workspaceNodeId={wsNodeId}
          workspaceSubpath={effectiveConfig.workspace_subpath}
          composerText={composerText}
          setComposerText={setComposerText}
          streaming={streaming}
          agentStatus={agentStatus}
          effectiveConfig={effectiveConfig}
          updateConfig={updateConfig}
          effectiveSkillCount={effectiveSkillIds.length}
          effectiveMcpCount={effectiveMcpIds.length}
          activeExternalMcps={activeExternalMcps}
          sampling={sampling}
          setSampling={setSampling}
          gamingMode={Boolean(snapshot?.control.gaming_mode)}
          compactNotice={compactNotice}
          contextStats={contextStats}
          handleSubmit={handleSubmit}
          handleFiles={handleFiles}
          handleComposerKeyDown={handleComposerKeyDown}
          handlePaste={handlePaste}
          openContextDialog={openContextDialog}
          stopGeneration={stopGeneration}
        />
      </section>

      {rightPaneOpen && (
        <>
          <div
            className="chat-splitter"
            role="separator"
            tabIndex={0}
            aria-orientation="vertical"
            aria-label="Resize inspector pane"
            aria-valuemin={280}
            aria-valuenow={paneWidth}
            title="Drag to resize • Double-click to reset width"
            onPointerDown={startPaneResize}
            onDoubleClick={() => setPaneWidth(470)}
            onKeyDown={(e) => {
              if (e.key === "ArrowLeft") {
                e.preventDefault();
                setPaneWidth((w) => clampPaneWidth(w + 24));
              } else if (e.key === "ArrowRight") {
                e.preventDefault();
                setPaneWidth((w) => clampPaneWidth(w - 24));
              }
            }}
          />
          {artifactPaneOpen && activeId ? (
            <ArtifactPane
              convId={activeId}
              artifacts={convArtifacts}
              selectedId={selectedArtifactId}
              markdownComponents={markdownComponents}
              onSelectId={setSelectedArtifactId}
              onUpdateArtifact={async (artId, content) => {
                const res = await fetch(
                  `/api/chat/conversations/${encodeURIComponent(activeId)}/artifacts/${encodeURIComponent(artId)}`,
                  {
                    method: "PATCH",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ content })
                  }
                );
                if (res.ok) {
                  const updated = (await res.json()) as ArtifactRecord;
                  setConvArtifacts((prev) =>
                    prev.map((a) => (a.id === updated.id ? updated : a))
                  );
                }
              }}
              onDeleteArtifact={async (artId) => {
                const res = await fetch(
                  `/api/chat/conversations/${encodeURIComponent(activeId)}/artifacts/${encodeURIComponent(artId)}`,
                  { method: "DELETE" }
                );
                if (res.ok) {
                  setConvArtifacts((prev) => prev.filter((a) => a.id !== artId));
                  if (selectedArtifactId === artId) setSelectedArtifactId(null);
                }
              }}
              onApproveAndExecute={async (artId) => {
                const res = await fetch(
                  `/api/chat/conversations/${encodeURIComponent(activeId)}/artifacts/${encodeURIComponent(artId)}/approve`,
                  {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ execute: true })
                  }
                );
                if (res.ok) {
                  const data = (await res.json()) as {
                    artifact?: ArtifactRecord;
                    conversation?: ConversationSummary | null;
                  };
                  if (data.artifact) {
                    setConvArtifacts((prev) =>
                      prev.map((a) => (a.id === data.artifact!.id ? data.artifact! : a))
                    );
                  }
                  if (data.conversation) {
                    setConversations((prev) =>
                      prev.map((c) => (c.id === data.conversation!.id ? data.conversation! : c))
                    );
                  }
                  void sendPrompt("Plan approved. Proceed with implementation.", []);
                }
              }}
              onRequestChanges={async (artId, comment) => {
                const res = await fetch(
                  `/api/chat/conversations/${encodeURIComponent(activeId)}/artifacts/${encodeURIComponent(artId)}/comment`,
                  {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ comment })
                  }
                );
                if (res.ok) {
                  const data = (await res.json()) as { prompt?: string };
                  if (data.prompt) {
                    void sendPrompt(data.prompt, []);
                  }
                }
              }}
              onClose={() => setArtifactPaneOpen(false)}
            />
          ) : inspectedSwarm ? (
            <SwarmInspectorPane
              runs={swarmRuns}
              selectedRunId={inspectedSwarm.runId}
              selectedAgentId={inspectedSwarm.agentId}
              workerMessages={swarmWorkerMsgs}
              liveStreamText={
                inspectedSwarm.agentId ? (swarmLiveText[inspectedSwarm.agentId] ?? "") : ""
              }
              liveReasoningText={
                inspectedSwarm.agentId ? (swarmLiveReasoning[inspectedSwarm.agentId] ?? "") : ""
              }
              onSelectAgent={(rid, aid) => setInspectedSwarm({ runId: rid, agentId: aid })}
              onCancelAgent={handleCancelSwarmAgent}
              onClose={() => setInspectedSwarm(null)}
            />
          ) : workspaceInspect ? (
            <WorkspaceViewerPane
              target={workspaceInspect}
              onAttachPath={attachWorkspacePath}
              onToggleDiffStaged={(p, nextStaged) => void openWorkspaceDiff(p, nextStaged)}
              onClose={() => setWorkspaceInspect(null)}
            />
          ) : (
            inspectedArtifact && (
              <ArtifactSplitPane
                artifact={inspectedArtifact}
                onClose={() => setInspectedArtifact(null)}
              />
            )
          )}
        </>
      )}

      <ContextMemoryDialog
        dialogRef={settingsDialogRef}
        effectiveConfig={effectiveConfig}
        streaming={streaming}
        updateConfig={updateConfig}
        activeConv={activeConv}
        compacting={compacting}
        messagesCount={messages.length}
        compactNow={compactNow}
        contextStats={contextStats}
        saveContextSettings={saveContextSettings}
        settingsPrompt={settingsPrompt}
        setSettingsPrompt={setSettingsPrompt}
        contextScopeTarget={contextScopeTarget}
        selectScopeTarget={selectScopeTarget}
        activeWorkspaceKey={activeWorkspaceKey}
        execNode={effectiveConfig.exec_node || snapshot?.nodes.find((n) => n.online)?.node_id || ""}
        workspaceSubpath={effectiveConfig.workspace_subpath}
        skills={skills}
        scopedConfig={scopedConfig}
        settingsSkills={settingsSkills}
        setSettingsSkills={setSettingsSkills}
        mcps={mcps}
        settingsMcps={settingsMcps}
        setSettingsMcps={setSettingsMcps}
        toggleSelection={toggleSelection}
        onMemoryModeChange={async (mode) => {
          if (!activeConv) return;
          const res = await fetch(`/api/chat/conversations/${activeConv.id}`, {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ memory_mode: mode })
          });
          if (res.ok) {
            const updated = (await res.json()) as ConversationSummary;
            setConversations((prev) => prev.map((c) => (c.id === updated.id ? updated : c)));
          }
        }}
      />

      <WorkspaceBrowserDialog
        dialogRef={wsDialogRef}
        wsTitleId={wsTitleId}
        workspaceId={workspaceId}
        nodes={snapshot?.nodes ?? []}
        wsBrowseNode={wsBrowseNode}
        setWsBrowseNode={setWsBrowseNode}
        fetchWorkspaceDirs={fetchWorkspaceDirs}
        workspaceSubpath={effectiveConfig.workspace_subpath}
        onWorkspaceSubpathChange={(val) => {
          if (activeConv) {
            setConversations((prev) =>
              prev.map((c) => (c.id === activeConv.id ? { ...c, workspace_subpath: val } : c))
            );
          } else {
            setDraftConfig((prev) => ({ ...prev, workspace_subpath: val }));
          }
        }}
        onWorkspaceSubpathBlur={(val) => {
          if (activeConv) {
            void patchConversation(activeConv.id, { workspace_subpath: val });
          }
        }}
        wsListing={wsListing}
        wsError={wsError}
        wsLoading={wsLoading}
        onApplyWorkspace={(nodeId, subpath) =>
          updateConfig({ exec_node: nodeId, workspace_subpath: subpath })
        }
      />
      <SecondOpinionDialog
        open={secondOpinionOpen}
        onClose={() => setSecondOpinionOpen(false)}
        initialPrompt={composerText}
        execNode={effectiveConfig.exec_node}
        workspaceSubpath={effectiveConfig.workspace_subpath}
      />
    </div>
  );
}
