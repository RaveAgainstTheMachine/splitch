import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";
import { KeyboardShortcutsDialog } from "../KeyboardShortcutsDialog";
import { SchedulesTab } from "../SchedulesTab";
import { ChatMessageList } from "../chat/ChatMessageList";
import { createRef } from "react";
import type { NodeStatus } from "../../types";

(globalThis as Record<string, unknown>).IS_REACT_ACT_ENVIRONMENT = true;
if (typeof HTMLDialogElement !== "undefined") {
  if (!HTMLDialogElement.prototype.showModal) {
    HTMLDialogElement.prototype.showModal = function () {
      this.setAttribute("open", "");
    };
  }
  if (!HTMLDialogElement.prototype.close) {
    HTMLDialogElement.prototype.close = function (rv?: string) {
      if (rv !== undefined) this.returnValue = rv;
      this.removeAttribute("open");
    };
  }
}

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

async function flush() {
  await act(async () => {
    await new Promise((r) => setTimeout(r, 0));
  });
}

describe("SchedulesTab v0.80.0 UX", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    cleanupMount();
  });

  it("populates model datalist, applies 1-click starter template, and guards delete with ConfirmDialog", async () => {
    const fetchMock = vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url === "/api/schedules" && (!init || init.method === "GET")) {
        return new Response(
          JSON.stringify([
            {
              id: "sch-1",
              name: "Morning Digest",
              prompt: "Summarize overnight commits",
              model_or_alias: "auto",
              trigger_kind: "cron",
              trigger_spec: "0 8 * * *",
              timezone: "UTC",
              enabled: true,
              next_run_at: 1800000000,
              last_run_at: null,
              run_count: 0,
              max_runs: null,
              timeout_s: 120,
              misfire_policy: "skip",
              defer_during_gaming: true,
              idle_gpu_only: false,
              exec_node: "",
              workspace_subpath: "",
              capability_scope: "read_only",
              vault_enabled: false,
              notify_on_complete: false,
              notify_on_failure: true,
              owner: "local",
              created_at: 1790000000,
              updated_at: 1790000000
            }
          ]),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      return new Response(JSON.stringify({ ok: true }), {
        status: 200,
        headers: { "Content-Type": "application/json" }
      });
    });

    container = document.createElement("div");
    document.body.appendChild(container);
    root = createRoot(container);

    await act(async () => {
      root!.render(
        <SchedulesTab
          nodes={[]}
          aliases={[
            {
              alias: "fast",
              task_kind: "chat",
              primary_node: "local",
              primary_model: "qwen-4b",
              fallback_node: null,
              fallback_model: null,
              managed_by: "manual"
            }
          ]}
          onError={() => {}}
          onOpenConversation={() => {}}
        />
      );
    });
    await flush();

    // Open New Schedule form & click template
    const newBtn = container.querySelector('[data-testid="schedule-new-btn"]') as HTMLButtonElement;
    await act(async () => {
      newBtn.click();
    });
    const datalist = container.querySelector("#schedule-models-datalist");
    expect(datalist?.innerHTML).toContain("fast");

    const tplBtn = Array.from(container.querySelectorAll(".schedule-templates button")).find((b) =>
      b.textContent?.includes("Daily Health Digest")
    ) as HTMLButtonElement;
    expect(tplBtn).toBeTruthy();
    await act(async () => {
      tplBtn.click();
    });
    const nameInput = container.querySelector('input[placeholder="Morning Repo Digest"]') as HTMLInputElement;
    expect(nameInput.value).toBe("Daily Cluster Health Digest");

    // Delete must open ConfirmDialog (NOT call DELETE immediately)
    const delBtn = container.querySelector('button[aria-label="Delete schedule Morning Digest"]') as HTMLButtonElement;
    await act(async () => {
      delBtn.click();
    });
    const deleteCalls = fetchMock.mock.calls.filter((c) => c[1]?.method === "DELETE");
    expect(deleteCalls.length).toBe(0);
    expect(container.querySelector("dialog.confirm-dialog")).toBeTruthy();
  });
});

