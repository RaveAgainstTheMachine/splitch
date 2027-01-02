import { useEffect, useRef, useState } from "react";
import { Cpu, Download, ExternalLink, RefreshCw, RotateCcw } from "lucide-react";
import type {
  ClusterUpdateJob,
  DashboardSnapshot,
  DesktopConfigView,
  DoctorReport,
  EngineStatus,
  NodeUpdateStepStatus,
  RuntimeSettings,
  UpdateStatus
} from "../../types";

function stepPillClass(status: NodeUpdateStepStatus): string {
  if (status === "done") return "pill--ok";
  if (status === "updating" || status === "restarting") return "pill--accent";
  if (status === "rolled_back") return "pill--warn";
  if (status === "failed") return "pill--err";
  return "";
}

function stepLabel(status: NodeUpdateStepStatus): string {
  switch (status) {
    case "pending":
      return "Pending";
    case "updating":
      return "Updating…";
    case "restarting":
      return "Restarting…";
    case "done":
      return "Done";
    case "rolled_back":
      return "Rolled back";
    case "failed":
      return "Failed";
  }
}

export function buildReportBugUrl(version: string, platform: string, engine: string): string {
  const cleanVer = version.trim()
    ? version.trim().startsWith("v")
      ? version.trim()
      : `v${version.trim()}`
    : "";
  const lowPlat = (platform || "").toLowerCase();
  let normOs = "Other";
  if (lowPlat.includes("linux")) normOs = "Linux";
  else if (lowPlat.includes("darwin") || lowPlat.includes("mac")) normOs = "macOS (Apple Silicon)";
  else if (lowPlat.includes("win")) normOs = "Windows 11";
  const lowEng = (engine || "").trim().toLowerCase();
  let normEngine = "Other";
  if (lowEng.includes("ollama")) normEngine = "Ollama";
  else if (lowEng.includes("llama")) normEngine = "llama.cpp";
  else if (lowEng.includes("mlx")) normEngine = "mlx-lm";
  else if (lowEng.includes("strata")) normEngine = "Strata";
  else if (lowEng.includes("sd")) normEngine = "sd.cpp";
  else if (lowEng.includes("comfy")) normEngine = "ComfyUI";
  const params = new URLSearchParams({
    template: "bug_report.yml",
    ...(cleanVer ? { version: cleanVer } : {}),
    os: normOs,
    engine: normEngine
  });
  return `https://github.com/RaveAgainstTheMachine/splitch/issues/new?${params.toString()}`;
}

export interface ClusterUpdatesPaneProps {
  settings: RuntimeSettings;
  setSettings: React.Dispatch<React.SetStateAction<RuntimeSettings | null>>;
  snapshot: DashboardSnapshot | null;
  doctor: DoctorReport | null;
  engineStatus: EngineStatus | null;
  updateStatus: UpdateStatus | null;
  desktopCfg: DesktopConfigView | null;
  setDesktopCfg: React.Dispatch<React.SetStateAction<DesktopConfigView | null>>;
  clusterJob: ClusterUpdateJob | null;
  setClusterJob: React.Dispatch<React.SetStateAction<ClusterUpdateJob | null>>;
  loadingSys: boolean;
  checkingUpdates: boolean;
  engineChannel: "tested" | "latest";
  updateBranch?: "main" | "dev";
  loadSystemDiagnostics: (
    checkRemote?: boolean,
    channelOverride?: "tested" | "latest",
    branchOverride?: "main" | "dev"
  ) => Promise<void>;
  onSavedNotice?: (msg: string) => void;
  onLocalError?: (msg: string | null) => void;
}

