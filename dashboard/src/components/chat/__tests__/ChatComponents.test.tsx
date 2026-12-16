import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AgentStepsBar } from "../AgentStepsBar";
import { DEFAULT_SAMPLING } from "../ChatComposer";
import { ChatToolbar, type ChatToolbarProps } from "../ChatToolbar";
import { RulesGuardPopover } from "../RulesGuardPopover";
import { DEFAULT_DRAFT, inferRolePresetId, parseSseChunk, ROLE_PRESETS } from "../chatHelpers";
import { useChatStream } from "../../../hooks/useChatStream";
import { useConversations } from "../../../hooks/useConversations";
import { useSwarmSession } from "../../../hooks/useSwarmSession";
import { useWorkspaceDrawer } from "../../../hooks/useWorkspaceDrawer";
import { classifyClientMcpEgress } from "../../../utils/mcp";
import type { ConversationSummary, DashboardSnapshot } from "../../../types";

(globalThis as Record<string, unknown>).IS_REACT_ACT_ENVIRONMENT = true;

let container: HTMLDivElement | null = null;
let root: Root | null = null;

function cleanupMount() {
  if (root) {
    act(() => {
      root!.unmount();
    });
    root = null;
  }
  if (container) {
    container.remove();
    container = null;
  }
}

function mount(node: React.ReactNode): HTMLDivElement {
  cleanupMount();
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
  act(() => {
    root!.render(node);
  });
  return container;
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  cleanupMount();
});

describe("AgentStepsBar", () => {
  it("auto-expands when an in_progress step exists and toggles on click", () => {
    const el = mount(
      <AgentStepsBar
        steps={[
          { title: "Inspect DB", status: "done" },
          { title: "Verify UI", status: "in_progress" },
          { title: "Tag release", status: "pending" }
        ]}
      />
    );
    const toggle = el.querySelector(".agent-steps__toggle") as HTMLButtonElement;
    expect(toggle.getAttribute("aria-expanded")).toBe("true");
    expect(el.querySelector(".agent-steps__row--done")?.textContent).toContain("Inspect DB");
    expect(el.querySelector(".agent-steps__row--active")?.textContent).toContain("Verify UI");
    expect(el.querySelector(".agent-steps__dots")).not.toBeNull();

    act(() => {
      toggle.click();
    });
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    expect(el.querySelector(".agent-steps__list")).toBeNull();
  });

  it("stays collapsed by default when all steps are done", () => {
    const el = mount(<AgentStepsBar steps={[{ title: "Ship it", status: "done" }]} />);
    const toggle = el.querySelector(".agent-steps__toggle") as HTMLButtonElement;
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    expect(el.querySelector(".agent-steps__list")).toBeNull();
  });
});

describe("RulesGuardPopover", () => {
  it("displays rule count, hashes, and runtime guardrails on open", () => {
    const onRefresh = vi.fn();
    const el = mount(
      <RulesGuardPopover
        onRefresh={onRefresh}
        audit={{
          sources: [
            {
              id: "global_rules",
              label: "Global User Rules",
              scope: "global",
              tokens: 12,
              sha256_short: "a1b2c3d4",
              preview: "Always run preflight."
            }
          ],
          guardrails: [
            {
              id: "workspace_sandbox",
              label: "Workspace Sandbox",
              enforced: true,
              detail: "bwrap"
            }
          ],
          total_rule_tokens: 12,
          blocked_count: 0,
          verified_edits: 0,
          checked_at: 1000
        }}
      />
    );
    const btn = el.querySelector(".rules-guard-btn") as HTMLButtonElement;
    expect(btn.textContent).toContain("Rules (1)");

    act(() => {
      btn.click();
    });
    expect(onRefresh).toHaveBeenCalledTimes(1);
    const pop = el.querySelector(".rules-guard-popover");
    expect(pop?.textContent).toContain("Global User Rules");
    expect(pop?.textContent).toContain("#a1b2c3d4");
    expect(pop?.textContent).toContain("Workspace Sandbox");
  });
});

