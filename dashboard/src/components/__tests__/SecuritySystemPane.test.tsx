import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";
import { SecuritySystemPane } from "../settings/SecuritySystemPane";
import type { EngineStatus, RuntimeSettings, UpdateStatus } from "../../types";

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

afterEach(() => {
  vi.restoreAllMocks();
  cleanupMount();
});

function makeSettings(): RuntimeSettings {
  return {
    non_llm_vram_threshold_mb: 4096,
    min_vram_free_mb: 4096,
    max_external_gpu_util_percent: 90,
    yield_cooldown_s: 60,
    auto_evict_on_yield: true,
    poll_interval_s: 3,
    auto_heavy_char_threshold: 12000,
    max_traces: 120,
    public_url: "",
    searxng_url: "",
    web_search_provider: "auto",
    brave_api_key_set: false,
    tavily_api_key_set: false,
    hf_token_set: false,
    auth_enabled: true,
    agent_token_enabled: true,
    tls_enabled: true,
    hsts_enabled: true,
    trusted_proxies: "127.0.0.1,::1",
    allowed_origins: [],
    login_max_attempts: 10,
    login_window_s: 60,
    remote_provision_enabled: false,
    approval_policy: "ask",
    shell_allowlist: [],
    shell_denylist: [],
    max_agent_steps: 8,
    max_parallel_agents: 2,
    auto_compact_threshold: 0.8,
    thinking_display: "collapsed",
    completion_notifications: false,
    memory_auto_extract: true,
    memory_extract_model: "fast",
    memory_max_recall_tokens: 800
  };
}

function makeUpdateStatus(): UpdateStatus {
  return {
    version: "0.62.0",
    app_dir: "/opt/splitch",
    install_mode: "managed",
    is_git_repo: true,
    branch: "main",
    local_sha: "aaaa111",
    remote_sha: "bbbb222",
    remote_version: "0.63.0",
    dirty: false,
    behind_count: 2,
    ahead_count: 0,
    update_available: true,
    recent_remote_commits: [
      "bbbb222 feat: add runtime manifest",
      "cccc333 fix: self-reexec tray on update"
    ],
    error: null
  };
}

function makeEngineStatus(): EngineStatus {
  return {
    platform: "Darwin",
    arch: "arm64",
    recommended_backend: "metal",
    cuda_version: null,
    installed: [],
    latest_llama_tag: "b5000",
    update_available: true,
    runtime_update_available: true,
    components: [
      {
        id: "llama.cpp",
        name: "llama.cpp",
        kind: "engine",
        current_version: "b4900",
        latest_version: "b5000",
        update_available: true,
        managed: true,
        release_url: "https://github.com/ggml-org/llama.cpp/releases/tag/b5000"
      },
      {
        id: "mlx-lm",
        name: "mlx-lm",
        kind: "engine",
        current_version: "0.24.0",
        latest_version: "0.24.0",
        update_available: false,
        managed: true,
        release_url: "https://pypi.org/project/mlx-lm/0.24.0/"
      },
      {
        id: "uv",
        name: "uv",
        kind: "runtime",
        current_version: "0.13.4",
        latest_version: "0.13.5",
        update_available: true,
        managed: true,
        release_url: "https://github.com/astral-sh/uv/releases/tag/0.13.5"
      },
      {
        id: "node",
        name: "Node.js",
        kind: "runtime",
        current_version: "22.14.0",
        latest_version: "22.14.0",
        update_available: false,
        managed: true,
        release_url: "https://nodejs.org/en/blog/release/v22.14.0"
      }
    ],
    error: null
  };
}

function mockFetchEndpoints() {
  const updateStatus = makeUpdateStatus();
  const engineStatus = makeEngineStatus();
  vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
    const jsonResp = (payload: unknown) =>
      new Response(JSON.stringify(payload), {
        status: 200,
        headers: { "Content-Type": "application/json" }
      });

    if (url.startsWith("/api/auth/status")) {
      return jsonResp({ auth_required: true, authenticated: true, key_source: "auto_generated" });
    }
    if (url.startsWith("/api/system/doctor")) {
      return jsonResp({
        ok: true,
        version: "0.62.0",
        platform: "Darwin",
        arch: "arm64",
        app_dir: "/opt/splitch",
        install_mode: "managed",
        data_root: "/tmp/splitch",
        checks: []
      });
    }
    if (url.startsWith("/api/system/engine")) {
      return jsonResp(engineStatus);
    }
    if (url.startsWith("/api/system/update-status")) {
      return jsonResp(updateStatus);
    }
    if (url.startsWith("/api/system/update-cluster/status")) {
      return jsonResp({ status: "idle", action: "update", nodes: [] });
    }
    if (url.startsWith("/api/desktop/config")) {
      return jsonResp({
        launch_mode: "app",
        auto_tray: true,
        autostart: false,
        desktop_icon: true
      });
    }
    return jsonResp({});
  });
}

