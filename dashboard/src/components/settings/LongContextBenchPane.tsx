import { useEffect, useRef, useState } from "react";
import { Check, Copy, Download, Play, Square } from "lucide-react";
import type {
  DashboardSnapshot,
  EngineRuntimeConfig,
  KvBenchProfileSummary,
  KvBenchReport,
  KvBenchRungResult,
  KvVramSample,
  LlamaKvCacheType
} from "../../types";
import { KvBenchVisuals, type KvBenchVisualMode } from "./KvBenchVisuals";

const CONTEXT_OPTIONS = [
  { label: "8k", val: 8192 },
  { label: "32k", val: 32768 },
  { label: "64k", val: 65536 },
  { label: "128k", val: 131072 },
  { label: "256k", val: 262144 },
  { label: "512k", val: 524288 },
  { label: "1M", val: 1048576 }
];

export function LongContextBenchPane({
  snapshot,
  effectiveOrigin,
  copiedKey,
  copyText,
  onLocalError
}: {
  snapshot: DashboardSnapshot | null;
  effectiveOrigin: string;
  copiedKey: string | null;
  copyText: (key: string, text: string) => Promise<void>;
  onLocalError: (msg: string | null) => void;
}) {
  const onlineNodes = (snapshot?.nodes ?? []).filter((n) => n.online);
  const [nodeId, setNodeId] = useState<string>(onlineNodes[0]?.node_id ?? "");
  const [preset, setPreset] = useState<"ceiling" | "compression-shootout" | "multi-model">("ceiling");
  const [selectedModels, setSelectedModels] = useState<string[]>([]);
  const [contexts, setContexts] = useState<number[]>([8192, 32768, 65536, 131072]);
  const [coldDisk, setColdDisk] = useState<boolean>(true);
  const [allowReconfigure, setAllowReconfigure] = useState<boolean>(true);
  const [viewMode, setViewMode] = useState<KvBenchVisualMode>("all");

  const [running, setRunning] = useState<boolean>(false);
  const [activeRunId, setActiveRunId] = useState<string>("");
  const [phaseLabel, setPhaseLabel] = useState<string>("IDLE");
  const [vramSamples, setVramSamples] = useState<KvVramSample[]>([]);
  const [rungs, setRungs] = useState<KvBenchRungResult[]>([]);
  const [profiles, setProfiles] = useState<KvBenchProfileSummary[]>([]);
  const [report, setReport] = useState<KvBenchReport | null>(null);
  const [history, setHistory] = useState<KvBenchReport[]>([]);
  const [applyNotice, setApplyNotice] = useState<string | null>(null);
  const abortRef = useRef<AbortController | null>(null);

  useEffect(() => {
    if (!nodeId && onlineNodes[0]) {
      setNodeId(onlineNodes[0].node_id);
    }
  }, [onlineNodes, nodeId]);

  const activeNode = onlineNodes.find((n) => n.node_id === nodeId) ?? onlineNodes[0];
  const nonLlmRe = /(flux|z-image|sdxl|sd3|sd-v|stable-diffusion|mmproj|embed|bge-|nomic-embed|whisper|kokoro|piper|tts)/i;
  const nodeModels = (
    activeNode?.telemetry
      ? [
          ...(activeNode.telemetry.models ?? []),
          ...(activeNode.telemetry.mlx_models ?? []),
          ...(activeNode.telemetry.strata_models ?? [])
        ]
      : []
  )
    .map((m) => m.id)
    .filter((id, idx, arr) => Boolean(id) && !nonLlmRe.test(id) && arr.indexOf(id) === idx);

  useEffect(() => {
    setSelectedModels((prev) => {
      const valid = prev.filter((m) => nodeModels.includes(m));
      if (valid.length > 0) return valid;
      return nodeModels[0] ? [nodeModels[0]] : [];
    });
  }, [nodeId, nodeModels.join(",")]);

  const loadHistory = async () => {
    try {
      const [hRes, pRes] = await Promise.all([
        fetch("/api/bench/kv/history"),
        fetch("/api/bench/kv/profiles")
      ]);
      if (hRes.ok) setHistory((await hRes.json()) as KvBenchReport[]);
      if (pRes.ok) setProfiles((await pRes.json()) as KvBenchProfileSummary[]);
    } catch {
      // ignore
    }
  };

  useEffect(() => {
    void loadHistory();
  }, []);

  const toggleCtx = (val: number) => {
    setContexts((prev) =>
      prev.includes(val)
        ? prev.length > 1
          ? prev.filter((x) => x !== val)
          : prev
        : [...prev, val].sort((a, b) => a - b)
    );
  };

  const runSweep = async () => {
    if (!nodeId) {
      onLocalError("Select an online cluster node first.");
      return;
    }
    setRunning(true);
    setApplyNotice(null);
    onLocalError(null);
    setRungs([]);
    setVramSamples([]);
    setReport(null);
    setPhaseLabel("STARTING…");

    const ctrl = new AbortController();
    abortRef.current = ctrl;

    try {
      const res = await fetch("/api/bench/kv/stream", {
        method: "POST",
        headers: { "Content-Type": "application/json", Accept: "text/event-stream" },
        signal: ctrl.signal,
        body: JSON.stringify({
          node_id: nodeId,
          models: selectedModels,
          preset,
          contexts,
          cold_disk: coldDisk,
          allow_engine_reconfigure: allowReconfigure || preset === "compression-shootout",
          needles_per_rung: 3
        })
      });
      if (!res.ok || !res.body) {
        const body = await res.json().catch(() => ({}));
        throw new Error(body.detail || `HTTP ${res.status}`);
      }

      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      let buf = "";
      let evName = "message";

      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buf += decoder.decode(value, { stream: true });
        const lines = buf.split("\n");
        buf = lines.pop() ?? "";
        for (const rawLine of lines) {
          const line = rawLine.trim();
          if (!line) continue;
          if (line.startsWith("event:")) {
            evName = line.slice(6).trim();
            continue;
          }
          if (!line.startsWith("data:")) continue;
          try {
            const payload = JSON.parse(line.slice(5).trim()) as Record<string, unknown>;
            if (evName === "start" && typeof payload.run_id === "string") {
              setActiveRunId(payload.run_id);
            } else if (evName === "phase") {
              setPhaseLabel(String(payload.phase || "running").toUpperCase());
            } else if (evName === "vram_sample") {
              setVramSamples((prev) => [...prev.slice(-120), payload as unknown as KvVramSample]);
            } else if (evName === "rung_complete") {
              setRungs((prev) => [...prev, payload as unknown as KvBenchRungResult]);
            } else if (evName === "done") {
              const rep = payload as unknown as KvBenchReport;
              setReport(rep);
              setRungs(rep.rungs);
              setProfiles(rep.profiles);
              setPhaseLabel("DONE ✓");
            }
          } catch {
            // ignore partial JSON
          }
        }
      }
      await loadHistory();
    } catch (err) {
      if ((err as Error).name !== "AbortError") {
        onLocalError(err instanceof Error ? err.message : "Long-context benchmark failed");
      }
    } finally {
      setRunning(false);
      setActiveRunId("");
      abortRef.current = null;
    }
  };

  const cancelSweep = async () => {
    if (activeRunId) {
      await fetch(`/api/bench/kv/cancel/${encodeURIComponent(activeRunId)}`, { method: "POST" }).catch(() => {});
    }
    abortRef.current?.abort();
  };

  const applyWinningConfig = async (prof: KvBenchProfileSummary) => {
    try {
      const getRes = await fetch(`/api/nodes/${encodeURIComponent(prof.node_id)}/engine-config`);
      if (!getRes.ok) throw new Error(`HTTP ${getRes.status}`);
      const cur = (await getRes.json()) as EngineRuntimeConfig;
      const parts = prof.recipe_label.split("/");
      const kType = (parts[0] || cur.cache_type_k) as LlamaKvCacheType;
      const vType = (parts[1]?.split("+")[0] || cur.cache_type_v) as LlamaKvCacheType;
      const next: EngineRuntimeConfig = {
        ...cur,
        cache_type_k: kType,
        cache_type_v: vType,
        kv_offload: prof.recipe_label.includes("ram-kv") ? "ram" : "vram",
        ctx_size: Math.max(cur.ctx_size, prof.max_fit_ctx || cur.ctx_size),
        apply_restart: true
      };
      const putRes = await fetch(`/api/nodes/${encodeURIComponent(prof.node_id)}/engine-config`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(next)
      });
      if (!putRes.ok) throw new Error(`HTTP ${putRes.status}`);
      setApplyNotice(`Applied ${kType}/${vType} (${next.ctx_size} ctx) to ${prof.node_id}`);
    } catch (err) {
      onLocalError(err instanceof Error ? err.message : "Failed to apply node config");
    }
  };

  const exportJson = () => {
    if (!report) return;
    const blob = new Blob([JSON.stringify(report, null, 2)], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `${report.id}.json`;
    a.click();
    URL.revokeObjectURL(url);
  };

  const ctxLabels = contexts
    .map((c) => (c >= 1048576 ? `${c / 1048576}M` : `${c / 1024}k`))
    .join(",");
  const cliCmd = `splitch bench-kv --router ${effectiveOrigin} --node ${nodeId || "<node>"} --preset ${preset} --contexts ${ctxLabels}${selectedModels.length ? ` --model ${selectedModels.join(",")}` : ""}${coldDisk ? "" : " --no-cold-disk"}${allowReconfigure || preset === "compression-shootout" ? " --reconfigure-engine" : ""} --out kv_run.json`;

  return (
    <div className="settings-stack" data-testid="long-context-bench-pane">
      <div className="settings-subcard">
        <div className="bkv-config-grid">
          <label className="media-field">
            <span>Target Cluster Node</span>
            <select value={nodeId} onChange={(e) => setNodeId(e.target.value)} disabled={running}>
              {onlineNodes.length === 0 && <option value="">No online nodes</option>}
              {onlineNodes.map((n) => (
                <option key={n.node_id} value={n.node_id}>
                  {n.display_name} ({n.telemetry?.engine || "engine"} ·{" "}
                  {n.telemetry?.context_length
                    ? `ctx ${Math.round(n.telemetry.context_length / 1024)}k`
                    : "ready"}
                  )
                </option>
              ))}
            </select>
          </label>
          <label className="media-field">
            <span>Benchmark Preset</span>
            <select
              value={preset}
              disabled={running}
              onChange={(e) => setPreset(e.target.value as typeof preset)}
            >
              <option value="ceiling">Context Ceiling &amp; NVMe KV Break-Even</option>
              <option value="compression-shootout">
                KV Compression Shootout (f16 vs q8_0/iq4_nl vs iq4_nl vs RAM-KV)
              </option>
              <option value="multi-model">Multi-Model Matrix Comparison</option>
            </select>
          </label>
          <div className="media-field">
            <span>Context Ladder (8k → 1M)</span>
            <div className="bkv-ctx-chips">
              {CONTEXT_OPTIONS.map((opt) => {
                const on = contexts.includes(opt.val);
                return (
                  <button
                    key={opt.val}
                    type="button"
                    disabled={running}
                    className={`btn btn--sm ${on ? "btn--accent" : ""}`}
                    aria-pressed={on}
                    onClick={() => toggleCtx(opt.val)}
                  >
                    {opt.label}
                  </button>
                );
              })}
            </div>
          </div>
        </div>

        {nodeModels.length > 0 && (
          <div className="media-field" style={{ marginTop: "0.5rem" }}>
            <span>Models on {activeNode?.display_name || nodeId}</span>
            <div className="client-pill-row">
              {nodeModels.slice(0, 12).map((m) => {
                const on = selectedModels.includes(m);
                return (
                  <button
                    key={m}
                    type="button"
                    disabled={running}
                    className={`btn btn--sm ${on ? "btn--accent" : ""}`}
                    aria-pressed={on}
                    onClick={() =>
                      setSelectedModels((prev) =>
                        prev.includes(m)
                          ? prev.length > 1
                            ? prev.filter((x) => x !== m)
                            : prev
                          : [...prev, m]
                      )
                    }
                  >
                    {m}
                  </button>
                );
              })}
            </div>
          </div>
        )}

        <div className="checkbox-row" style={{ marginTop: "0.5rem" }}>
          <label className="gaming-toggle">
            <input
              type="checkbox"
              checked={coldDisk}
              disabled={running}
              onChange={(e) => setColdDisk(e.target.checked)}
            />
            <span>Force Cold NVMe Read (POSIX_FADV_DONTNEED on Linux)</span>
          </label>
          <label className="gaming-toggle">
            <input
              type="checkbox"
              checked={allowReconfigure || preset === "compression-shootout"}
              disabled={running || preset === "compression-shootout"}
              onChange={(e) => setAllowReconfigure(e.target.checked)}
            />
            <span>Allow Temporary Engine Restart (sweep KV quants &amp; higher --ctx-size)</span>
          </label>
        </div>

        <div className="row-actions" style={{ marginTop: "0.6rem" }}>
          {!running ? (
            <button
              type="button"
              className="btn btn--accent"
              disabled={!nodeId}
              onClick={() => void runSweep()}
            >
              <Play size={13} aria-hidden="true" /> Run Long-Context Sweep
            </button>
          ) : (
            <button type="button" className="btn btn--err" onClick={() => void cancelSweep()}>
              <Square size={13} aria-hidden="true" /> Cancel Sweep
            </button>
          )}
          {report && (
            <button type="button" className="btn btn--sm" onClick={exportJson}>
              <Download size={12} aria-hidden="true" /> Export Receipt JSON
            </button>
          )}
          {applyNotice && <span className="pill pill--ok">{applyNotice}</span>}
        </div>
      </div>

      <div className="bkv-view-tabs">
        <div className="bkv-mode-tabs" role="tablist" aria-label="Benchmark visual view">
          <button
            type="button"
            role="tab"
            aria-selected={viewMode === "all"}
            className={`btn btn--sm ${viewMode === "all" ? "btn--accent" : "btn--ghost"}`}
            onClick={() => setViewMode("all")}
          >
            All Views
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={viewMode === "live"}
            className={`btn btn--sm ${viewMode === "live" ? "btn--accent" : "btn--ghost"}`}
            onClick={() => setViewMode("live")}
          >
            Live Telemetry &amp; VRAM Cliff
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={viewMode === "curves"}
            className={`btn btn--sm ${viewMode === "curves" ? "btn--accent" : "btn--ghost"}`}
            onClick={() => setViewMode("curves")}
          >
            Scaling &amp; Break-Even Curves
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={viewMode === "matrix"}
            className={`btn btn--sm ${viewMode === "matrix" ? "btn--accent" : "btn--ghost"}`}
            onClick={() => setViewMode("matrix")}
          >
            Decision Matrix
          </button>
        </div>
      </div>

      <KvBenchVisuals
        viewMode={viewMode}
        phaseLabel={phaseLabel}
        vramSamples={vramSamples}
        rungs={rungs}
        profiles={profiles}
        report={report}
        onApplyWinningConfig={(p) => void applyWinningConfig(p)}
      />

      <div className="snippet-card">
        <div className="snippet-card__head">
          <span className="muted">CLI Equivalent (Animated TrueColor TUI + Receipt Export)</span>
          <button
            type="button"
            className="btn btn--sm"
            onClick={() => void copyText("bkv-cli", cliCmd)}
          >
            {copiedKey === "bkv-cli" ? <Check size={12} /> : <Copy size={12} />}
            {copiedKey === "bkv-cli" ? "Copied" : "Copy"}
          </button>
        </div>
        <pre className="snippet-pre">
          <code>{cliCmd}</code>
        </pre>
      </div>

      {history.length > 0 && (
        <div className="settings-subcard">
          <strong>Saved Long-Context Runs ({history.length})</strong>
          <div className="probe-list">
            {history.slice(0, 6).map((h) => (
              <div key={h.id} className="probe-row">
                <code>{h.id}</code>
                <span className="muted">
                  {h.node_id} · {h.preset} · {h.rungs.length} rung(s)
                </span>
                {h.recommended_recipe && <span className="pill pill--ok">{h.recommended_recipe}</span>}
                <button
                  type="button"
                  className="btn btn--sm btn--ghost"
                  style={{ marginInlineStart: "auto" }}
                  onClick={() => {
                    setReport(h);
                    setRungs(h.rungs);
                    setProfiles(h.profiles);
                    setPhaseLabel("LOADED RECEIPT");
                  }}
                >
                  Inspect
                </button>
              </div>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}