describe("chatHelpers", () => {
  it("matches ROLE_PRESETS by exact systemPrompt and parses SSE chunks", () => {
    const reviewer = ROLE_PRESETS.find((r) => r.id === "reviewer")!;
    expect(inferRolePresetId(reviewer.systemPrompt)).toBe("reviewer");
    expect(inferRolePresetId("custom prompt")).toBe("custom");
    expect(inferRolePresetId("")).toBe("default");

    const parsed = parseSseChunk('event: token\ndata: {"delta":"hi"}\n\n');
    expect(parsed).toEqual({ event: "token", data: { delta: "hi" } });
  });
});

function makeToolbarProps(overrides: Partial<ChatToolbarProps> = {}): ChatToolbarProps {
  const activeConv: ConversationSummary = {
    id: "conv-1",
    title: "Test Chat",
    model: "auto",
    exec_node: "",
    workspace_subpath: "",
    tools_enabled: true,
    web_search_enabled: false,
    swarm_enabled: false,
    auto_approve: false,
    auto_compact: true,
    pinned: false,
    compacted_summary: "",
    compacted_through_ts: 0,
    enabled_skills: [],
    enabled_mcps: [],
    system_prompt: "",
    deleted_at: null,
    created_at: 1000,
    updated_at: 1000
  };
  const snapshot: DashboardSnapshot = {
    version: "0.40.2",
    uptime_s: 60,
    control: { gaming_mode: false, force_node: "" },
    nodes: [
      {
        node_id: "node-gpu-1",
        display_name: "Primary GPU",
        role: "gpu",
        yield_on_gaming: false,
        agent_url: "http://127.0.0.1:9001",
        engine_url: "http://127.0.0.1:8001",
        online: true,
        latency_ms: 4,
        in_flight: 0,
        busy_reason: null,
        telemetry: {
          node_id: "node-gpu-1",
          role: "gpu",
          platform: "linux",
          timestamp: 1000,
          online: true,
          cpu_percent: 10,
          ram_total_mb: 65536,
          ram_used_mb: 8192,
          ram_available_mb: 57344,
          gpu_name: "Test GPU",
          vram_total_mb: 24576,
          vram_used_mb: 4096,
          vram_free_mb: 20480,
          gpu_util_percent: 12,
          gpu_temp_c: 45,
          gpu_processes: [],
          non_llm_vram_mb: 0,
          storage_path: "/models",
          storage_mounted: true,
          storage_total_gb: 1000,
          storage_free_gb: 500,
          engine: "llama-server",
          engine_healthy: true,
          engine_url: "http://127.0.0.1:8001",
          context_length: 8192,
          tools_enabled: true,
          workspace_root: "/workspace",
          models: []
        }
      }
    ],
    aliases: [],
    traces: []
  };
  return {
    sidebarCollapsed: false,
    onToggleSidebar: vi.fn(),
    modelSelectId: "toolbar-model-select",
    execNodeId: "toolbar-node-select",
    effectiveConfig: { ...DEFAULT_DRAFT },
    streaming: false,
    modelOptions: [
      { value: "auto", label: "Auto Router" },
      { value: "qwen-coder", label: "Qwen Coder" }
    ],
    snapshot,
    updateConfig: vi.fn(),
    openWorkspaceBrowser: vi.fn(),
    chatLayout: "single",
    onSetChatLayoutMode: vi.fn(),
    onCompareModels: vi.fn(),
    broadcastMode: false,
    onToggleBroadcastMode: vi.fn(),
    swarmRuns: [],
    latestSwarmRun: null,
    swarmLayout: "single",
    onSetSwarmLayout: vi.fn(),
    onInspectSwarmAgent: vi.fn(),
    convArtifacts: [],
    artifactPaneOpen: false,
    onToggleArtifactPane: vi.fn(),
    inspectedArtifact: null,
    lastArtifact: null,
    onOpenArtifactInPane: vi.fn(),
    rulesAudit: null,
    onRefreshRulesAudit: vi.fn(),
    toolbarMenuOpen: false,
    onToggleToolbarMenu: vi.fn(),
    onCloseToolbarMenu: vi.fn(),
    activeConv,
    hasMessages: true,
    onExportMarkdown: vi.fn(),
    ...overrides
  };
}