export function ClusterUpdatesPane({
  settings,
  setSettings,
  snapshot,
  doctor,
  engineStatus,
  updateStatus,
  desktopCfg,
  setDesktopCfg,
  clusterJob,
  setClusterJob,
  loadingSys,
  checkingUpdates,
  engineChannel,
  updateBranch = "main",
  loadSystemDiagnostics,
  onSavedNotice,
  onLocalError
}: ClusterUpdatesPaneProps) {
  const [desktopBusy, setDesktopBusy] = useState(false);
  const [showSplitchChanges, setShowSplitchChanges] = useState(false);
  const [withEngine, setWithEngine] = useState(false);
  const [confirmAction, setConfirmAction] = useState<"update" | "rollback" | null>(null);
  const [startingJob, setStartingJob] = useState(false);
  const [reconnecting, setReconnecting] = useState(false);
  const [selectedBackend, setSelectedBackend] = useState<string>("auto");
  const [switchingBackend, setSwitchingBackend] = useState(false);
  const [backendNotice, setBackendNotice] = useState<string | null>(null);
  const pollTimerRef = useRef<number | null>(null);
  const healthTimerRef = useRef<number | null>(null);

  const clearTimers = () => {
    if (pollTimerRef.current !== null) {
      window.clearInterval(pollTimerRef.current);
      pollTimerRef.current = null;
    }
    if (healthTimerRef.current !== null) {
      window.clearInterval(healthTimerRef.current);
      healthTimerRef.current = null;
    }
  };

  useEffect(() => {
    return clearTimers;
  }, []);

  const startHealthReconnect = () => {
    setReconnecting(true);
    if (healthTimerRef.current !== null) return;
    window.setTimeout(() => {
      healthTimerRef.current = window.setInterval(async () => {
        try {
          const res = await fetch("/health", { cache: "no-store" });
          if (res.ok) {
            clearTimers();
            window.location.reload();
          }
        } catch {
          // still restarting
        }
      }, 1500);
    }, 2000);
  };

  const startPollingJob = () => {
    if (pollTimerRef.current !== null) window.clearInterval(pollTimerRef.current);
    const pollStartedAt = Date.now();
    pollTimerRef.current = window.setInterval(async () => {
      try {
        const res = await fetch("/api/system/update-cluster/status", { cache: "no-store" });
        if (!res.ok) return;
        const job = (await res.json()) as ClusterUpdateJob;
        setClusterJob(job);
        const workersStillRestarting =
          job.status === "done" &&
          job.nodes.some((n) => n.node_id !== "router" && n.status === "restarting") &&
          Date.now() - pollStartedAt < 30000;
        if (job.status !== "running" && !workersStillRestarting) {
          if (pollTimerRef.current !== null) {
            window.clearInterval(pollTimerRef.current);
            pollTimerRef.current = null;
          }
          if (job.router_restarting || job.status === "restarting") {
            startHealthReconnect();
          } else {
            void loadSystemDiagnostics(false);
          }
        }
      } catch {
        // Router may already be restarting
        if (pollTimerRef.current !== null) {
          window.clearInterval(pollTimerRef.current);
          pollTimerRef.current = null;
        }
        startHealthReconnect();
      }
    }, 1200);
  };

  const triggerClusterAction = async (action: "update" | "rollback") => {
    setStartingJob(true);
    setConfirmAction(null);
    onLocalError?.(null);
    try {
      const endpoint =
        action === "update" ? "/api/system/update-cluster" : "/api/system/rollback-cluster";
      const payload =
        action === "update"
          ? {
              with_engine: withEngine,
              engine_channel: engineChannel,
              branch: updateBranch,
              rollback_on_failure: true
            }
          : {};
      const res = await fetch(endpoint, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload)
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(body.detail || `HTTP ${res.status}`);
      }
      setClusterJob(body as ClusterUpdateJob);
      startPollingJob();
    } catch (err) {
      onLocalError?.(err instanceof Error ? err.message : `Cluster ${action} failed`);
    } finally {
      setStartingJob(false);
    }
  };

  const routerVersion = snapshot?.version || updateStatus?.version || "";
  const isJobRunning = clusterJob?.status === "running" || startingJob;

  return (
    <>
      {desktopCfg && (
        <div className="settings-subcard">
          <div className="panel-head">
            <strong>Desktop, Tray &amp; PWA Launcher</strong>
            <label className="inline-field">
              <span className="muted">Launch Mode</span>
              <select
                disabled={desktopBusy}
                value={desktopCfg.launch_mode}
                onChange={async (e) => {
                  const launch_mode = e.target.value as DesktopConfigView["launch_mode"];
                  setDesktopBusy(true);
                  try {
                    const res = await fetch("/api/desktop/config", {
                      method: "PATCH",
                      headers: { "Content-Type": "application/json" },
                      body: JSON.stringify({ launch_mode })
                    });
                    if (res.ok) {
                      setDesktopCfg((await res.json()) as DesktopConfigView);
                      onSavedNotice?.(`Launch mode set to ${launch_mode}`);
                    }
                  } finally {
                    setDesktopBusy(false);
                  }
                }}
              >
                <option value="app">App Window (Chromium --app / firefoxpwa)</option>
                <option value="firefoxpwa">Prefer PWAsForFirefox (firefoxpwa)</option>
                <option value="browser">Standard Browser Tab</option>
              </select>
            </label>
          </div>
          <div className="checkbox-row">
            <label className="gaming-toggle">
              <input
                type="checkbox"
                {...({ switch: "" } as Record<string, string>)}
                disabled={desktopBusy}
                checked={desktopCfg.auto_tray}
                onChange={async (e) => {
                  setDesktopBusy(true);
                  try {
                    const res = await fetch("/api/desktop/config", {
                      method: "PATCH",
                      headers: { "Content-Type": "application/json" },
                      body: JSON.stringify({ auto_tray: e.target.checked })
                    });
                    if (res.ok) setDesktopCfg((await res.json()) as DesktopConfigView);
                  } finally {
                    setDesktopBusy(false);
                  }
                }}
              />
              <span>Auto-start System Tray on Launch</span>
            </label>
            <label className="gaming-toggle">
              <input
                type="checkbox"
                {...({ switch: "" } as Record<string, string>)}
                disabled={desktopBusy}
                checked={desktopCfg.autostart}
                onChange={async (e) => {
                  setDesktopBusy(true);
                  try {
                    const res = await fetch("/api/desktop/config", {
                      method: "PATCH",
                      headers: { "Content-Type": "application/json" },
                      body: JSON.stringify({ autostart: e.target.checked })
                    });
                    if (res.ok) setDesktopCfg((await res.json()) as DesktopConfigView);
                  } finally {
                    setDesktopBusy(false);
                  }
                }}
              />
              <span>Start Tray on Login</span>
            </label>
            <label className="gaming-toggle">
              <input
                type="checkbox"
                {...({ switch: "" } as Record<string, string>)}
                disabled={desktopBusy}
                checked={desktopCfg.desktop_icon}
                onChange={async (e) => {
                  setDesktopBusy(true);
                  try {
                    const res = await fetch("/api/desktop/config", {
                      method: "PATCH",
                      headers: { "Content-Type": "application/json" },
                      body: JSON.stringify({ desktop_icon: e.target.checked })
                    });
                    if (res.ok) setDesktopCfg((await res.json()) as DesktopConfigView);
                  } finally {
                    setDesktopBusy(false);
                  }
                }}
              />
              <span>Desktop Shortcut Icon</span>
            </label>
          </div>
          <div className="row-actions">
            <button
              type="button"
              className="btn btn--sm"
              data-testid="recreate-shortcuts-btn"
              disabled={desktopBusy}
              onClick={async () => {
                setDesktopBusy(true);
                try {
                  const res = await fetch("/api/desktop/shortcuts/recreate", {
                    method: "POST"
                  });
                  if (res.ok) {
                    const data = (await res.json()) as {
                      created?: string[];
                      desktop_icon?: boolean;
                    };
                    setDesktopCfg((prev) => (prev ? { ...prev, desktop_icon: true } : prev));
                    const count = Array.isArray(data.created) ? data.created.length : 0;
                    onSavedNotice?.(
                      count > 0
                        ? `Recreated desktop shortcuts (${count} updated)`
                        : "Recreated desktop shortcuts"
                    );
                  } else {
                    const errBody = (await res.json().catch(() => ({}))) as { detail?: string };
                    onSavedNotice?.(errBody.detail || "Failed to recreate desktop shortcuts");
                  }
                } finally {
                  setDesktopBusy(false);
                }
              }}
            >
              Recreate Shortcuts
            </button>
          </div>
        </div>
      )}

      <div className="settings-subcard">
        <div className="panel-head">
          <strong>
            <Download size={13} aria-hidden="true" /> Software &amp; Engine Updates
          </strong>
          <div className="row-actions">
            <a
              href={buildReportBugUrl(
                routerVersion,
                engineStatus?.platform || "",
                snapshot?.nodes?.find((n) => n.online && n.telemetry?.engine)?.telemetry?.engine ||
                  ""
              )}
              target="_blank"
              rel="noopener noreferrer"
              className="btn btn--sm"
              title="Open pre-filled GitHub bug report (version, OS, and engine only)"
            >
              Report Bug <ExternalLink size={11} aria-hidden="true" />
            </a>
            <a
              href="https://github.com/RaveAgainstTheMachine/splitch/discussions"
              target="_blank"
              rel="noopener noreferrer"
              className="btn btn--sm"
            >
              Discussions <ExternalLink size={11} aria-hidden="true" />
            </a>
            <button
              type="button"
              className="btn btn--sm"
              disabled={checkingUpdates}
              onClick={() => void loadSystemDiagnostics(true)}
            >
              <RefreshCw size={12} aria-hidden="true" />
              {checkingUpdates ? "Checking GitHub…" : "Check for Updates"}
            </button>
          </div>
        </div>
        {updateStatus && (
          <div className="probe-list">
            <div className="probe-row">
              <span className="pill">Splitch v{updateStatus.version}</span>
              {updateStatus.local_sha && (
                <code>
                  {updateStatus.branch}@{updateStatus.local_sha}
                </code>
              )}
              <span
                className={`pill ${
                  updateStatus.error
                    ? "pill--warn"
                    : updateStatus.update_available
                      ? "pill--accent"
                      : "pill--ok"
                }`}
              >
                {updateStatus.error
                  ? updateStatus.error
                  : updateStatus.update_available
                    ? `${
                        updateStatus.remote_version ? `→ v${updateStatus.remote_version} · ` : ""
                      }${updateStatus.behind_count} commit(s) available`
                    : "Up to date"}
              </span>
              <a
                href="https://github.com/RaveAgainstTheMachine/splitch/releases"
                target="_blank"
                rel="noopener noreferrer"
                className="btn btn--sm"
              >
                Releases <ExternalLink size={11} aria-hidden="true" />
              </a>
              {updateStatus.recent_remote_commits.length > 0 && (
                <button
                  type="button"
                  className="btn btn--sm"
                  aria-expanded={showSplitchChanges}
                  onClick={() => setShowSplitchChanges((v) => !v)}
                >
                  {showSplitchChanges
                    ? "Hide changes"
                    : `View changes (${updateStatus.recent_remote_commits.length})`}
                </button>
              )}
            </div>
            {showSplitchChanges && updateStatus.recent_remote_commits.length > 0 && (
              <pre className="provision-log">{updateStatus.recent_remote_commits.join("\n")}</pre>
            )}
            {engineStatus?.components && engineStatus.components.length > 0 ? (
              engineStatus.components.map((c) => (
                <div key={c.id} className="probe-row">
                  <span className="muted">
                    {c.name}
                    {c.kind === "runtime" ? " (managed runtime)" : ""}
                  </span>
                  <code>
                    {c.current_version || "—"}
                    {c.latest_version && c.latest_version !== c.current_version
                      ? ` → ${c.latest_version}`
                      : ""}
                  </code>
                  <span className={`pill ${c.update_available ? "pill--warn" : "pill--ok"}`}>
                    {c.update_available ? "Update available" : "Current"}
                  </span>
                  {c.release_url && (
                    <a
                      href={c.release_url}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="btn btn--sm"
                    >
                      Releases <ExternalLink size={11} aria-hidden="true" />
                    </a>
                  )}
                </div>
              ))
            ) : (
              engineStatus?.latest_llama_tag && (
                <div className="probe-row">
                  <span className="muted">llama.cpp upstream</span>
                  <code>{engineStatus.latest_llama_tag}</code>
                  <span
                    className={`pill ${engineStatus.update_available ? "pill--warn" : "pill--ok"}`}
                  >
                    {engineStatus.update_available ? "Update available" : "Current"}
                  </span>
                  <a
                    href={`https://github.com/ggml-org/llama.cpp/releases/tag/${engineStatus.latest_llama_tag}`}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="btn btn--sm"
                  >
                    Releases <ExternalLink size={11} aria-hidden="true" />
                  </a>
                </div>
              )
            )}
          </div>
        )}

        <div className="probe-list sec-probe-section">
          <div className="probe-row">
            <strong className="sec-section-title">Cluster Version Parity</strong>
          </div>
          <div className="probe-row">
            <span>Router</span>
            <code>{routerVersion ? `v${routerVersion}` : "—"}</code>
            <span className="pill pill--ok">Online</span>
          </div>
          {(snapshot?.nodes ?? []).map((n) => {
            const nodeVer = n.telemetry?.version || "";
            const isMatch = Boolean(nodeVer && routerVersion && nodeVer === routerVersion);
            return (
              <div key={n.node_id} className="probe-row">
                <span>{n.display_name}</span>
                <code>{nodeVer ? `v${nodeVer}` : "unknown"}</code>
                <span
                  className={`pill ${
                    !n.online ? "pill--err" : isMatch ? "pill--ok" : "pill--warn"
                  }`}
                >
                  {!n.online ? "Offline" : isMatch ? "In sync" : "Mismatch"}
                </span>
              </div>
            );
          })}
        </div>

        <div className="settings-stack sec-update-controls">
          <div className="row-actions row-actions--spaced">
            <label className="gaming-toggle">
              <input
                type="checkbox"
                checked={withEngine}
                disabled={isJobRunning}
                onChange={(e) => setWithEngine(e.target.checked)}
              />
              <span>
                Include installed engines &amp; runtimes (llama.cpp, sd.cpp, strata, mlx-lm, uv,
                Node.js)
              </span>
            </label>
            <label
              className="row-actions sec-channel-field"
              title="Switch cluster git updates between main (stable releases) and dev (pre-release beta builds)"
            >
              <span className="muted">Update branch</span>
              <select
                aria-label="Update branch"
                value={updateBranch}
                disabled={isJobRunning}
                onChange={(e) => {
                  const next: "main" | "dev" = e.target.value === "dev" ? "dev" : "main";
                  setSettings({ ...settings, update_branch: next });
                  void fetch("/api/settings", {
                    method: "PATCH",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ update_branch: next })
                  }).catch(() => {});
                  void loadSystemDiagnostics(true, undefined, next);
                }}
              >
                <option value="main">main (stable)</option>
                <option value="dev">dev (beta)</option>
              </select>
            </label>
            <label
              className="row-actions sec-channel-field"
              title="Tested pins updates to CI-verified engine releases; Latest tracks upstream releases with post-swap smoke checks and auto-rollback"
            >
              <span className="muted">Engine channel</span>
              <select
                aria-label="Engine channel"
                value={engineChannel}
                disabled={isJobRunning}
                onChange={(e) => {
                  const next = e.target.value === "latest" ? "latest" : "tested";
                  setSettings({ ...settings, engine_channel: next });
                  void fetch("/api/settings", {
                    method: "PATCH",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ engine_channel: next })
                  }).catch(() => {});
                  void loadSystemDiagnostics(true, next);
                }}
              >
                <option value="tested">Tested (recommended)</option>
                <option value="latest">Latest (bleeding edge)</option>
              </select>
            </label>
          </div>

          <div className="row-actions row-actions--wrap">
            <button
              type="button"
              className="btn btn--sm btn--accent"
              disabled={isJobRunning || reconnecting}
              onClick={() => setConfirmAction("update")}
            >
              <Download size={12} aria-hidden="true" />
              {isJobRunning && clusterJob?.action === "update"
                ? "Updating Cluster…"
                : "Update All Nodes"}
            </button>
            <button
              type="button"
              className="btn btn--sm"
              disabled={isJobRunning || reconnecting}
              onClick={() => setConfirmAction("rollback")}
            >
              <RotateCcw size={12} aria-hidden="true" />
              {isJobRunning && clusterJob?.action === "rollback"
                ? "Rolling Back…"
                : "Rollback Cluster"}
            </button>
          </div>

          {confirmAction && (
            <div className="probe-list sec-confirm-box">
              <div className="probe-row">
                <span>
                  {confirmAction === "update"
                    ? `Update all online worker nodes first, then the router on ${updateBranch} branch${withEngine ? ` (including installed engines on ${engineChannel} channel & managed runtimes)` : ""}? Services will briefly restart.`
                    : "Roll back all online worker nodes and the router to their previous git revision? Services will briefly restart."}
                </span>
              </div>
              <div className="row-actions">
                <button
                  type="button"
                  className="btn btn--sm btn--accent"
                  disabled={startingJob}
                  onClick={() => void triggerClusterAction(confirmAction)}
                >
                  {confirmAction === "update" ? "Confirm Update" : "Confirm Rollback"}
                </button>
                <button
                  type="button"
                  className="btn btn--sm"
                  onClick={() => setConfirmAction(null)}
                >
                  Cancel
                </button>
              </div>
            </div>
          )}

          {reconnecting && (
            <div className="probe-row">
              <span className="pill pill--accent">
                Router restarting — polling /health and reloading once online…
              </span>
            </div>
          )}

          {clusterJob && clusterJob.status !== "idle" && (
            <div className="probe-list sec-probe-section--tight">
              <div className="probe-row">
                <strong className="sec-section-title">
                  Last Cluster {clusterJob.action === "update" ? "Update" : "Rollback"}
                </strong>
                <span
                  className={`pill ${
                    clusterJob.status === "done"
                      ? "pill--ok"
                      : clusterJob.status === "running" || clusterJob.status === "restarting"
                        ? "pill--accent"
                        : clusterJob.status === "aborted"
                          ? "pill--warn"
                          : "pill--err"
                  }`}
                >
                  {clusterJob.status}
                </span>
                {clusterJob.rolled_back && <span className="pill pill--warn">Rolled back</span>}
              </div>
              {clusterJob.error && <div className="muted">{clusterJob.error}</div>}
              {clusterJob.nodes.map((nodeRes) => {
                const liveNode = (snapshot?.nodes ?? []).find((n) => n.node_id === nodeRes.node_id);
                const liveSynced = Boolean(
                  nodeRes.node_id !== "router" &&
                    nodeRes.status === "restarting" &&
                    nodeRes.ok &&
                    clusterJob.status === "done" &&
                    liveNode?.online &&
                    liveNode.telemetry?.version &&
                    routerVersion &&
                    liveNode.telemetry.version === routerVersion
                );
                const effectiveStatus: NodeUpdateStepStatus = liveSynced ? "done" : nodeRes.status;
                return (
                  <div key={nodeRes.node_id} className="probe-row">
                    <span>{nodeRes.display_name}</span>
                    {nodeRes.current_sha && <code>{nodeRes.current_sha}</code>}
                    <span className={`pill ${stepPillClass(effectiveStatus)}`}>
                      {stepLabel(effectiveStatus)}
                    </span>
                    {nodeRes.error && <span className="muted">{nodeRes.error}</span>}
                  </div>
                );
              })}
            </div>
          )}
        </div>
      </div>

      <div className="settings-subcard">
        <div className="panel-head">
          <strong>
            <Cpu size={13} aria-hidden="true" /> Router Host Diagnostics &amp; GPUs
          </strong>
          <button
            type="button"
            className="btn btn--sm"
            disabled={loadingSys}
            onClick={() => void loadSystemDiagnostics(false)}
          >
            <RefreshCw size={12} aria-hidden="true" />
            {loadingSys ? "Checking…" : "Refresh"}
          </button>
        </div>

        {engineStatus && (
          <div className="probe-list">
            <div className="probe-row">
              <span className="muted">Recommended Backend</span>
              <span className="pill pill--accent">{engineStatus.recommended_backend}</span>
              {engineStatus.installed_backend && (
                <span className="muted">
                  Installed: <code>{engineStatus.installed_backend}</code>
                </span>
              )}
              {engineStatus.cuda_version && (
                <span className="pill">CUDA {engineStatus.cuda_version}</span>
              )}
            </div>
            {engineStatus.backend_mismatch && (
              <div className="probe-row" data-testid="engine-backend-mismatch-banner">
                <span className="cap-tag cap-tag--warn">
                  Faster GPU backend available: installed {engineStatus.installed_backend},
                  recommended {engineStatus.recommended_backend}
                </span>
                <button
                  type="button"
                  className="btn btn--sm btn--accent"
                  data-testid="switch-recommended-backend-btn"
                  disabled={switchingBackend}
                  onClick={async () => {
                    setSwitchingBackend(true);
                    setBackendNotice(null);
                    try {
                      const res = await fetch("/api/system/engine/install", {
                        method: "POST",
                        headers: { "Content-Type": "application/json" },
                        body: JSON.stringify({
                          engine: "llama.cpp",
                          backend: engineStatus.recommended_backend,
                          force: true
                        })
                      });
                      const data = (await res.json().catch(() => ({}))) as {
                        ok?: boolean;
                        backend?: string;
                        current_tag?: string;
                        error?: string;
                        detail?: string;
                      };
                      if (res.ok && data.ok) {
                        const msg = `Switched llama.cpp backend to ${data.backend || engineStatus.recommended_backend}${data.current_tag ? ` (${data.current_tag})` : ""}`;
                        setBackendNotice(msg);
                        onSavedNotice?.(msg);
                        await loadSystemDiagnostics(false);
                      } else {
                        setBackendNotice(data.error || data.detail || "Failed to switch backend");
                      }
                    } finally {
                      setSwitchingBackend(false);
                    }
                  }}
                >
                  {switchingBackend
                    ? "Switching…"
                    : `Switch to ${engineStatus.recommended_backend}`}
                </button>
              </div>
            )}
            <div className="probe-row">
              <label className="inline-field">
                <span className="muted">Engine Backend</span>
                <select
                  aria-label="Engine Backend"
                  data-testid="engine-backend-select"
                  disabled={switchingBackend}
                  value={selectedBackend}
                  onChange={(e) => setSelectedBackend(e.target.value)}
                >
                  {(engineStatus.supported_backends && engineStatus.supported_backends.length > 0
                    ? engineStatus.supported_backends
                    : ["auto", "cuda", "rocm", "vulkan", "sycl", "metal", "cpu"]
                  ).map((b) => (
                    <option key={b} value={b}>
                      {b === "auto" ? `auto (${engineStatus.recommended_backend})` : b}
                    </option>
                  ))}
                </select>
              </label>
              <button
                type="button"
                className="btn btn--sm"
                data-testid="install-backend-btn"
                disabled={switchingBackend}
                onClick={async () => {
                  setSwitchingBackend(true);
                  setBackendNotice(null);
                  try {
                    const res = await fetch("/api/system/engine/install", {
                      method: "POST",
                      headers: { "Content-Type": "application/json" },
                      body: JSON.stringify({
                        engine: "llama.cpp",
                        backend: selectedBackend,
                        force: true
                      })
                    });
                    const data = (await res.json().catch(() => ({}))) as {
                      ok?: boolean;
                      backend?: string;
                      current_tag?: string;
                      error?: string;
                      detail?: string;
                    };
                    if (res.ok && data.ok) {
                      const msg = `Installed llama.cpp (${data.backend || selectedBackend}${data.current_tag ? `, ${data.current_tag}` : ""})`;
                      setBackendNotice(msg);
                      onSavedNotice?.(msg);
                      await loadSystemDiagnostics(false);
                    } else {
                      setBackendNotice(data.error || data.detail || "Failed to install backend");
                    }
                  } finally {
                    setSwitchingBackend(false);
                  }
                }}
              >
                {switchingBackend ? "Installing…" : "Switch / Reinstall Backend"}
              </button>
              {backendNotice && <span className="muted">{backendNotice}</span>}
            </div>
            {(engineStatus.detected_gpus ?? []).map((g) => (
              <div key={`${g.index}-${g.bus_id ?? g.name}`} className="probe-row">
                <span className="pill">{g.vendor.toUpperCase()}</span>
                <code>
                  GPU {g.index}: {g.name}
                </code>
                {g.vram_total_mb > 0 && (
                  <span className="muted">{(g.vram_total_mb / 1024).toFixed(1)} GB</span>
                )}
              </div>
            ))}
          </div>
        )}

        {doctor && (
          <div className="probe-list sec-probe-section--compact">
            {doctor.checks.map((c) => (
              <div key={c.name} className="probe-row">
                <span
                  className={`pill ${
                    c.status === "ok"
                      ? "pill--ok"
                      : c.status === "warn"
                        ? "pill--warn"
                        : c.status === "error"
                          ? "pill--err"
                          : ""
                  }`}
                >
                  {c.name}
                </span>
                <span className="muted">{c.summary}</span>
              </div>
            ))}
          </div>
        )}
      </div>
    </>
  );
}
