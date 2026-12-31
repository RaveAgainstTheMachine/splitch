import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Copy, Download, RefreshCw, RotateCcw, Server, Terminal } from "lucide-react";
import { ConfirmDialog } from "../ConfirmDialog";
import { SettingsSectionHeader } from "./SettingsSectionHeader";
import type {
  DashboardSnapshot,
  ServiceRestartResponse,
  SystemLogResponse,
  SystemLogTarget,
  SystemServicesResponse,
  SystemServiceTarget
} from "../../types";

const ROUTER_HOST_ID = "__router__";

const ROUTER_LOG_TARGETS: { id: SystemLogTarget; label: string }[] = [
  { id: "agent", label: "Agent" },
  { id: "router", label: "Router" },
  { id: "llama", label: "llama-server" },
  { id: "tray", label: "Tray" }
];

const NODE_LOG_TARGETS: { id: SystemLogTarget; label: string }[] = [
  { id: "agent", label: "Agent" },
  { id: "llama", label: "llama-server" },
  { id: "tray", label: "Tray" }
];

const MANAGER_LABELS: Record<SystemServicesResponse["manager"], string> = {
  systemd: "systemd --user",
  launchd: "macOS launchd",
  task_scheduler: "Windows Task Scheduler",
  none: "Foreground / Manual"
};

