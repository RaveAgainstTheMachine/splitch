import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AgentStepsBar } from "../AgentStepsBar";
import { DEFAULT_SAMPLING } from "../ChatComposer";
import { ChatToolbar, type ChatToolbarProps } from "../ChatToolbar";
import { RulesGuardPopover } from "../RulesGuardPopover";
import { DEFAULT_DRAFT, inferRolePresetId, parseSseChunk, ROLE_PRESETS } from "../chatHelpers";
import { useChatStream } from "../../../hooks/useChatStream";
import { useSwarmSession } from "../../../hooks/useSwarmSession";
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
