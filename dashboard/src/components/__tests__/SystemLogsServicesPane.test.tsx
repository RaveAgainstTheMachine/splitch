import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";
import { SystemLogsServicesPane } from "../settings/SystemLogsServicesPane";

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

async function flush() {
  await act(async () => {
    await new Promise((r) => setTimeout(r, 0));
  });
}

describe("SystemLogsServicesPane", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    cleanupMount();
  });

  it("renders background services, loads redacted logs, switches target, and filters lines", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.startsWith("/api/system/services")) {
        return new Response(
          JSON.stringify({
            platform: "win32",
            manager: "task_scheduler",
            services: [
              {
                target: "agent",
                unit: "SplitchAgent",
                platform: "win32",
                installed: true,
                active: true,
                status_text: "Running"
              },
              {
                target: "llama",
                unit: "SplitchLlama",
                platform: "win32",
                installed: false,
                active: false,
                status_text: "not installed"
              }
            ]
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      if (url.includes("target=router")) {
        return new Response(
          JSON.stringify({
            target: "router",
            path: "router.log",
            exists: true,
            lines: ["router started on :8080", "auth header [REDACTED]"],
            total_lines: 2,
            redacted: true,
            source: "file"
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      return new Response(
        JSON.stringify({
          target: "agent",
          path: "agent.log",
          exists: true,
          lines: ["agent booted ok", "warning: gpu idle"],
          total_lines: 2,
          redacted: true,
          source: "file"
        }),
        { status: 200, headers: { "Content-Type": "application/json" } }
      );
    });

    container = document.createElement("div");
    document.body.appendChild(container);
    root = createRoot(container);

    await act(async () => {
      root!.render(<SystemLogsServicesPane />);
    });
    await flush();
    await flush();

    expect(container.textContent).toContain("SplitchAgent");
    expect(container.textContent).toContain("Windows Task Scheduler");
    expect(container.textContent).toContain("Secrets redacted");
    expect(container.textContent).toContain("agent booted ok");

    const filterInput = container.querySelector('input[aria-label="Filter log lines"]') as HTMLInputElement;
    expect(filterInput).toBeTruthy();
    const nativeSetter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!;
    await act(async () => {
      nativeSetter.call(filterInput, "warning");
      filterInput.dispatchEvent(new Event("input", { bubbles: true }));
    });
    const viewport = container.querySelector(".sysops-log-viewport")!;
    expect(viewport.textContent).toContain("warning: gpu idle");
    expect(viewport.textContent).not.toContain("agent booted ok");

    const routerBtn = Array.from(container.querySelectorAll("button")).find(
      (b) => b.textContent?.trim() === "Router"
    )!;
    await act(async () => {
      nativeSetter.call(filterInput, "");
      filterInput.dispatchEvent(new Event("input", { bubbles: true }));
      routerBtn.click();
    });
    await flush();
    await flush();
    expect(container.querySelector(".sysops-log-viewport")!.textContent).toContain(
      "router started on :8080"
    );
  });
});
