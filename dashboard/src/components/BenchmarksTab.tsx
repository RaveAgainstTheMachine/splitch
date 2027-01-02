import { useMemo, useState } from "react";
import { Gauge } from "lucide-react";
import type { DashboardSnapshot } from "../types";
import { BenchmarksPane } from "./settings/BenchmarksPane";

export function BenchmarksTab({
  snapshot,
  onStatusRefresh,
  onError
}: {
  snapshot: DashboardSnapshot | null;
  onStatusRefresh: () => Promise<void>;
  onError: (msg: string | null) => void;
}) {
  const [copiedKey, setCopiedKey] = useState<string | null>(null);
  const [localError, setLocalError] = useState<string | null>(null);

  const effectiveOrigin =
    typeof window !== "undefined" ? window.location.origin : "https://127.0.0.1:8080";

  const availableModels = useMemo(() => {
    const set = new Set<string>(["auto"]);
    for (const a of snapshot?.aliases ?? []) {
      if (a.alias) set.add(a.alias);
    }
    for (const n of snapshot?.nodes ?? []) {
      for (const m of [
        ...(n.telemetry?.models ?? []),
        ...(n.telemetry?.mlx_models ?? []),
        ...(n.telemetry?.strata_models ?? [])
      ]) {
        if (m.id) set.add(`${n.node_id}/${m.id}`);
      }
    }
    return Array.from(set);
  }, [snapshot]);

  const copyText = async (key: string, text: string) => {
    try {
      await navigator.clipboard.writeText(text);
      setCopiedKey(key);
      window.setTimeout(() => setCopiedKey((cur) => (cur === key ? null : cur)), 1800);
    } catch {
      // ignore clipboard errors in headless/unfocused contexts
    }
  };

  const handleLocalError = (msg: string | null) => {
    setLocalError(msg);
    onError(msg);
  };

  return (
    <section className="panel" aria-label="Cluster Benchmarks">
      <div className="panel-head">
        <div>
          <h2 style={{ margin: 0, display: "flex", alignItems: "center", gap: "0.45rem" }}>
            <Gauge size={16} aria-hidden="true" />
            Benchmarks &amp; Long-Context KV Profiler
          </h2>
          <p className="muted" style={{ margin: "0.2rem 0 0", fontSize: "0.8rem" }}>
            Full-width profiling workbench for cluster throughput, 8k–1M context ceilings, KV cache
            compression shootouts, and cold NVMe resume proofs.
          </p>
        </div>
      </div>

      {localError && (
        <div className="alert-banner alert-banner--err" role="alert">
          {localError}
        </div>
      )}

      <BenchmarksPane
        availableModels={availableModels}
        effectiveOrigin={effectiveOrigin}
        copiedKey={copiedKey}
        copyText={copyText}
        onStatusRefresh={onStatusRefresh}
        onLocalError={handleLocalError}
        snapshot={snapshot}
      />
    </section>
  );
}
