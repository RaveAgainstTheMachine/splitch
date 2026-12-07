import { createRef, act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";
import { DownloadsDock, type DownloadsDockProps } from "../models/DownloadsDock";
import {
  SORT_LABELS,
  fmtCompact,
  fmtContextLen,
  fmtRelativeDate,
  nodeBudgetGb,
  nodeStrataBudgetGb,
  safeExternalHref,
  splitExtension,
  splitRepoId
} from "../models/modelFormatters";
import { MediaGalleryPane, type MediaGalleryPaneProps } from "../media/MediaGalleryPane";
import {
  IMAGE_PRESETS,
  STARTER_MEDIA_BUNDLES,
  VIDEO_PRESETS,
  fileBasename,
  fmtDuration
} from "../media/mediaConstants";
import { McpRegistryPane, type McpRegistryPaneProps } from "../mcp/McpRegistryPane";
import { MCP_PRESETS } from "../mcp/mcpPresets";
import type { DownloadJob, MediaJob, NodeStatus } from "../../types";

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
  cleanupMount();
});

function makeNode(overrides: Partial<NodeStatus> = {}): NodeStatus {
  return {
    node_id: "node-1",
    display_name: "Node 1",
    role: "gpu",
    yield_on_gaming: false,
    agent_url: "http://127.0.0.1:9001",
    engine_url: "http://127.0.0.1:8001",
    online: true,
    latency_ms: 2,
    in_flight: 0,
    busy_reason: null,
    telemetry: {
      node_id: "node-1",
      role: "gpu",
      platform: "linux",
      timestamp: 1000,
      online: true,
      cpu_percent: 10,
      ram_total_mb: 65536,
      ram_used_mb: 8192,
      ram_available_mb: 57344,
      gpu_name: "GPU 0",
      vram_total_mb: 49152,
      vram_used_mb: 2048,
      vram_free_mb: 47104,
      gpu_util_percent: 5,
      gpu_temp_c: 40,
      gpu_processes: [],
      non_llm_vram_mb: 0,
      gpus: [
        {
          index: 0,
          vendor: "nvidia",
          name: "RTX 4090",
          bus_id: "0000:01:00.0",
          vram_total_mb: 24576,
          vram_used_mb: 1024,
          vram_free_mb: 23552,
          util_percent: 5,
          temp_c: 40,
          non_llm_vram_mb: 0,
          is_unified: false,
          backend_hint: "cuda"
        },
        {
          index: 1,
          vendor: "nvidia",
          name: "RTX 3060",
          bus_id: "0000:02:00.0",
          vram_total_mb: 12288,
          vram_used_mb: 512,
          vram_free_mb: 11776,
          util_percent: 0,
          temp_c: 35,
          non_llm_vram_mb: 0,
          is_unified: false,
          backend_hint: "cuda"
        }
      ],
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
      models: [{ id: "qwen.gguf", status: "unloaded" }]
    },
    ...overrides
  };
}