describe("ChatToolbar", () => {
  it("renders model and node selectors and dispatches config updates on change", () => {
    const updateConfig = vi.fn();
    const el = mount(<ChatToolbar {...makeToolbarProps({ updateConfig })} />);

    const modelSelect = el.querySelector("#toolbar-model-select") as HTMLSelectElement;
    const nodeSelect = el.querySelector("#toolbar-node-select") as HTMLSelectElement;
    expect(modelSelect).not.toBeNull();
    expect(nodeSelect).not.toBeNull();
    expect(Array.from(modelSelect.options).map((o) => o.value)).toEqual(["auto", "qwen-coder"]);
    expect(Array.from(nodeSelect.options).map((o) => o.textContent)).toEqual([
      "Auto Node",
      "Primary GPU (24GB)"
    ]);

    const setSelectValue = Object.getOwnPropertyDescriptor(
      HTMLSelectElement.prototype,
      "value"
    )?.set;
    act(() => {
      setSelectValue?.call(modelSelect, "qwen-coder");
      modelSelect.dispatchEvent(new Event("change", { bubbles: true }));
    });
    expect(updateConfig).toHaveBeenCalledWith({ model: "qwen-coder" });

    act(() => {
      setSelectValue?.call(nodeSelect, "node-gpu-1");
      nodeSelect.dispatchEvent(new Event("change", { bubbles: true }));
    });
    expect(updateConfig).toHaveBeenCalledWith({ exec_node: "node-gpu-1" });
  });

  it("toggles Controls popover and triggers Export Markdown + close callbacks", () => {
    const onToggleToolbarMenu = vi.fn();
    const onExportMarkdown = vi.fn();
    const onCloseToolbarMenu = vi.fn();

    const closedEl = mount(
      <ChatToolbar
        {...makeToolbarProps({
          toolbarMenuOpen: false,
          onToggleToolbarMenu,
          onExportMarkdown,
          onCloseToolbarMenu
        })}
      />
    );
    const controlsBtn = closedEl.querySelector(
      'button[aria-label="Chat controls"]'
    ) as HTMLButtonElement;
    expect(controlsBtn.getAttribute("aria-expanded")).toBe("false");
    expect(closedEl.querySelector(".chat-toolbar__popover")).toBeNull();

    act(() => {
      controlsBtn.click();
    });
    expect(onToggleToolbarMenu).toHaveBeenCalledTimes(1);

    const openEl = mount(
      <ChatToolbar
        {...makeToolbarProps({
          toolbarMenuOpen: true,
          onToggleToolbarMenu,
          onExportMarkdown,
          onCloseToolbarMenu
        })}
      />
    );
    const openControlsBtn = openEl.querySelector(
      'button[aria-label="Chat controls"]'
    ) as HTMLButtonElement;
    expect(openControlsBtn.getAttribute("aria-expanded")).toBe("true");
    const popover = openEl.querySelector(".chat-toolbar__popover");
    expect(popover).not.toBeNull();
    const exportBtn = Array.from(popover!.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Export Markdown")
    ) as HTMLButtonElement;
    expect(exportBtn).toBeDefined();

    act(() => {
      exportBtn.click();
    });
    expect(onExportMarkdown).toHaveBeenCalledTimes(1);
    expect(onCloseToolbarMenu).toHaveBeenCalledTimes(1);
  });

  it("opens Layout popover and dispatches layout mode and Compare callbacks", () => {
    const onSetChatLayoutMode = vi.fn();
    const onCompareModels = vi.fn();
    const el = mount(
      <ChatToolbar
        {...makeToolbarProps({
          chatLayout: "single",
          onSetChatLayoutMode,
          onCompareModels
        })}
      />
    );

    const layoutBtn = el.querySelector('button[aria-label="Chat layout"]') as HTMLButtonElement;
    expect(layoutBtn).not.toBeNull();
    expect(layoutBtn.getAttribute("aria-expanded")).toBe("false");
    expect(el.querySelector('[aria-label="Chat layout menu"]')).toBeNull();

    act(() => layoutBtn.click());
    expect(layoutBtn.getAttribute("aria-expanded")).toBe("true");
    const menu = el.querySelector('[aria-label="Chat layout menu"]')!;
    expect(menu).not.toBeNull();

    const splitItem = Array.from(menu.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Split")
    ) as HTMLButtonElement;
    act(() => splitItem.click());
    expect(onSetChatLayoutMode).toHaveBeenCalledWith("split");

    act(() => layoutBtn.click());
    const compareItem = Array.from(
      el.querySelector('[aria-label="Chat layout menu"]')!.querySelectorAll("button")
    ).find((b) => b.textContent?.includes("Compare")) as HTMLButtonElement;
    act(() => compareItem.click());
    expect(onCompareModels).toHaveBeenCalledTimes(1);
  });
});