describe("KeyboardShortcutsDialog", () => {
  afterEach(cleanupMount);

  it("renders grouped shortcuts when open and nothing when closed", async () => {
    container = document.createElement("div");
    document.body.appendChild(container);
    root = createRoot(container);

    await act(async () => {
      root!.render(<KeyboardShortcutsDialog open={false} onClose={() => {}} />);
    });
    expect(container.querySelector("dialog")).toBeNull();

    // jsdom lacks HTMLDialogElement.prototype.showModal
    if (!HTMLDialogElement.prototype.showModal) {
      HTMLDialogElement.prototype.showModal = function () {
        this.setAttribute("open", "");
      };
    }
    await act(async () => {
      root!.render(<KeyboardShortcutsDialog open={true} onClose={() => {}} />);
    });
    expect(container.textContent).toContain("Keyboard Shortcuts");
    expect(container.textContent).toContain("Alt + 1");
    expect(container.textContent).toContain("Ctrl / Cmd + ,");
  });
});

describe("ChatMessageList empty-state quick actions", () => {
  afterEach(cleanupMount);

  const baseProps = () => ({
    activeId: "c1",
    activeConv: null,
    visibleMessages: [],
    messages: [],
    streaming: false,
    copiedMsgId: null,
    toolResultsByCallId: {},
    pendingApprovals: {},
    inspectedArtifact: null,
    markdownComponents: {},
    threadRef: createRef<HTMLDivElement>(),
    latestMsgRef: createRef<HTMLElement>(),
    bottomSentinelRef: createRef<HTMLDivElement>(),
    handleThreadScroll: () => {},
    jumpToBottom: () => {},
    openArtifactInPane: () => {},
    resolveApproval: async () => {},
    editAndBranch: async () => {},
    copyMessage: async () => {},
    regenerateFromAssistant: async () => {},
    clearCompaction: async () => {}
  });

  it("shows Open Overview when 0 nodes are online", async () => {
    const onOpenOverviewTab = vi.fn();
    container = document.createElement("div");
    document.body.appendChild(container);
    root = createRoot(container);

    await act(async () => {
      root!.render(
        <ChatMessageList
          {...baseProps()}
          nodes={[]}
          onOpenOverviewTab={onOpenOverviewTab}
        />
      );
    });
    expect(container.textContent).toContain("No online nodes detected.");
    const btn = Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Open Overview")
    ) as HTMLButtonElement;
    expect(btn).toBeTruthy();
    await act(async () => {
      btn.click();
    });
    expect(onOpenOverviewTab).toHaveBeenCalledTimes(1);
  });

  it("shows Browse Models when nodes are online with 0 models", async () => {
    const onOpenModelsTab = vi.fn();
    container = document.createElement("div");
    document.body.appendChild(container);
    root = createRoot(container);
    const node = {
      node_id: "pc",
      display_name: "PC",
      online: true,
      telemetry: { models: [] }
    } as unknown as NodeStatus;

    await act(async () => {
      root!.render(
        <ChatMessageList
          {...baseProps()}
          nodes={[node]}
          onOpenModelsTab={onOpenModelsTab}
        />
      );
    });
    expect(container.textContent).toContain("No models available on online nodes.");
    const btn = Array.from(container.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Browse Models")
    ) as HTMLButtonElement;
    expect(btn).toBeTruthy();
    await act(async () => {
      btn.click();
    });
    expect(onOpenModelsTab).toHaveBeenCalledTimes(1);
  });

  it("shows 3 starter prompt chips when models are ready", async () => {
    const onQuickPrompt = vi.fn();
    container = document.createElement("div");
    document.body.appendChild(container);
    root = createRoot(container);
    const node = {
      node_id: "pc",
      display_name: "PC",
      online: true,
      telemetry: { models: [{ id: "qwen.gguf" }] }
    } as unknown as NodeStatus;

    await act(async () => {
      root!.render(
        <ChatMessageList
          {...baseProps()}
          nodes={[node]}
          onQuickPrompt={onQuickPrompt}
        />
      );
    });
    const chips = container.querySelectorAll(".chat-empty__chip");
    expect(chips.length).toBe(3);
    await act(async () => {
      (chips[0] as HTMLButtonElement).click();
    });
    expect(onQuickPrompt).toHaveBeenCalledTimes(1);
    expect(onQuickPrompt.mock.calls[0][0]).toContain("Summarize cluster health");
  });
});