describe("modelFormatters", () => {
  it("safeExternalHref accepts http/https URLs and rejects javascript:, data:, and relative schemes", () => {
    expect(safeExternalHref("https://huggingface.co/unsloth/Qwen3")).toBe(
      "https://huggingface.co/unsloth/Qwen3"
    );
    expect(safeExternalHref("  http://localhost:8080/docs  ")).toBe("http://localhost:8080/docs");
    expect(safeExternalHref("HTTPS://example.com/a")).toBe("HTTPS://example.com/a");

    expect(safeExternalHref(undefined)).toBeUndefined();
    expect(safeExternalHref("")).toBeUndefined();
    expect(safeExternalHref("   ")).toBeUndefined();
    expect(safeExternalHref("javascript:alert(1)")).toBeUndefined();
    expect(safeExternalHref("  JaVaScRiPt:void(0)")).toBeUndefined();
    expect(safeExternalHref("data:text/html,<script>alert(1)</script>")).toBeUndefined();
    expect(safeExternalHref("vbscript:msgbox(1)")).toBeUndefined();
    expect(safeExternalHref("file:///etc/passwd")).toBeUndefined();
    expect(safeExternalHref("/relative/path")).toBeUndefined();
  });

  it("nodeBudgetGb handles multi-GPU selection, aggregate VRAM, and unified RAM fallback", () => {
    expect(nodeBudgetGb(undefined)).toBe(0);
    expect(nodeBudgetGb(makeNode({ telemetry: null }))).toBe(0);

    const multiGpuNode = makeNode();
    // Specific GPU index 1 (12288 MB = 12 GB * 0.88 = 10.56)
    expect(nodeBudgetGb(multiGpuNode, "1")).toBe(10.56);
    // Specific GPU index 0 (24576 MB = 24 GB * 0.88 = 21.12)
    expect(nodeBudgetGb(multiGpuNode, "0")).toBe(21.12);
    // All GPUs -> aggregate vram_total_mb (49152 MB = 48 GB * 0.88 = 42.24)
    expect(nodeBudgetGb(multiGpuNode, "all")).toBe(42.24);
    // Unknown GPU index falls back to aggregate vram_total_mb
    expect(nodeBudgetGb(multiGpuNode, "99")).toBe(42.24);

    // RAM fallback when vram_total_mb === 0 (65536 MB = 64 GB * 0.60 = 38.4)
    const cpuOnly = makeNode({
      role: "cpu",
      telemetry: {
        ...makeNode().telemetry!,
        vram_total_mb: 0,
        gpus: [],
        ram_total_mb: 65536
      }
    });
    expect(nodeBudgetGb(cpuOnly, "0")).toBe(38.4);

    // Zero memory returns 0
    const emptyMem = makeNode({
      telemetry: {
        ...makeNode().telemetry!,
        vram_total_mb: 0,
        ram_total_mb: 0,
        gpus: []
      }
    });
    expect(nodeBudgetGb(emptyMem)).toBe(0);

    // Unified strata budget check
    const unified = makeNode({
      role: "unified",
      telemetry: {
        ...makeNode().telemetry!,
        vram_total_mb: 0,
        ram_total_mb: 131072, // 128 GB * 0.85 = 108.8 GB
        storage_free_gb: 500
      }
    });
    expect(nodeStrataBudgetGb(unified)).toBe(108.8);
  });

  it("splitRepoId and splitExtension handle edge cases cleanly", () => {
    expect(splitRepoId("unsloth/Qwen3-8B-GGUF")).toEqual({
      owner: "unsloth",
      name: "Qwen3-8B-GGUF"
    });
    expect(splitRepoId("org/sub/repo")).toEqual({ owner: "org", name: "sub/repo" });
    expect(splitRepoId("local-model")).toEqual({ owner: "", name: "local-model" });
    expect(splitRepoId("")).toEqual({ owner: "", name: "" });

    expect(splitExtension("qwen3-Q4_K_M.gguf")).toEqual({
      stem: "qwen3-Q4_K_M",
      ext: ".gguf"
    });
    expect(splitExtension("README")).toEqual({ stem: "README", ext: "" });
    expect(splitExtension(".gitignore")).toEqual({ stem: ".gitignore", ext: "" });
    expect(splitExtension("")).toEqual({ stem: "", ext: "" });
  });

  it("formats compact counts, context lengths, dates, and sort labels", () => {
    expect(fmtCompact(2_500_000)).toBe("2.5M");
    expect(fmtCompact(1_250)).toBe("1.3k");
    expect(fmtCompact(42)).toBe("42");

    expect(fmtContextLen(null)).toBeNull();
    expect(fmtContextLen(0)).toBeNull();
    expect(fmtContextLen(-128)).toBeNull();
    expect(fmtContextLen(1_048_576)).toBe("1M ctx");
    expect(fmtContextLen(32_768)).toBe("32K ctx");
    expect(fmtContextLen(512)).toBe("512 ctx");

    expect(fmtRelativeDate(null)).toBe("—");
    expect(fmtRelativeDate("not-a-date")).toBe("—");
    expect(Object.keys(SORT_LABELS)).toContain("gguf_count");
  });
});

function makeDownload(overrides: Partial<DownloadJob> = {}): DownloadJob {
  return {
    id: "dl-1",
    node_id: "node-1",
    repo_id: "unsloth/Qwen3-GGUF",
    filename: "nested/qwen3-Q4_K_M.gguf",
    status: "downloading",
    downloaded_bytes: 2 * 1024 ** 3,
    total_bytes: 4 * 1024 ** 3,
    percent: 50,
    speed_bytes_per_sec: 12.5 * 1024 * 1024,
    protocol: "xet",
    error: null,
    ...overrides
  };
}

