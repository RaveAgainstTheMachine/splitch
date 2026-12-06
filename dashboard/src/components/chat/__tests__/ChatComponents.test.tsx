import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AgentStepsBar } from "../AgentStepsBar";
import { RulesGuardPopover } from "../RulesGuardPopover";
import { inferRolePresetId, parseSseChunk, ROLE_PRESETS } from "../chatHelpers";

(globalThis as Record<string, unknown>).IS_REACT_ACT_ENVIRONMENT = true;

let container: HTMLDivElement | null = null;
let root: Root | null = null;

function mount(node: React.ReactNode): HTMLDivElement {
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
  act(() => {
    root!.render(node);
  });
  return container;
}

afterEach(() => {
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