describe("useChatStream", () => {
  it("exposes clean initial state and handles /plan slash command without network fetch", async () => {
    const fetchSpy = vi.fn();
    vi.stubGlobal("fetch", fetchSpy);

    const updateConfig = vi.fn();
    const setCompactNotice = vi.fn();
    let latestHook: ReturnType<typeof useChatStream> | null = null;

    function Harness() {
      latestHook = useChatStream({
        activeId: "conv-1",
        skills: [],
        effectiveConfig: { ...DEFAULT_DRAFT },
        sampling: DEFAULT_SAMPLING,
        completionNotifications: false,
        inspectedSwarm: null,
        onError: vi.fn(),
        updateConfig,
        compactNow: vi.fn(async () => {}),
        createConversation: vi.fn(async () => null),
        loadMessages: vi.fn(async () => {}),
        loadSwarmRuns: vi.fn(async () => {}),
        loadSwarmWorkerMessages: vi.fn(async () => {}),
        loadConversations: vi.fn(async () => {}),
        setMessages: vi.fn(),
        setConversations: vi.fn(),
        setCompacting: vi.fn(),
        setCompactNotice,
        setConvArtifacts: vi.fn(),
        setSelectedArtifactId: vi.fn(),
        setArtifactPaneOpen: vi.fn(),
        setRulesAudit: vi.fn(),
        setSwarmRuns: vi.fn(),
        setSwarmLiveText: vi.fn(),
        setSwarmLiveReasoning: vi.fn()
      });
      return null;
    }

    mount(<Harness />);
    expect(latestHook).not.toBeNull();
    expect(latestHook!.streaming).toBe(false);
    expect(latestHook!.agentStatus).toBeNull();
    expect(latestHook!.streamingDraft).toBeNull();
    expect(latestHook!.streamingTools).toEqual([]);
    expect(latestHook!.pendingApprovals).toEqual({});

    await act(async () => {
      await latestHook!.sendPrompt("/plan", []);
    });

    expect(updateConfig).toHaveBeenCalledWith({ agent_mode: "plan" });
    expect(setCompactNotice).toHaveBeenCalledWith("Switched to Plan Mode (read-only)");
    expect(fetchSpy).not.toHaveBeenCalled();
  });
});