function makeDockProps(overrides: Partial<DownloadsDockProps> = {}): DownloadsDockProps {
  return {
    visibleDownloads: [],
    downloadsOpen: false,
    onToggleOpen: vi.fn(),
    activeDownloads: [],
    finishedDownloadCount: 0,
    onClearFinished: vi.fn(),
    findEngineModel: vi.fn(() => null),
    busyAction: null,
    onAssignAliases: vi.fn(),
    onModelAction: vi.fn(async () => {}),
    ...overrides
  };
}

describe("DownloadsDock", () => {
  it("returns null when visibleDownloads is empty", () => {
    const el = mount(<DownloadsDock {...makeDockProps({ visibleDownloads: [] })} />);
    expect(el.innerHTML).toBe("");
    expect(el.querySelector(".downloads-dock")).toBeNull();
  });

  it("displays collapsed active download progress & speed and triggers onToggleOpen", () => {
    const onToggleOpen = vi.fn();
    const d1 = makeDownload({ id: "dl-1", percent: 40, speed_bytes_per_sec: 10 * 1024 * 1024 });
    const d2 = makeDownload({ id: "dl-2", percent: 60, speed_bytes_per_sec: 5 * 1024 * 1024 });

    const el = mount(
      <DownloadsDock
        {...makeDockProps({
          visibleDownloads: [d1, d2],
          activeDownloads: [d1, d2],
          downloadsOpen: false,
          onToggleOpen
        })}
      />
    );

    const dock = el.querySelector(".downloads-dock");
    expect(dock?.classList.contains("downloads-dock--collapsed")).toBe(true);
    expect(el.querySelector(".downloads-dock__title")?.textContent).toBe("Downloading 2 models");
    const summaryPill = el.querySelector(".downloads-dock__header .pill--accent");
    expect(summaryPill?.textContent).toContain("50%");
    expect(summaryPill?.textContent).toContain("15.0 MB/s");
    expect(el.querySelector(".downloads-dock__list")).toBeNull();

    const toggle = el.querySelector(".downloads-dock__toggle") as HTMLButtonElement;
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    act(() => {
      toggle.click();
    });
    expect(onToggleOpen).toHaveBeenCalledTimes(1);
  });

  it("renders expanded rows with KB/s speed, completed actions, and clear done callback", () => {
    const onClearFinished = vi.fn();
    const onAssignAliases = vi.fn();
    const onModelAction = vi.fn(async () => {});
    const active = makeDownload({
      id: "dl-active",
      percent: 25.5,
      speed_bytes_per_sec: 512 * 1024,
      protocol: "hf"
    });
    const completed = makeDownload({
      id: "dl-done",
      filename: "done-model.gguf",
      status: "completed",
      percent: 100,
      speed_bytes_per_sec: 0
    });

    const el = mount(
      <DownloadsDock
        {...makeDockProps({
          visibleDownloads: [active, completed],
          activeDownloads: [active],
          finishedDownloadCount: 1,
          downloadsOpen: true,
          onClearFinished,
          findEngineModel: (_nodeId, filename) =>
            filename === "done-model.gguf" ? { id: "done-model.gguf", status: "unloaded" } : null,
          onAssignAliases,
          onModelAction
        })}
      />
    );

    expect(el.querySelector(".downloads-dock")?.classList.contains("downloads-dock--open")).toBe(
      true
    );
    const listText = el.querySelector(".downloads-dock__list")?.textContent ?? "";
    expect(listText).toContain("qwen3-Q4_K_M.gguf");
    expect(listText).toContain("25.5%");
    expect(listText).toContain("512 KB/s");
    expect(listText).toContain("HF");
    expect(listText).toContain("Ready");

    const clearBtn = Array.from(el.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Clear done")
    ) as HTMLButtonElement;
    act(() => {
      clearBtn.click();
    });
    expect(onClearFinished).toHaveBeenCalledTimes(1);

    const aliasBtn = Array.from(el.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Update Aliases")
    ) as HTMLButtonElement;
    act(() => {
      aliasBtn.click();
    });
    expect(onAssignAliases).toHaveBeenCalledWith("node-1", "done-model.gguf");

    const loadBtn = Array.from(el.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Load on node-1")
    ) as HTMLButtonElement;
    act(() => {
      loadBtn.click();
    });
    expect(onModelAction).toHaveBeenCalledWith("node-1", "done-model.gguf", "load");
  });
});

