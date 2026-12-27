import { useCallback, useEffect, useRef, useState } from "react";
import { Copy, Download, RefreshCw, RotateCcw, Server, Terminal } from "lucide-react";
import { ConfirmDialog } from "../ConfirmDialog";
import type {
  ServiceRestartResponse,
  SystemLogResponse,
  SystemLogTarget,
  SystemServicesResponse,
  SystemServiceTarget
} from "../../types";

const LOG_TARGETS: { id: SystemLogTarget; label: string }[] = [
  { id: "agent", label: "Agent" },
  { id: "router", label: "Router" },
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
  onNotice,
  onError
}: {
  onNotice?: (msg: string) => void;
  onError?: (msg: string | null) => void;
}) {
  const [services, setServices] = useState<SystemServicesResponse | null>(null);
  const [servicesLoading, setServicesLoading] = useState(false);
  const [restartingTarget, setRestartingTarget] = useState<SystemServiceTarget | null>(null);
  const [confirmRestart, setConfirmRestart] = useState<SystemServiceTarget | null>(null);

  const [logTarget, setLogTarget] = useState<SystemLogTarget>("agent");
  const [tail, setTail] = useState<number>(200);
  const [filterText, setFilterText] = useState("");
  const [autoRefresh, setAutoRefresh] = useState(false);
  const [logData, setLogData] = useState<SystemLogResponse | null>(null);
  const [logsLoading, setLogsLoading] = useState(false);
  const viewportRef = useRef<HTMLPreElement | null>(null);
  const stickBottomRef = useRef(true);

  const fetchServices = useCallback(async () => {
    setServicesLoading(true);
    try {
      const res = await fetch("/api/system/services");
      if (res.ok) {
        const body = (await res.json()) as Partial<SystemServicesResponse>;
        if (body && Array.isArray(body.services)) {
          setServices({
            platform: body.platform ?? "",
            manager: body.manager ?? "none",
            services: body.services
          });
        }
      }
    } catch {
      onError?.("Failed to load background service status");
    } finally {
      setServicesLoading(false);
    }
  }, [onError]);

  const fetchLogs = useCallback(
    async (tgt: SystemLogTarget = logTarget, lines: number = tail) => {
      setLogsLoading(true);
      try {
        const res = await fetch(`/api/system/logs?target=${encodeURIComponent(tgt)}&tail=${lines}`);
        if (res.ok) {
          setLogData((await res.json()) as SystemLogResponse);
        }
      } catch {
        onError?.("Failed to load system logs");
      } finally {
        setLogsLoading(false);
      }
    },
    [logTarget, tail, onError]
  );

  useEffect(() => {
    void fetchServices();
    void fetchLogs(logTarget, tail);
  }, [fetchServices, fetchLogs, logTarget, tail]);

  useEffect(() => {
    if (!autoRefresh) return undefined;
    const id = window.setInterval(() => {
      void fetchLogs(logTarget, tail);
    }, 3000);
    return () => window.clearInterval(id);
  }, [autoRefresh, fetchLogs, logTarget, tail]);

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
      const res = await fetch(`/api/system/services/${target}/restart`, { method: "POST" });
      const body = (await res.json()) as ServiceRestartResponse & { detail?: string };
      if (!res.ok || !body.ok) {
        onError?.(body.message || body.detail || `Failed to restart ${target}`);
      } else {
        onNotice?.(body.message || `Restarted ${target}`);
      }
      await fetchServices();
    } catch {
      onError?.(`Network error restarting ${target}`);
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
      onNotice?.(`Copied ${filteredLines.length} log line(s)`);
    } catch {
      onError?.("Clipboard copy failed");
    }
  };

  const handleDownloadLogs = () => {
    const blob = new Blob([filteredLines.join("\n") + "\n"], { type: "text/plain;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `splitch-${logTarget}.log`;
    a.click();
    URL.revokeObjectURL(url);
  };

  return (
    <>
      <div className="panel sysops-card">
        <div className="panel-head">
          <h3>
            <Server size={15} aria-hidden="true" /> Background Services
          </h3>
          <div className="sysops-head-actions">
            {services && (
              <span className="cap-tag">{MANAGER_LABELS[services.manager]}</span>
            )}
            <button
              type="button"
              className="btn btn--ghost btn--sm"
              onClick={() => void fetchServices()}
              disabled={servicesLoading}
              aria-label="Refresh service status"
            >
              <RefreshCw size={13} className={servicesLoading ? "spin" : ""} aria-hidden="true" /> Refresh
            </button>
          </div>
        </div>

        {!services || (services.services ?? []).length === 0 ? (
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
                      <code className="code-truncate" title={svc.unit}>{svc.unit}</code>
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
                        onClick={() => {
                          if (svc.target === "router") setConfirmRestart("router");
                          else void executeRestart(svc.target);
                        }}
                        aria-label={`Restart ${svc.target} service`}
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

      <div className="panel sysops-card">
        <div className="panel-head">
          <h3>
            <Terminal size={15} aria-hidden="true" /> System Logs
          </h3>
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
            {LOG_TARGETS.map((t) => (
              <button
                key={t.id}
                type="button"
                className={`btn btn--sm ${logTarget === t.id ? "btn--primary" : "btn--ghost"}`}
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
            onClick={() => void fetchLogs(logTarget, tail)}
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
          {!logData || !logData.exists
            ? `No log file found for '${logTarget}' yet (${logData?.path ?? "unknown path"}).`
            : filteredLines.length === 0
              ? "No log lines match the current filter."
              : filteredLines.join("\n")}
        </pre>

        {logData && (
          <div className="muted sysops-log-meta">
            Source: <code>{logData.source}</code> · Showing {filteredLines.length} of{" "}
            {logData.total_lines} line(s)
          </div>
        )}
      </div>

      {confirmRestart === "router" && (
        <ConfirmDialog
          pending={{
            title: "Restart Splitch Router?",
            message:
              "Restarting the router temporarily disconnects active chats and SSE streams until it comes back online.",
            confirmLabel: "Restart Router",
            danger: false,
            onConfirm: () => executeRestart("router")
          }}
          onClose={() => setConfirmRestart(null)}
        />
      )}
    </>
  );
}