export function SystemLogsServicesPane({
  snapshot,
  routerHostLabel,
  onNotice,
  onError
}: {
  snapshot?: DashboardSnapshot | null;
  routerHostLabel?: string;
  onNotice?: (msg: string) => void;
  onError?: (msg: string | null) => void;
}) {
  const [selectedHost, setSelectedHost] = useState<string>(ROUTER_HOST_ID);
  const [services, setServices] = useState<SystemServicesResponse | null>(null);
  const [servicesLoading, setServicesLoading] = useState(false);
  const [servicesError, setServicesError] = useState<string | null>(null);
  const [restartingTarget, setRestartingTarget] = useState<SystemServiceTarget | null>(null);
  const [confirmRestart, setConfirmRestart] = useState<SystemServiceTarget | null>(null);

  const [logTarget, setLogTarget] = useState<SystemLogTarget>("agent");
  const [tail, setTail] = useState<number>(200);
  const [filterText, setFilterText] = useState("");
  const [autoRefresh, setAutoRefresh] = useState(false);
  const [logData, setLogData] = useState<SystemLogResponse | null>(null);
  const [logsLoading, setLogsLoading] = useState(false);
  const [logsError, setLogsError] = useState<string | null>(null);
  const viewportRef = useRef<HTMLPreElement | null>(null);
  const stickBottomRef = useRef(true);

  const isRouterHost = selectedHost === ROUTER_HOST_ID;
  const availableNodes = useMemo(() => snapshot?.nodes ?? [], [snapshot?.nodes]);
  const selectedNode = useMemo(
    () => availableNodes.find((n) => n.node_id === selectedHost) ?? null,
    [availableNodes, selectedHost]
  );

  const effectiveRouterLabel =
    routerHostLabel || services?.host_label || logData?.host_label || "router";
  const effectiveHostLabel = isRouterHost
    ? effectiveRouterLabel
    : selectedNode?.display_name || services?.host_label || selectedHost;

  const logTargets = isRouterHost ? ROUTER_LOG_TARGETS : NODE_LOG_TARGETS;

  useEffect(() => {
    if (!isRouterHost && logTarget === "router") {
      setLogTarget("agent");
    }
  }, [isRouterHost, logTarget]);

  const hostQuerySuffix = (hostId: string) =>
    hostId === ROUTER_HOST_ID ? "" : `node_id=${encodeURIComponent(hostId)}`;

  const fetchServices = useCallback(
    async (hostId: string = selectedHost) => {
      setServicesLoading(true);
      setServicesError(null);
      try {
        const qs = hostQuerySuffix(hostId);
        const res = await fetch(`/api/system/services${qs ? `?${qs}` : ""}`);
        if (!res.ok) {
          const errBody = (await res.json().catch(() => ({}))) as { detail?: string };
          setServices(null);
          setServicesError(errBody.detail || `HTTP ${res.status}`);
          return;
        }
        const body = (await res.json()) as Partial<SystemServicesResponse>;
        if (body && Array.isArray(body.services)) {
          setServices({
            platform: body.platform ?? "",
            manager: body.manager ?? "none",
            services: body.services,
            host_label: body.host_label,
            node_id: body.node_id,
            scope: body.scope
          });
        }
      } catch {
        setServicesError("Failed to load background service status");
        onError?.("Failed to load background service status");
      } finally {
        setServicesLoading(false);
      }
    },
    [selectedHost, onError]
  );

  const fetchLogs = useCallback(
    async (
      hostId: string = selectedHost,
      tgt: SystemLogTarget = logTarget,
      lines: number = tail
    ) => {
      const effectiveTgt = hostId !== ROUTER_HOST_ID && tgt === "router" ? "agent" : tgt;
      setLogsLoading(true);
      setLogsError(null);
      try {
        const params = new URLSearchParams({ target: effectiveTgt, tail: String(lines) });
        if (hostId !== ROUTER_HOST_ID) params.set("node_id", hostId);
        const res = await fetch(`/api/system/logs?${params.toString()}`);
        if (!res.ok) {
          const errBody = (await res.json().catch(() => ({}))) as { detail?: string };
          setLogData(null);
          setLogsError(errBody.detail || `HTTP ${res.status}`);
          return;
        }
        setLogData((await res.json()) as SystemLogResponse);
      } catch {
        setLogsError("Failed to load system logs");
        onError?.("Failed to load system logs");
      } finally {
        setLogsLoading(false);
      }
    },
    [selectedHost, logTarget, tail, onError]
  );

  useEffect(() => {
    void fetchServices(selectedHost);
    void fetchLogs(selectedHost, logTarget, tail);
  }, [fetchServices, fetchLogs, selectedHost, logTarget, tail]);

  useEffect(() => {
    if (!autoRefresh) return undefined;
    const id = window.setInterval(() => {
      void fetchLogs(selectedHost, logTarget, tail);
    }, 3000);
    return () => window.clearInterval(id);
  }, [autoRefresh, fetchLogs, selectedHost, logTarget, tail]);

  useEffect(() => {
    const el = viewportRef.current;
    if (el && stickBottomRef.current) {
      el.scrollTop = el.scrollHeight;
    }
  }, [logData]);

  const handleViewportScroll = () => {
    const el = viewportRef.current;
    if (!el) return;
    stickBottomRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 48;
  };

  const executeRestart = async (target: SystemServiceTarget) => {
    setConfirmRestart(null);
    setRestartingTarget(target);
    onError?.(null);
    try {
      const qs = hostQuerySuffix(selectedHost);
      const res = await fetch(`/api/system/services/${target}/restart${qs ? `?${qs}` : ""}`, {
        method: "POST"
      });
      const body = (await res.json().catch(() => ({}))) as ServiceRestartResponse & {
        detail?: string;
      };
      if (!res.ok || !body.ok) {
        onError?.(body.message || body.detail || `Failed to restart ${target} on ${effectiveHostLabel}`);
      } else {
        onNotice?.(body.message || `Restarted ${target} on ${effectiveHostLabel}`);
      }
      await fetchServices(selectedHost);
    } catch {
      onError?.(`Network error restarting ${target} on ${effectiveHostLabel}`);
    } finally {
      setRestartingTarget(null);
    }
  };

  const filteredLines = (logData?.lines ?? []).filter((line) =>
    filterText.trim() ? line.toLowerCase().includes(filterText.trim().toLowerCase()) : true
  );

  const handleCopyLogs = async () => {
    try {
      await navigator.clipboard.writeText(filteredLines.join("\n"));
      onNotice?.(`Copied ${filteredLines.length} log line(s) from ${effectiveHostLabel}`);
    } catch {
      onError?.("Clipboard copy failed");
    }
  };

  const handleDownloadLogs = () => {
    const blob = new Blob([filteredLines.join("\n") + "\n"], { type: "text/plain;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    const hostSlug = isRouterHost ? "router" : selectedHost;
    a.download = `splitch-${hostSlug}-${logTarget}.log`;
    a.click();
    URL.revokeObjectURL(url);
  };

  return (
    <div className="settings-stack">
      <SettingsSectionHeader
        title="Services & Logs"
        description="Inspect and restart background services or tail redacted logs for the router host or any node."
        scope={isRouterHost ? "router" : "node"}
        scopeLabel={
          isRouterHost
            ? `ROUTER HOST · ${effectiveRouterLabel}`
            : `NODE · ${effectiveHostLabel}`
        }
      />

      <div className="settings-host-switcher" role="tablist" aria-label="Target host">
        <button
          type="button"
          role="tab"
          aria-selected={isRouterHost}
          className={`btn btn--sm ${isRouterHost ? "btn--accent" : "btn--ghost"}`}
          onClick={() => setSelectedHost(ROUTER_HOST_ID)}
        >
          <span className="status-dot status-dot--ok" aria-hidden="true" />
          Router Host ({effectiveRouterLabel})
        </button>
        {availableNodes.map((n) => (
          <button
            key={n.node_id}
            type="button"
            role="tab"
            aria-selected={selectedHost === n.node_id}
            className={`btn btn--sm ${selectedHost === n.node_id ? "btn--accent" : "btn--ghost"}`}
            onClick={() => setSelectedHost(n.node_id)}
            title={`${n.display_name} (${n.node_id})`}
          >
            <span
              className={`status-dot ${n.online ? "status-dot--ok" : "status-dot--offline"}`}
              aria-hidden="true"
            />
            {n.display_name} ({n.node_id})
          </button>
        ))}
      </div>

      <div className="settings-subcard settings-stack">
        <div className="panel-head panel-head--wrap">
          <strong>
            <Server size={14} aria-hidden="true" /> Background Services — {effectiveHostLabel}
          </strong>
          <div className="sysops-head-actions">
            {services && <span className="cap-tag">{MANAGER_LABELS[services.manager]}</span>}
            <button
              type="button"
              className="btn btn--ghost btn--sm"
              onClick={() => void fetchServices(selectedHost)}
              disabled={servicesLoading}
              aria-label="Refresh service status"
            >
              <RefreshCw size={13} className={servicesLoading ? "spin" : ""} aria-hidden="true" />{" "}
              Refresh
            </button>
          </div>
        </div>

        {servicesError ? (
          <p className="muted sysops-empty">{servicesError}</p>
        ) : !services || (services.services ?? []).length === 0 ? (
          <p className="muted sysops-empty">
            No OS service manager detected on this host (running in foreground mode).
          </p>
        ) : (
          <div className="table-wrapper table-wrapper--fit">
            <table className="sysops-table">
              <colgroup>
                <col className="sysops-col-service" />
                <col className="sysops-col-unit" />
                <col className="sysops-col-status" />
                <col className="sysops-col-action" />
              </colgroup>
              <thead>
                <tr>
                  <th scope="col">Service</th>
                  <th scope="col">Unit / Task</th>
                  <th scope="col">Status</th>
                  <th scope="col">Action</th>
                </tr>
              </thead>
              <tbody>
                {services.services.map((svc) => (
                  <tr key={svc.target}>
                    <td>
                      <strong>{svc.target === "llama" ? "llama-server" : svc.target}</strong>
                    </td>
                    <td>
                      <code className="code-truncate" title={svc.unit}>
                        {svc.unit}
                      </code>
                    </td>
                    <td>
                      <span
                        className={`pill ${
                          svc.active ? "pill--ok" : svc.installed ? "pill--warn" : ""
                        }`}
                      >
                        {svc.status_text}
                      </span>
                    </td>
                    <td>
                      <button
                        type="button"
                        className="btn btn--ghost btn--sm"
                        disabled={restartingTarget !== null}
                        onClick={() => setConfirmRestart(svc.target)}
                        aria-label={`Restart ${svc.target} service on ${effectiveHostLabel}`}
                      >
                        <RotateCcw size={12} aria-hidden="true" />
                        {restartingTarget === svc.target ? "Restarting…" : "Restart"}
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>

      <div className="settings-subcard settings-stack">
        <div className="panel-head panel-head--wrap">
          <strong>
            <Terminal size={14} aria-hidden="true" /> System Logs — {effectiveHostLabel}
          </strong>
          <div className="sysops-head-actions">
            <span className="cap-tag">Secrets redacted</span>
            <label className="sysops-toggle">
              <input
                type="checkbox"
                checked={autoRefresh}
                onChange={(e) => setAutoRefresh(e.target.checked)}
              />
              <span>Auto-refresh (3s)</span>
            </label>
          </div>
        </div>

        <div className="sysops-toolbar">
          <div className="sysops-target-group" role="group" aria-label="Log target">
            {logTargets.map((t) => (
              <button
                key={t.id}
                type="button"
                className={`btn btn--sm ${logTarget === t.id ? "btn--accent" : "btn--ghost"}`}
                onClick={() => setLogTarget(t.id)}
              >
                {t.label}
              </button>
            ))}
          </div>

          <select
            value={tail}
            onChange={(e) => setTail(Number(e.target.value))}
            aria-label="Log line limit"
            className="sysops-select"
          >
            <option value={100}>100 lines</option>
            <option value={200}>200 lines</option>
            <option value={500}>500 lines</option>
          </select>

          <input
            type="search"
            value={filterText}
            onChange={(e) => setFilterText(e.target.value)}
            placeholder="Filter log lines…"
            aria-label="Filter log lines"
            className="sysops-filter"
          />

          <button
            type="button"
            className="btn btn--ghost btn--sm"
            onClick={() => void fetchLogs(selectedHost, logTarget, tail)}
            disabled={logsLoading}
            aria-label="Refresh logs"
          >
            <RefreshCw size={13} className={logsLoading ? "spin" : ""} aria-hidden="true" />
          </button>
          <button
            type="button"
            className="btn btn--ghost btn--sm"
            onClick={() => void handleCopyLogs()}
            disabled={filteredLines.length === 0}
            aria-label="Copy visible logs"
          >
            <Copy size={13} aria-hidden="true" />
          </button>
          <button
            type="button"
            className="btn btn--ghost btn--sm"
            onClick={handleDownloadLogs}
            disabled={filteredLines.length === 0}
            aria-label="Download visible logs"
          >
            <Download size={13} aria-hidden="true" />
          </button>
        </div>

        <pre
          ref={viewportRef}
          onScroll={handleViewportScroll}
          className="sysops-log-viewport"
          aria-live="polite"
        >
          {logsError
            ? logsError
            : !logData || !logData.exists
              ? `No log file found for '${logTarget}' on ${effectiveHostLabel} (${logData?.path ?? "unknown path"}).`
              : filteredLines.length === 0
                ? "No log lines match the current filter."
                : filteredLines.join("\n")}
        </pre>

        {logData && (
          <div className="muted sysops-log-meta">
            Host: <code>{logData.host_label || effectiveHostLabel}</code> · Source:{" "}
            <code>{logData.source}</code> · Showing {filteredLines.length} of {logData.total_lines}{" "}
            line(s)
          </div>
        )}
      </div>

      {confirmRestart !== null && (
        <ConfirmDialog
          pending={{
            title: `Restart ${confirmRestart === "llama" ? "llama-server" : confirmRestart} on ${effectiveHostLabel}?`,
            message:
              confirmRestart === "router"
                ? "Restarting the router temporarily disconnects active chats and SSE streams until it comes back online."
                : `Restarting ${confirmRestart} on ${effectiveHostLabel} briefly interrupts requests routed to this host.`,
            confirmLabel: `Restart ${confirmRestart === "llama" ? "llama-server" : confirmRestart}`,
            danger: false,
            onConfirm: () => executeRestart(confirmRestart)
          }}
          onClose={() => setConfirmRestart(null)}
        />
      )}
    </div>
  );
}