describe("mediaConstants", () => {
  it("formats fileBasename, fmtDuration, and validates STARTER_MEDIA_BUNDLES integrity", () => {
    expect(fileBasename("split_files/vae/ae.safetensors")).toBe("ae.safetensors");
    expect(fileBasename("model.gguf")).toBe("model.gguf");
    expect(fileBasename("")).toBe("");

    expect(fmtDuration(null)).toBe("—");
    expect(fmtDuration(0)).toBe("0ms");
    expect(fmtDuration(499.6)).toBe("500ms");
    expect(fmtDuration(1000)).toBe("1.0s");
    expect(fmtDuration(2450)).toBe("2.5s");

    expect(IMAGE_PRESETS.length).toBeGreaterThan(0);
    expect(VIDEO_PRESETS.length).toBeGreaterThan(0);
    expect(STARTER_MEDIA_BUNDLES.length).toBeGreaterThanOrEqual(5);

    const ids = new Set<string>();
    for (const bundle of STARTER_MEDIA_BUNDLES) {
      expect(bundle.id.length).toBeGreaterThan(0);
      expect(ids.has(bundle.id)).toBe(false);
      ids.add(bundle.id);
      expect(["image", "video"]).toContain(bundle.kind);
      expect(bundle.label.length).toBeGreaterThan(0);
      expect(bundle.files.length).toBeGreaterThan(0);
      for (const f of bundle.files) {
        expect(f.repo_id).toContain("/");
        expect(f.filename.length).toBeGreaterThan(0);
      }
    }
  });
});

function makeMediaJob(overrides: Partial<MediaJob> = {}): MediaJob {
  return {
    id: "job-1",
    kind: "image",
    status: "completed",
    progress: 100,
    stage: "done",
    prompt: "A futuristic alpine observatory",
    negative_prompt: "",
    node_id: "node-gpu",
    media_engine: "sd-server",
    model: "z-image-turbo",
    width: 1024,
    height: 1024,
    steps: 6,
    cfg_scale: 1.5,
    seed: 42,
    frames: 1,
    fps: 16,
    filename: "obs.png",
    file_url: "/api/media/files/obs.png",
    mime_type: "image/png",
    duration_ms: 1850,
    error: null,
    created_at: 1000,
    completed_at: 2850,
    ...overrides
  };
}

function makeGalleryProps(overrides: Partial<MediaGalleryPaneProps> = {}): MediaGalleryPaneProps {
  return {
    galleryJobs: [],
    galleryFilter: "all",
    onGalleryFilterChange: vi.fn(),
    onOpenViewer: vi.fn(),
    onReuseParams: vi.fn(),
    onRequestDeleteJob: vi.fn(),
    viewerDialogRef: createRef<HTMLDialogElement>(),
    viewerTitleId: "media-viewer-title",
    viewingJob: null,
    ...overrides
  };
}