describe("classifyClientMcpEgress", () => {
  it("distinguishes local HTTP/SSE, remote MCP, and external API stdio servers", () => {
    expect(
      classifyClientMcpEgress({ transport: "http", url: "http://127.0.0.1:8080/mcp" })
    ).toEqual({ kind: "local", target: "127.0.0.1" });
    expect(
      classifyClientMcpEgress({ transport: "sse", url: "http://localhost:3000/sse" })
    ).toEqual({ kind: "local", target: "localhost" });
    expect(
      classifyClientMcpEgress({ transport: "http", url: "https://mcp.example.com/sse" })
    ).toEqual({ kind: "remote_mcp", target: "mcp.example.com" });
    expect(classifyClientMcpEgress({ transport: "sse", url: "" })).toEqual({
      kind: "remote_mcp",
      target: "remote HTTP/SSE endpoint"
    });

    expect(
      classifyClientMcpEgress({
        transport: "stdio",
        command: "uvx",
        args: ["mcp-server-filesystem", "/tmp"],
        envKeys: ["WORKSPACE_ROOT"]
      })
    ).toEqual({ kind: "local", target: null });
    expect(
      classifyClientMcpEgress({
        transport: "stdio",
        command: "npx",
        args: ["-y", "@upstash/context7-mcp"]
      })
    ).toEqual({ kind: "external_api", target: "context7" });
    expect(
      classifyClientMcpEgress({
        transport: "stdio",
        command: "python",
        args: ["srv.py"],
        envKeys: ["TAVILY_API_KEY"]
      })
    ).toEqual({ kind: "external_api", target: "TAVILY_API_KEY" });
  });
});

describe("useSwarmSession", () => {
  it("exposes expected initial state when activeId is null", () => {
    const fetchSpy = vi.fn();
    vi.stubGlobal("fetch", fetchSpy);
    let latestHook: ReturnType<typeof useSwarmSession> | null = null;

    function Harness() {
      latestHook = useSwarmSession({
        activeId: null,
        onError: vi.fn()
      });
      return null;
    }

    mount(<Harness />);
    expect(latestHook).not.toBeNull();
    expect(latestHook!.swarmRuns).toEqual([]);
    expect(latestHook!.swarmLayout).toBe("single");
    expect(latestHook!.swarmWsConnected).toBe(false);
    expect(latestHook!.latestSwarmRun).toBeNull();
    expect(latestHook!.inspectedSwarm).toBeNull();
    expect(latestHook!.worktreeItems).toEqual([]);
    expect(fetchSpy).not.toHaveBeenCalled();
  });
});

function makeConversation(overrides: Partial<ConversationSummary> = {}): ConversationSummary {
  return {
    id: "conv-1",
    title: "Test Chat",
    model: "qwen-coder",
    exec_node: "node-gpu-1",
    workspace_subpath: "apps/demo",
    tools_enabled: true,
    web_search_enabled: false,
    swarm_enabled: false,
    auto_approve: false,
    auto_compact: true,
    pinned: false,
    compacted_summary: "",
    compacted_through_ts: 0,
    enabled_skills: ["skill-a"],
    enabled_mcps: ["mcp-a"],
    system_prompt: "Conv system prompt",
    deleted_at: null,
    created_at: 1000,
    updated_at: 1000,
    ...overrides
  };
}

