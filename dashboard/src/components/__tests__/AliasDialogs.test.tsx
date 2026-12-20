import { createRef, act, useState } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AliasEditorDialog } from "../models/AliasDialogs";
import { DownloadsDock, type DownloadsDockProps } from "../models/DownloadsDock";
import type { AliasConfig, DownloadJob, NodeModelInventory, NodeStatus } from "../../types";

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

function makeNode(
  nodeId: string,
  overrides: Partial<NonNullable<NodeStatus["telemetry"]>> = {}
): NodeStatus {
  return {
    node_id: nodeId,
    display_name: nodeId.toUpperCase(),
    role: "unified",
    yield_on_gaming: false,
    agent_url: `http://127.0.0.1:9001`,
    engine_url: `http://127.0.0.1:8081`,
    online: true,
    latency_ms: 2,
    in_flight: 0,
    busy_reason: null,
    telemetry: {
      node_id: nodeId,
      role: "unified",
      platform: "darwin",
      timestamp: 1000,
      online: true,
      cpu_percent: 5,
      ram_total_mb: 65536,
      ram_used_mb: 8192,
      ram_available_mb: 57344,
      gpu_name: "Apple M3 Max",
      vram_total_mb: 0,
      vram_used_mb: 0,
      vram_free_mb: 0,
      gpu_util_percent: 0,
      gpu_temp_c: null,
      gpu_processes: [],
      non_llm_vram_mb: 0,
      gpus: [],
      storage_path: "/models",
      storage_mounted: true,
      storage_total_gb: 1000,
      storage_free_gb: 500,
      engine: "llama-server",
      engine_healthy: true,
      engine_url: "http://127.0.0.1:8081",
      context_length: 8192,
      tools_enabled: false,
      workspace_root: "",
      models: [],
      strata_installed: true,
      strata_healthy: true,
      strata_active_model: "",
      strata_models: [],
      mlx_installed: true,
      mlx_healthy: false,
      mlx_active_model: "",
      mlx_models: [],
      ...overrides
    }
  };
}