describe("MediaGalleryPane", () => {
  it("renders empty state and wires All/Images/Videos filter buttons", () => {
    const onGalleryFilterChange = vi.fn();
    const el = mount(
      <MediaGalleryPane
        {...makeGalleryProps({
          galleryJobs: [],
          galleryFilter: "image",
          onGalleryFilterChange
        })}
      />
    );

    expect(el.textContent).toContain("Gallery (0)");
    expect(el.textContent).toContain("No items.");

    const filterGroup = el.querySelector('[aria-label="Filter gallery by media type"]')!;
    const buttons = Array.from(filterGroup.querySelectorAll("button"));
    expect(buttons.map((b) => b.textContent)).toEqual(["All", "Images", "Videos"]);
    expect(buttons[0].getAttribute("aria-pressed")).toBe("false");
    expect(buttons[1].getAttribute("aria-pressed")).toBe("true");
    expect(buttons[2].getAttribute("aria-pressed")).toBe("false");

    act(() => {
      buttons[0].click();
      buttons[2].click();
    });
    expect(onGalleryFilterChange).toHaveBeenNthCalledWith(1, "all");
    expect(onGalleryFilterChange).toHaveBeenNthCalledWith(2, "video");
  });

  it("renders job cards and dispatches onReuseParams, onRequestDeleteJob, and onOpenViewer", () => {
    const imgJob = makeMediaJob();
    const errJob = makeMediaJob({
      id: "job-err",
      kind: "video",
      status: "error",
      file_url: null,
      filename: null,
      mime_type: null,
      duration_ms: null,
      error: "CUDA OOM"
    });
    const onReuseParams = vi.fn();
    const onRequestDeleteJob = vi.fn();
    const onOpenViewer = vi.fn();

    const el = mount(
      <MediaGalleryPane
        {...makeGalleryProps({
          galleryJobs: [imgJob, errJob],
          onReuseParams,
          onRequestDeleteJob,
          onOpenViewer
        })}
      />
    );

    expect(el.textContent).toContain("Gallery (2)");
    const cards = el.querySelectorAll(".media-card");
    expect(cards).toHaveLength(2);
    expect(cards[0].textContent).toContain("1024×1024");
    expect(cards[0].textContent).toContain("1.9s");
    expect(cards[0].textContent).toContain("A futuristic alpine observatory");
    expect(cards[1].textContent).toContain("FAILED");
    expect(cards[1].textContent).toContain("CUDA OOM");

    const imgBtn = cards[0].querySelector(".media-card__img-btn") as HTMLButtonElement;
    act(() => {
      imgBtn.click();
    });
    expect(onOpenViewer).toHaveBeenCalledWith(imgJob);

    const reuseBtn = cards[0].querySelector(
      'button[aria-label="Reuse prompt and settings"]'
    ) as HTMLButtonElement;
    act(() => {
      reuseBtn.click();
    });
    expect(onReuseParams).toHaveBeenCalledWith(imgJob);

    const deleteBtn = cards[1].querySelector(
      'button[aria-label="Delete media item"]'
    ) as HTMLButtonElement;
    act(() => {
      deleteBtn.click();
    });
    expect(onRequestDeleteJob).toHaveBeenCalledWith(errJob);
  });
});

function makeMcpRegistryProps(overrides: Partial<McpRegistryPaneProps> = {}): McpRegistryPaneProps {
  return {
    installedIds: new Set<string>(),
    searchQuery: "",
    onSearchQueryChange: vi.fn(),
    searchSource: "all",
    onSearchSourceChange: vi.fn(),
    searching: false,
    searchResults: [],
    onSearchSubmit: vi.fn(),
    onOpenEditor: vi.fn(),
    onOpenBuildMode: vi.fn(),
    onInstallRegistryResult: vi.fn(),
    onOpenPresetDialog: vi.fn(),
    ...overrides
  };
}

describe("McpRegistryPane", () => {
  it("renders presets including graphify, marks ADDED when installed, and triggers preset + build callbacks", () => {
    const onOpenPresetDialog = vi.fn();
    const onOpenBuildMode = vi.fn();
    const onOpenEditor = vi.fn();

    const el = mount(
      <McpRegistryPane
        {...makeMcpRegistryProps({
          installedIds: new Set(["graphify"]),
          onOpenPresetDialog,
          onOpenBuildMode,
          onOpenEditor
        })}
      />
    );

    const presetCards = Array.from(el.querySelectorAll(".preset-card"));
    expect(presetCards).toHaveLength(MCP_PRESETS.length);

    const graphifyCard = presetCards.find((c) => c.textContent?.includes("Graphify AST Graph"));
    expect(graphifyCard).toBeDefined();
    expect(graphifyCard?.querySelector(".pill--ok")?.textContent).toBe("ADDED");

    const fetchCard = presetCards.find((c) => c.textContent?.includes("Web Fetch"));
    expect(fetchCard?.textContent).not.toContain("ADDED");
    expect(fetchCard?.textContent).toContain("local stdio");

    act(() => {
      (graphifyCard!.querySelector(".preset-card__btn") as HTMLButtonElement).click();
    });
    expect(onOpenPresetDialog).toHaveBeenCalledWith(
      expect.objectContaining({ id: "graphify", name: "Graphify AST Graph" })
    );

    const buildBtn = Array.from(el.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Build Python")
    ) as HTMLButtonElement;
    act(() => {
      buildBtn.click();
    });
    expect(onOpenBuildMode).toHaveBeenCalledTimes(1);

    const jsonBtn = Array.from(el.querySelectorAll("button")).find((b) =>
      b.textContent?.includes("Paste JSON")
    ) as HTMLButtonElement;
    act(() => {
      jsonBtn.click();
    });
    expect(onOpenEditor).toHaveBeenCalledWith("json");
  });
});
