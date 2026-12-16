import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ErrorBanner, humanizeErrorMessage } from "../ErrorBanner";

(globalThis as Record<string, unknown>).IS_REACT_ACT_ENVIRONMENT = true;

let container: HTMLDivElement | null = null;
let root: Root | null = null;

afterEach(() => {
  if (root) {
    act(() => root!.unmount());
    root = null;
  }
  if (container) {
    container.remove();
    container = null;
  }
});

describe("humanizeErrorMessage", () => {
  it("humanizes upstream mmproj HTTP 500 JSON into summary + hint + raw", () => {
    const raw =
      'Upstream HTTP 500: {"error":{"code":500,"message":"Image input is not supported - hint: you may need to provide the mmproj","type":"server_error"}}';
    const res = humanizeErrorMessage(raw);
    expect(res.summary).toBe("This model cannot process images.");
    expect(res.hint).toContain("mmproj");
    expect(res.raw).toBe(raw);
  });

  it("humanizes VRAM OOM, network, and auth errors", () => {
    expect(humanizeErrorMessage("CUDA_ERROR_OUT_OF_MEMORY allocating 14GB").summary).toContain(
      "GPU memory"
    );
    expect(humanizeErrorMessage("Failed to fetch /api/status: ECONNREFUSED").summary).toContain(
      "Could not reach"
    );
    expect(humanizeErrorMessage("HTTP 401 Unauthorized").summary).toContain("Authentication");
  });

  it("returns plain message without raw duplication when already simple", () => {
    const res = humanizeErrorMessage("Alias name already exists");
    expect(res.summary).toBe("Alias name already exists");
    expect(res.raw).toBeUndefined();
  });
});

describe("ErrorBanner", () => {
  it("renders summary, collapsible raw details, and invokes onDismiss", () => {
    const onDismiss = vi.fn();
    container = document.createElement("div");
    document.body.appendChild(container);
    root = createRoot(container);
    act(() => {
      root!.render(
        <ErrorBanner
          message='Upstream HTTP 500: {"error":{"message":"Image input is not supported (mmproj)"}}'
          onDismiss={onDismiss}
        />
      );
    });

    const alert = container.querySelector('[role="alert"]');
    expect(alert?.textContent).toContain("This model cannot process images.");
    expect(container.querySelector("details.banner__details code")?.textContent).toContain(
      "Upstream HTTP 500"
    );
    const dismissBtn = container.querySelector('button[aria-label="Dismiss error"]') as HTMLButtonElement;
    act(() => dismissBtn.click());
    expect(onDismiss).toHaveBeenCalledTimes(1);
  });
});