describe("AliasEditorDialog", () => {
  it("lists all engine, strata, and mlx models even when editing an existing alias", () => {
    const mac = makeNode("mac", {
      models: [{ id: "Qwen3-8B-Q4_K_M", status: "loaded" }],
      strata_models: [{ id: "Hy4-Flash-SQ64", status: "unloaded" }],
      mlx_models: [{ id: "mlx-community/Qwen3-14B-4bit", status: "unloaded" }]
    });
    const pc = makeNode("pc", {
      role: "gpu",
      models: [{ id: "Qwen3-Coder-30B-Q4_K_M", status: "loaded" }],
      strata_models: [{ id: "Strata-70B-IQ2", status: "unloaded" }],
      mlx_models: []
    });

    const initialAlias: AliasConfig = {
      alias: "heavy",
      task_kind: "chat",
      primary_node: "mac",
      primary_model: "Qwen3-8B-Q4_K_M",
      fallback_node: "pc",
      fallback_model: "Qwen3-Coder-30B-Q4_K_M",
      managed_by: "manual"
    };

    function Harness() {
      const [editAlias, setEditAlias] = useState<AliasConfig>(initialAlias);
      const dialogRef = createRef<HTMLDialogElement>();
      return (
        <AliasEditorDialog
          dialogRef={dialogRef}
          titleId="alias-title"
          nodes={[mac, pc]}
          aliases={[initialAlias]}
          editAlias={editAlias}
          setEditAlias={setEditAlias}
          onSubmit={(e) => e.preventDefault()}
        />
      );
    }

    const el = mount(<Harness />);
    const primarySelect = el.querySelector('select[aria-label="Primary Model ID"]') as HTMLSelectElement;
    const fallbackSelect = el.querySelector('select[aria-label="Fallback Model ID"]') as HTMLSelectElement;
    expect(primarySelect).not.toBeNull();
    expect(fallbackSelect).not.toBeNull();

    const primaryVals = Array.from(primarySelect.options).map((o) => o.value);
    expect(primaryVals).toContain("Qwen3-8B-Q4_K_M");
    expect(primaryVals).toContain("Hy4-Flash-SQ64");
    expect(primaryVals).toContain("mlx-community/Qwen3-14B-4bit");
    expect(primaryVals).toContain("__splitch_custom_model__");
    expect(primarySelect.value).toBe("Qwen3-8B-Q4_K_M");

    const fallbackVals = Array.from(fallbackSelect.options).map((o) => o.value);
    expect(fallbackVals).toContain("Qwen3-Coder-30B-Q4_K_M");
    expect(fallbackVals).toContain("Strata-70B-IQ2");
    expect(fallbackSelect.value).toBe("Qwen3-Coder-30B-Q4_K_M");
  });

  it("supports Custom model ID escape hatch and renders unserved on-disk hint", () => {
    const mac = makeNode("mac", {
      mlx_installed: false,
      models: [{ id: "Qwen3-8B-Q4_K_M", status: "loaded" }]
    });
    const inventory: NodeModelInventory[] = [
      {
        node_id: "mac",
        storage_path: "/models",
        downloads: [],
        files: [
          // Already served by engine -> ignored
          { filename: "Qwen3-8B-Q4_K_M.gguf", path: "/models/Qwen3-8B-Q4_K_M.gguf", size_gb: 5.0, managed: true, format: "gguf", model_kind: "llm", is_component: false },
          // Unserved MLX LLM -> triggers hint
          { filename: "mlx-community--Qwen3-32B-4bit", path: "/models/mlx/mlx-community--Qwen3-32B-4bit", size_gb: 18.0, managed: true, format: "mlx", model_kind: "llm", is_component: false },
          // Unserved managed GGUF LLM -> triggers hint
          { filename: "Unindexed-14B-Q4_K_M.gguf", path: "/models/Unindexed-14B-Q4_K_M.gguf", size_gb: 8.5, managed: true, format: "gguf", model_kind: "llm", is_component: false },
          // Component / image-gen must NOT trigger hint
          { filename: "mmproj-F16.gguf", path: "/models/mmproj-F16.gguf", size_gb: 0.8, managed: true, format: "gguf", model_kind: "component", is_component: true }
        ]
      }
    ];

    const initialAlias: AliasConfig = {
      alias: "custom-test",
      task_kind: "chat",
      primary_node: "mac",
      primary_model: "Qwen3-8B-Q4_K_M",
      fallback_node: null,
      fallback_model: null,
      managed_by: "manual"
    };

    const captured: AliasConfig[] = [];

    function Harness() {
      const [editAlias, setEditAlias] = useState<AliasConfig>(initialAlias);
      const dialogRef = createRef<HTMLDialogElement>();
      return (
        <AliasEditorDialog
          dialogRef={dialogRef}
          titleId="alias-title-2"
          nodes={[mac]}
          aliases={[]}
          inventory={inventory}
          editAlias={editAlias}
          setEditAlias={(next) => {
            captured.push(next);
            setEditAlias(next);
          }}
          onSubmit={(e) => e.preventDefault()}
        />
      );
    }

    const el = mount(<Harness />);
    expect(el.textContent).toContain("1 MLX on disk (install mlx-lm to serve)");
    expect(el.textContent).toContain("1 GGUF on disk not indexed by llama-server");

    const primarySelect = el.querySelector('select[aria-label="Primary Model ID"]') as HTMLSelectElement;
    act(() => {
      primarySelect.value = "__splitch_custom_model__";
      primarySelect.dispatchEvent(new Event("change", { bubbles: true }));
    });

    // Select should be replaced by text input for custom model ID
    expect(el.querySelector('select[aria-label="Primary Model ID"]')).toBeNull();
    const customInput = el.querySelector('input[placeholder="e.g. qwen3-coder:30b"]') as HTMLInputElement;
    expect(customInput).not.toBeNull();
    act(() => {
      const nativeSetter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set;
      nativeSetter?.call(customInput, "my-custom/org-model");
      customInput.dispatchEvent(new Event("input", { bubbles: true }));
      customInput.dispatchEvent(new Event("change", { bubbles: true }));
    });
    expect(captured[captured.length - 1]?.primary_model).toBe("my-custom/org-model");
  });
});

describe("DownloadsDock precomputed starting state", () => {
  it("displays 'Starting… (9.74 GB)' with indeterminate bar when downloaded_bytes === 0 and total_bytes > 0", () => {
    const job: DownloadJob = {
      id: "dl-mlx-start",
      node_id: "mac",
      repo_id: "mlx-community/Qwen3-14B-4bit",
      filename: "mlx-community--Qwen3-14B-4bit",
      status: "downloading",
      downloaded_bytes: 0,
      total_bytes: Math.round(9.74 * 1024 ** 3),
      percent: 0,
      speed_bytes_per_sec: 0,
      protocol: "xet",
      error: null
    };
    const props: DownloadsDockProps = {
      visibleDownloads: [job],
      downloadsOpen: true,
      onToggleOpen: vi.fn(),
      activeDownloads: [job],
      finishedDownloadCount: 0,
      onClearFinished: vi.fn(),
      findEngineModel: vi.fn(() => null),
      busyAction: null,
      onAssignAliases: vi.fn(),
      onModelAction: vi.fn(async () => {})
    };

    const el = mount(<DownloadsDock {...props} />);
    const statusText = el.querySelector(".downloads-dock__status")?.textContent ?? "";
    expect(statusText).toContain("Starting… (9.74 GB)");
    expect(statusText).toContain("XET");

    const progressBar = el.querySelector('[role="progressbar"]');
    expect(progressBar?.getAttribute("aria-valuenow")).toBeNull();
    const fill = el.querySelector(".downloads-dock__progress-fill");
    expect(fill?.classList.contains("downloads-dock__progress-fill--indeterminate")).toBe(true);
  });
});