async function mountPane(): Promise<HTMLDivElement> {
  mockFetchEndpoints();
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
  await act(async () => {
    root!.render(
      <SecuritySystemPane
        settings={makeSettings()}
        setSettings={vi.fn()}
        originsText=""
        setOriginsText={vi.fn()}
        saving={false}
        saveSettings={vi.fn(async () => {})}
        snapshot={null}
      />
    );
  });
  await act(async () => {
    await Promise.resolve();
  });
  return container;
}

describe("SecuritySystemPane v0.63.0 update UI", () => {
  it("hides recent_remote_commits by default and toggles via View changes (2) / Hide changes", async () => {
    const el = await mountPane();

    expect(el.querySelector("pre.provision-log")).toBeNull();
    expect(el.textContent).not.toContain("bbbb222 feat: add runtime manifest");

    const viewBtn = Array.from(el.querySelectorAll("button")).find(
      (b) => b.textContent?.trim() === "View changes (2)"
    ) as HTMLButtonElement | undefined;
    expect(viewBtn).toBeDefined();
    expect(viewBtn!.getAttribute("aria-expanded")).toBe("false");

    await act(async () => {
      viewBtn!.click();
    });

    const logPre = el.querySelector("pre.provision-log");
    expect(logPre).not.toBeNull();
    expect(logPre!.textContent).toContain("bbbb222 feat: add runtime manifest");
    expect(logPre!.textContent).toContain("cccc333 fix: self-reexec tray on update");

    const hideBtn = Array.from(el.querySelectorAll("button")).find(
      (b) => b.textContent?.trim() === "Hide changes"
    ) as HTMLButtonElement | undefined;
    expect(hideBtn).toBeDefined();
    expect(hideBtn!.getAttribute("aria-expanded")).toBe("true");

    await act(async () => {
      hideBtn!.click();
    });

    expect(el.querySelector("pre.provision-log")).toBeNull();
  });

  it("renders external Releases links and status pills for Splitch and all engine/runtime components", async () => {
    const el = await mountPane();

    const releaseLinks = Array.from(el.querySelectorAll("a")).filter((a) =>
      a.textContent?.includes("Releases")
    );
    const hrefMap = new Map(releaseLinks.map((a) => [a.getAttribute("href"), a]));

    const expectedUrls = [
      "https://github.com/RaveAgainstTheMachine/splitch/releases",
      "https://github.com/ggml-org/llama.cpp/releases/tag/b5000",
      "https://pypi.org/project/mlx-lm/0.24.0/",
      "https://github.com/astral-sh/uv/releases/tag/0.13.5",
      "https://nodejs.org/en/blog/release/v22.14.0"
    ];

    for (const url of expectedUrls) {
      const link = hrefMap.get(url);
      expect(link, `Missing Releases link for ${url}`).toBeDefined();
      expect(link!.getAttribute("target")).toBe("_blank");
      expect(link!.getAttribute("rel")).toBe("noopener noreferrer");
    }

    const rows = Array.from(el.querySelectorAll(".probe-row"));
    const findRow = (label: string) => rows.find((r) => r.textContent?.includes(label));

    const llamaRow = findRow("llama.cpp");
    expect(llamaRow).toBeDefined();
    expect(llamaRow!.textContent).toContain("b4900 → b5000");
    expect(llamaRow!.querySelector(".pill--warn")?.textContent).toBe("Update available");

    const mlxRow = findRow("mlx-lm");
    expect(mlxRow).toBeDefined();
    expect(mlxRow!.textContent).toContain("0.24.0");
    expect(mlxRow!.querySelector(".pill--ok")?.textContent).toBe("Current");

    const uvRow = findRow("uv (managed runtime)");
    expect(uvRow).toBeDefined();
    expect(uvRow!.textContent).toContain("0.13.4 → 0.13.5");
    expect(uvRow!.querySelector(".pill--warn")?.textContent).toBe("Update available");

    const nodeRow = findRow("Node.js (managed runtime)");
    expect(nodeRow).toBeDefined();
    expect(nodeRow!.textContent).toContain("22.14.0");
    expect(nodeRow!.querySelector(".pill--ok")?.textContent).toBe("Current");
  });
});
