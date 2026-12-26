import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";
import { SecuritySystemPane, buildReportBugUrl } from "../settings/SecuritySystemPane";
import type { DashboardSnapshot, EngineStatus, RuntimeSettings, UpdateStatus } from "../../types";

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

async function mountPane(snapshot: DashboardSnapshot | null = null): Promise<HTMLDivElement> {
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
        snapshot={snapshot}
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

describe("SecuritySystemPane v0.64.0 community & bug report links", () => {
  const ALLOWED_QUERY_KEYS = new Set(["template", "version", "os", "engine"]);

  it("buildReportBugUrl normalizes OS, version prefix, engine truncation, and enforces privacy keys", () => {
    const cases: Array<{
      args: [string, string, string];
      expectedOs: string;
      expectedVersion: string | null;
      expectedEngine: string;
    }> = [
      {
        args: ["0.64.0", "Linux x86_64", "llama.cpp"],
        expectedOs: "Linux",
        expectedVersion: "v0.64.0",
        expectedEngine: "llama.cpp"
      },
      {
        args: ["v0.64.0", "Darwin", "mlx-lm"],
        expectedOs: "macOS (Apple Silicon)",
        expectedVersion: "v0.64.0",
        expectedEngine: "mlx-lm"
      },
      {
        args: [" 0.64.0 ", "macOS", "Strata"],
        expectedOs: "macOS (Apple Silicon)",
        expectedVersion: "v0.64.0",
        expectedEngine: "Strata"
      },
      {
        args: ["v0.64.0", "win32", "Ollama"],
        expectedOs: "Windows 11",
        expectedVersion: "v0.64.0",
        expectedEngine: "Ollama"
      },
      {
        args: ["", "FreeBSD", ""],
        expectedOs: "Other",
        expectedVersion: null,
        expectedEngine: "Other"
      },
      {
        args: ["0.64.0", "Linux x86_64", "llama-server"],
        expectedOs: "Linux",
        expectedVersion: "v0.64.0",
        expectedEngine: "llama.cpp"
      },
      {
        args: ["0.64.0", "UnknownOS", "very-long-custom-engine-identifier-beyond-32-chars"],
        expectedOs: "Other",
        expectedVersion: "v0.64.0",
        expectedEngine: "Other"
      }
    ];

    for (const tc of cases) {
      const parsed = new URL(buildReportBugUrl(...tc.args));
      expect(`${parsed.origin}${parsed.pathname}`).toBe(
        "https://github.com/RaveAgainstTheMachine/splitch/issues/new"
      );
      expect(parsed.searchParams.get("template")).toBe("bug_report.yml");
      expect(parsed.searchParams.get("os")).toBe(tc.expectedOs);
      expect(parsed.searchParams.get("version")).toBe(tc.expectedVersion);
      expect(parsed.searchParams.get("engine")).toBe(tc.expectedEngine);
      expect(parsed.searchParams.get("engine")!.length).toBeLessThanOrEqual(32);

      for (const key of parsed.searchParams.keys()) {
        expect(ALLOWED_QUERY_KEYS.has(key)).toBe(true);
      }
    }
  });

  it("renders Report Bug and Discussions links with target=_blank, rel=noopener noreferrer, and zero private node leaks", async () => {
    const snapshotWithSensitiveNode: DashboardSnapshot = {
      version: "0.64.0",
      uptime_s: 120,
      control: {
        gaming_mode: false,
        force_node: ""
      },
      nodes: [
        {
          node_id: "private-node-id-01",
          display_name: "workstation.internal.lan",
          role: "gpu",
          yield_on_gaming: true,
          agent_url: "https://192.168.50.10:8090",
          engine_url: "http://192.168.50.10:8081",
          online: true,
          latency_ms: 4.2,
          in_flight: 0,
          busy_reason: null,
          telemetry: {
            node_id: "private-node-id-01",
            role: "gpu",
            platform: "Darwin",
            timestamp: 1700000000,
            online: true,
            version: "0.64.0",
            cpu_percent: 12,
            ram_total_mb: 32768,
            ram_used_mb: 8192,
            ram_available_mb: 24576,
            gpu_name: "Apple M4",
            vram_total_mb: 24576,
            vram_used_mb: 4096,
            vram_free_mb: 20480,
            gpu_util_percent: 10,
            gpu_temp_c: 45,
            gpu_processes: [],
            non_llm_vram_mb: 0,
            storage_path: "/Users/privateuser/splitch-models",
            storage_mounted: true,
            storage_total_gb: 1000,
            storage_free_gb: 500,
            engine: "mlx-lm",
            engine_healthy: true,
            engine_url: "http://192.168.50.10:8081",
            context_length: 8192,
            tools_enabled: false,
            workspace_root: "/Users/privateuser/workspace",
            models: []
          }
        }
      ],
      aliases: [],
      traces: []
    };

    const el = await mountPane(snapshotWithSensitiveNode);
    const links = Array.from(el.querySelectorAll("a"));

    const reportLink = links.find((a) => a.textContent?.includes("Report Bug"));
    expect(reportLink).toBeDefined();
    expect(reportLink!.getAttribute("target")).toBe("_blank");
    expect(reportLink!.getAttribute("rel")).toBe("noopener noreferrer");

    const reportHref = reportLink!.getAttribute("href") ?? "";
    const parsedReport = new URL(reportHref);
    expect(`${parsedReport.origin}${parsedReport.pathname}`).toBe(
      "https://github.com/RaveAgainstTheMachine/splitch/issues/new"
    );
    expect(parsedReport.searchParams.get("template")).toBe("bug_report.yml");
    expect(parsedReport.searchParams.get("version")).toBe("v0.64.0");
    expect(parsedReport.searchParams.get("os")).toBe("macOS (Apple Silicon)");
    expect(parsedReport.searchParams.get("engine")).toBe("mlx-lm");
    for (const key of parsedReport.searchParams.keys()) {
      expect(ALLOWED_QUERY_KEYS.has(key)).toBe(true);
    }

    for (const leaked of [
      "private-node-id-01",
      "workstation.internal.lan",
      "192.168.50.10",
      "/Users/privateuser/splitch-models",
      "/Users/privateuser/workspace",
      "8090",
      "8081"
    ]) {
      expect(reportHref).not.toContain(leaked);
    }

    const discussionsLink = links.find((a) => a.textContent?.includes("Discussions"));
    expect(discussionsLink).toBeDefined();
    expect(discussionsLink!.getAttribute("href")).toBe(
      "https://github.com/RaveAgainstTheMachine/splitch/discussions"
    );
    expect(discussionsLink!.getAttribute("target")).toBe("_blank");
    expect(discussionsLink!.getAttribute("rel")).toBe("noopener noreferrer");
  });

  it("exposes Recreate Shortcuts button calling POST /api/desktop/shortcuts/recreate", async () => {
    const el = await mountPane();
    const btn = el.querySelector('[data-testid="recreate-shortcuts-btn"]') as HTMLButtonElement | null;
    expect(btn).not.toBeNull();
    expect(btn!.textContent?.trim()).toBe("Recreate Shortcuts");

    const calls: Array<{ url: string; method?: string }> = [];
    const origFetch = globalThis.fetch;
    globalThis.fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      calls.push({ url, method: init?.method });
      if (url === "/api/desktop/shortcuts/recreate") {
        return new Response(
          JSON.stringify({ ok: true, created: ["/tmp/splitch.desktop"], desktop_icon: true }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      return origFetch(input, init);
    }) as unknown as typeof fetch;

    await act(async () => {
      btn!.click();
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(calls.some((c) => c.url === "/api/desktop/shortcuts/recreate" && c.method === "POST")).toBe(true);
  });

  it("renders backend mismatch warning and Switch button calling POST /api/system/engine/install", async () => {
    container = document.createElement("div");
    document.body.appendChild(container);
    root = createRoot(container);
    const calls: Array<{ url: string; method?: string; body?: string }> = [];
    globalThis.fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      calls.push({ url, method: init?.method, body: init?.body ? String(init.body) : undefined });
      if (url.startsWith("/api/system/engine/install")) {
        return new Response(
          JSON.stringify({ ok: true, engine: "llama.cpp", action: "install", backend: "vulkan", current_tag: "b13581" }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      if (url.startsWith("/api/system/engine")) {
        return new Response(
          JSON.stringify({
            platform: "Windows",
            arch: "AMD64",
            recommended_backend: "vulkan",
            installed_backend: "cpu",
            backend_mismatch: true,
            supported_backends: ["auto", "cuda", "vulkan", "sycl", "cpu"],
            cuda_version: null,
            installed: [],
            latest_llama_tag: "b13581",
            update_available: true,
            error: null
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      if (url.startsWith("/api/system/doctor")) {
        return new Response(
          JSON.stringify({ checks: [], ok: true, summary: "" }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      if (url.startsWith("/api/system/update-status")) {
        return new Response(
          JSON.stringify({
            version: "0.76.0",
            app_dir: "/tmp/splitch",
            install_mode: "managed",
            is_git_repo: true,
            branch: "dev",
            local_sha: "abc1234",
            remote_sha: "abc1234",
            behind_count: 0,
            update_available: false,
            recent_remote_commits: [],
            error: null
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      if (url.startsWith("/api/system/update-cluster/status")) {
        return new Response(
          JSON.stringify({ status: "idle", action: "update", nodes: [] }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        );
      }
      return new Response(JSON.stringify({}), { status: 200, headers: { "Content-Type": "application/json" } });
    }) as unknown as typeof fetch;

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
      await Promise.resolve();
    });

    const el = container;
    expect(el.querySelector('[data-testid="engine-backend-mismatch-banner"]')).not.toBeNull();
    expect(el.textContent).toContain("installed cpu, recommended vulkan");

    const switchBtn = el.querySelector(
      '[data-testid="switch-recommended-backend-btn"]'
    ) as HTMLButtonElement | null;
    expect(switchBtn).not.toBeNull();
    expect(switchBtn!.textContent?.trim()).toBe("Switch to vulkan");

    await act(async () => {
      switchBtn!.click();
      await Promise.resolve();
      await Promise.resolve();
    });

    const installCall = calls.find((c) => c.url === "/api/system/engine/install");
    expect(installCall).toBeDefined();
    expect(installCall!.method).toBe("POST");
    expect(JSON.parse(installCall!.body || "{}")).toMatchObject({
      engine: "llama.cpp",
      backend: "vulkan",
      force: true
    });
  });
});