describe("useConversations", () => {
  it("exposes expected initial state and falls back to draftConfig when activeConv is null", async () => {
    const draftConfig = {
      ...DEFAULT_DRAFT,
      model: "draft-model-1",
      exec_node: "node-draft",
      workspace_subpath: "sub/draft",
      tools_enabled: false,
      web_search_enabled: true,
      auto_approve: true,
      auto_compact: false,
      enabled_skills: ["sk-draft"],
      enabled_mcps: ["mcp-draft"],
      system_prompt: "Draft system prompt"
    };
    const createdFromDraft = makeConversation({
      id: "conv-created-1",
      model: draftConfig.model,
      exec_node: draftConfig.exec_node,
      workspace_subpath: draftConfig.workspace_subpath,
      tools_enabled: draftConfig.tools_enabled,
      web_search_enabled: draftConfig.web_search_enabled,
      auto_approve: draftConfig.auto_approve,
      auto_compact: draftConfig.auto_compact,
      enabled_skills: draftConfig.enabled_skills,
      enabled_mcps: draftConfig.enabled_mcps,
      system_prompt: draftConfig.system_prompt
    });

    const fetchSpy = vi.fn(async (_url: string, init?: RequestInit) => {
      const body = init?.body ? JSON.parse(String(init.body)) : {};
      return new Response(
        JSON.stringify({
          ...createdFromDraft,
          model: body.model ?? createdFromDraft.model
        }),
        { status: 200, headers: { "Content-Type": "application/json" } }
      );
    });
    vi.stubGlobal("fetch", fetchSpy);

    const streamingRef = { current: false };
    const clearStreamingRef = { current: vi.fn() };
    let latestHook: ReturnType<typeof useConversations> | null = null;

    function Harness() {
      latestHook = useConversations({
        draftConfig,
        streamingRef,
        onError: vi.fn(),
        onConfirm: vi.fn(),
        setMessages: vi.fn(),
        clearStreamingRef
      });
      return null;
    }

    mount(<Harness />);
    expect(latestHook).not.toBeNull();
    expect(latestHook!.conversations).toEqual([]);
    expect(latestHook!.activeId).toBeNull();
    expect(latestHook!.activeConv).toBeNull();
    expect(latestHook!.selectMode).toBe(false);
    expect(latestHook!.compactNotice).toBeNull();

    // effectiveConfig falls back to draftConfig when activeConv is null (verified via createConversation payload)
    await act(async () => {
      await latestHook!.createConversation();
    });
    expect(fetchSpy).toHaveBeenCalledTimes(1);
    const [url, init] = fetchSpy.mock.calls[0];
    expect(url).toBe("/api/chat/conversations");
    expect(init?.method).toBe("POST");
    const sentBody = JSON.parse(String(init?.body));
    expect(sentBody).toMatchObject({
      model: "draft-model-1",
      exec_node: "node-draft",
      workspace_subpath: "sub/draft",
      tools_enabled: false,
      web_search_enabled: true,
      auto_approve: true,
      auto_compact: false,
      enabled_skills: ["sk-draft"],
      enabled_mcps: ["mcp-draft"],
      system_prompt: "Draft system prompt"
    });
  });

  it("guards compactNow when activeConv is null or streamingRef.current is true", async () => {
    const fetchSpy = vi.fn(async (url: string) => {
      if (url.endsWith("/compact")) {
        return new Response(
          JSON.stringify({
            compacted: true,
            compacted_messages: 4,
            estimated_tokens_before: 1000,
            estimated_tokens_after: 300
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      return new Response("[]", { status: 200, headers: { "Content-Type": "application/json" } });
    });
    vi.stubGlobal("fetch", fetchSpy);

    const streamingRef = { current: false };
    const clearStreamingRef = { current: vi.fn() };
    let latestHook: ReturnType<typeof useConversations> | null = null;

    function Harness() {
      latestHook = useConversations({
        draftConfig: { ...DEFAULT_DRAFT },
        streamingRef,
        onError: vi.fn(),
        onConfirm: vi.fn(),
        setMessages: vi.fn(),
        clearStreamingRef
      });
      return null;
    }

    mount(<Harness />);

    // Guard 1: activeConv is null
    await act(async () => {
      await latestHook!.compactNow();
    });
    expect(fetchSpy).not.toHaveBeenCalled();

    // Activate a conversation
    const conv = makeConversation({ id: "conv-guard-1" });
    act(() => {
      latestHook!.setConversations([conv]);
      latestHook!.setActiveId(conv.id);
    });
    expect(latestHook!.activeConv?.id).toBe("conv-guard-1");

    // Guard 2: streamingRef.current is true
    streamingRef.current = true;
    await act(async () => {
      await latestHook!.compactNow();
    });
    expect(fetchSpy).not.toHaveBeenCalled();

    // Positive control: activeConv present and not streaming
    streamingRef.current = false;
    await act(async () => {
      await latestHook!.compactNow();
    });
    expect(fetchSpy).toHaveBeenCalledWith(
      "/api/chat/conversations/conv-guard-1/compact",
      expect.objectContaining({ method: "POST" })
    );
    expect(latestHook!.compactNotice).toContain("Compacted 4 messages");
  });
});

describe("useWorkspaceDrawer", () => {
  it("exposes clean initial state and treats openWorkspaceFile as no-op when wsNodeId is empty", async () => {
    const fetchSpy = vi.fn();
    vi.stubGlobal("fetch", fetchSpy);
    const onError = vi.fn();
    const onBeforeOpen = vi.fn();
    let latestHook: ReturnType<typeof useWorkspaceDrawer> | null = null;

    function Harness({ wsNodeId }: { wsNodeId: string }) {
      latestHook = useWorkspaceDrawer({
        wsNodeId,
        wsToolsEnabled: false,
        workspaceSubpath: "",
        streaming: false,
        onError,
        onBeforeOpen
      });
      return null;
    }

    mount(<Harness wsNodeId="" />);
    expect(latestHook).not.toBeNull();
    expect(latestHook!.workspaceInspect).toBeNull();
    expect(latestHook!.gitStatus).toBeNull();
    expect(latestHook!.gitLoading).toBe(false);
    expect(fetchSpy).not.toHaveBeenCalled();

    await act(async () => {
      await latestHook!.openWorkspaceFile("README.md");
    });
    expect(fetchSpy).not.toHaveBeenCalled();
    expect(onBeforeOpen).not.toHaveBeenCalled();
    expect(onError).not.toHaveBeenCalled();
    expect(latestHook!.workspaceInspect).toBeNull();

    // Positive control when wsNodeId is non-empty
    fetchSpy.mockResolvedValueOnce(
      new Response(
        JSON.stringify({ path: "README.md", content: "# Hello", truncated: false, size: 7 }),
        { status: 200, headers: { "Content-Type": "application/json" } }
      )
    );
    mount(<Harness wsNodeId="node-gpu-1" />);
    await act(async () => {
      await latestHook!.openWorkspaceFile("README.md");
    });
    expect(onBeforeOpen).toHaveBeenCalledTimes(1);
    expect(fetchSpy).toHaveBeenCalledWith(
      "/api/nodes/node-gpu-1/workspace/file?subpath=&path=README.md"
    );
    expect(latestHook!.workspaceInspect).toEqual({
      kind: "file",
      path: "README.md",
      data: { path: "README.md", content: "# Hello", truncated: false, size: 7 },
      loading: false
    });
  });
});

describe("CSS index cascade", () => {
  it("imports chat.css, chat-swarm.css, and chat-workspace.css in order in index.css", async () => {
    const fsMod = "node:fs";
    const pathMod = "node:path";
    const { readFileSync } = await import(/* @vite-ignore */ fsMod);
    const { resolve } = await import(/* @vite-ignore */ pathMod);
    const srcRoot = resolve("src");
    const indexCss = readFileSync(resolve(srcRoot, "index.css"), "utf8") as string;
    const chatSwarmCss = readFileSync(resolve(srcRoot, "styles/chat-swarm.css"), "utf8") as string;
    const chatWorkspaceCss = readFileSync(
      resolve(srcRoot, "styles/chat-workspace.css"),
      "utf8"
    ) as string;

    const imports = Array.from(indexCss.matchAll(/@import\s+"([^"]+)"\s*;/g)).map((m) => m[1]);
    const chatIdx = imports.indexOf("./styles/chat.css");
    const swarmIdx = imports.indexOf("./styles/chat-swarm.css");
    const workspaceIdx = imports.indexOf("./styles/chat-workspace.css");

    expect(chatIdx).toBeGreaterThanOrEqual(0);
    expect(swarmIdx).toBeGreaterThan(chatIdx);
    expect(workspaceIdx).toBeGreaterThan(swarmIdx);
    expect(chatSwarmCss).toContain(".swarm-card");
    expect(chatWorkspaceCss).toContain(".chat-splitter");
  });
});
