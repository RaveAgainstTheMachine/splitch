import { useEffect, useRef, useState } from "react";
import { Cpu, Download, ExternalLink, KeyRound, RefreshCw, RotateCcw, Save, ShieldAlert, ShieldCheck } from "lucide-react";
import type {
  AuthStatusResponse,
  ClusterUpdateJob,
  DashboardSnapshot,
  DesktopConfigView,
  DoctorReport,
  EngineStatus,
  NodeUpdateStepStatus,
  RotateAgentKeysResponse,
  RotateKeyResponse,
  RotateTlsResponse,
  RuntimeSettings,
  SecurityAuditReport,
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
  const cleanVer = version.trim() ? (version.trim().startsWith("v") ? version.trim() : `v${version.trim()}`) : "";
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

export function SecuritySystemPane({
  settings,
  setSettings,
  originsText,
  setOriginsText,
  saving,
  saveSettings,
  snapshot,
  onSavedNotice,
  onLocalError
}: {
  settings: RuntimeSettings;
  setSettings: React.Dispatch<React.SetStateAction<RuntimeSettings | null>>;
  originsText: string;
  setOriginsText: (val: string) => void;
  saving: boolean;
  saveSettings: (e: React.FormEvent) => Promise<void>;
  snapshot: DashboardSnapshot | null;
  onSavedNotice?: (msg: string) => void;
  onLocalError?: (msg: string | null) => void;
}) {
  const [doctor, setDoctor] = useState<DoctorReport | null>(null);
  const [engineStatus, setEngineStatus] = useState<EngineStatus | null>(null);
  const [updateStatus, setUpdateStatus] = useState<UpdateStatus | null>(null);
  const [desktopCfg, setDesktopCfg] = useState<DesktopConfigView | null>(null);
  const [desktopBusy, setDesktopBusy] = useState(false);
  const [tlsBusy, setTlsBusy] = useState(false);
  const [tlsNotice, setTlsNotice] = useState<string | null>(null);
  const [loadingSys, setLoadingSys] = useState(false);
  const [checkingUpdates, setCheckingUpdates] = useState(false);
  const [showSplitchChanges, setShowSplitchChanges] = useState(false);
  const [withEngine, setWithEngine] = useState(false);
  const [confirmAction, setConfirmAction] = useState<"update" | "rollback" | null>(null);
  const [clusterJob, setClusterJob] = useState<ClusterUpdateJob | null>(null);
  const [startingJob, setStartingJob] = useState(false);
  const [reconnecting, setReconnecting] = useState(false);
  const [auditReport, setAuditReport] = useState<SecurityAuditReport | null>(null);
  const [auditing, setAuditing] = useState(false);
  const [includeCve, setIncludeCve] = useState(true);
  const [authStatus, setAuthStatus] = useState<AuthStatusResponse | null>(null);
  const [keyBusy, setKeyBusy] = useState(false);
  const [rotatedApiKey, setRotatedApiKey] = useState<string | null>(null);
  const [keyNotice, setKeyNotice] = useState<string | null>(null);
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
    fetch("/api/auth/status")
      .then((r) => (r.ok ? (r.json() as Promise<AuthStatusResponse>) : null))
      .then((data) => {
        if (data) setAuthStatus(data);
      })
      .catch(() => {});
    return clearTimers;
  }, []);

  const engineChannel: "tested" | "latest" = settings.engine_channel ?? "tested";

  const loadSystemDiagnostics = async (
    checkRemote = false,
    channelOverride?: "tested" | "latest"
  ) => {
    const ch = channelOverride ?? engineChannel;
    if (checkRemote) setCheckingUpdates(true);
    else setLoadingSys(true);
    try {
      const [docRes, engRes, updRes, jobRes, deskRes, authRes] = await Promise.all([
        fetch(`/api/system/doctor?check_updates=${checkRemote ? "true" : "false"}`),
        fetch(`/api/system/engine?check_remote=${checkRemote ? "true" : "false"}&channel=${ch}`),
        fetch(`/api/system/update-status?fetch=${checkRemote ? "true" : "false"}`),
        fetch("/api/system/update-cluster/status"),
        fetch("/api/desktop/config"),
        fetch("/api/auth/status")
      ]);
      if (docRes.ok) setDoctor((await docRes.json()) as DoctorReport);
      if (engRes.ok) setEngineStatus((await engRes.json()) as EngineStatus);
      if (updRes.ok) setUpdateStatus((await updRes.json()) as UpdateStatus);
      if (deskRes.ok) setDesktopCfg((await deskRes.json()) as DesktopConfigView);
      if (authRes.ok) setAuthStatus((await authRes.json()) as AuthStatusResponse);
      if (jobRes.ok) {
        const job = (await jobRes.json()) as ClusterUpdateJob;
        if (job.status !== "idle") setClusterJob(job);
      }
    } catch {
      // ignore
    } finally {
      setLoadingSys(false);
      setCheckingUpdates(false);
    }
  };

  const runSupplyChainAudit = async () => {
    setAuditing(true);
    try {
      const res = await fetch("/api/security/audit", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ include_cve: includeCve })
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      setAuditReport((await res.json()) as SecurityAuditReport);
      onLocalError?.(null);
    } catch (err) {
      onLocalError?.(err instanceof Error ? err.message : "Security audit failed");
    } finally {
      setAuditing(false);
    }
  };

  useEffect(() => {
    void loadSystemDiagnostics(false);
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
          ? { with_engine: withEngine, engine_channel: engineChannel, rollback_on_failure: true }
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
    <div className="settings-stack">
      <div className="row-actions" style={{ flexWrap: "wrap" }}>
        <span className={`pill ${settings.auth_enabled ? "pill--ok" : "pill--warn"}`}>
          API Auth: {settings.auth_enabled ? "Enabled" : "Open LAN"}
        </span>
        <span className={`pill ${settings.agent_token_enabled ? "pill--ok" : ""}`}>
          Agent Token: {settings.agent_token_enabled ? "Enabled" : "Unset"}
        </span>
        <span className={`pill ${settings.tls_enabled ? "pill--ok" : ""}`}>
          Native TLS: {settings.tls_enabled ? "Active" : "HTTP"}
        </span>
        <span className={`pill ${settings.remote_provision_enabled ? "pill--ok" : ""}`}>
          SSH Push: {settings.remote_provision_enabled ? "Allowed" : "Locked"}
        </span>
        <span className="pill pill--ok">Tool Approval Boundary: Enforced</span>
        <span className="pill pill--ok">SSRF Guard: Active</span>
      </div>

      <form className="settings-stack" onSubmit={saveSettings}>
        <label className="gaming-toggle">
          <input
            type="checkbox"
            {...({ switch: "" } as Record<string, string>)}
            checked={settings.hsts_enabled}
            onChange={(e) => setSettings({ ...settings, hsts_enabled: e.target.checked })}
          />
          <span>Send HSTS header on HTTPS / proxied TLS requests</span>
        </label>
        <div className="two-col">
          <label className="media-field">
            <span>Trusted Reverse Proxy IPs / CIDRs</span>
            <input
              value={settings.trusted_proxies}
              onChange={(e) => setSettings({ ...settings, trusted_proxies: e.target.value })}
              placeholder="127.0.0.1,::1"
            />
          </label>
          <label className="media-field">
            <span>Allowed CORS Origins (comma-separated)</span>
            <input
              value={originsText}
              onChange={(e) => setOriginsText(e.target.value)}
              placeholder="https://ai.example.com"
            />
          </label>
          <label className="media-field">
            <span>Max Failed Login Attempts</span>
            <input
              type="number"
              min={1}
              max={100}
              value={settings.login_max_attempts}
              onChange={(e) =>
                setSettings({ ...settings, login_max_attempts: Number(e.target.value) })
              }
            />
          </label>
          <label className="media-field">
            <span>Login Rate-Limit Window (seconds)</span>
            <input
              type="number"
              min={5}
              max={3600}
              value={settings.login_window_s}
              onChange={(e) => setSettings({ ...settings, login_window_s: Number(e.target.value) })}
            />
          </label>
        </div>
        <div className="modal-actions">
          <button
            type="button"
            className="btn btn--sm"
            disabled={tlsBusy}
            onClick={async () => {
              setTlsBusy(true);
              setTlsNotice(null);
              onLocalError?.(null);
              try {
                const res = await fetch("/api/system/tls/self-signed", { method: "POST" });
                const body = await res.json().catch(() => ({}));
                if (!res.ok) throw new Error(body.detail || `HTTP ${res.status}`);
                setTlsNotice(`${body.certfile} · ${body.note}`);
                onSavedNotice?.("Generated self-signed TLS certificate");
              } catch (err) {
                onLocalError?.(err instanceof Error ? err.message : "Failed to generate TLS cert");
              } finally {
                setTlsBusy(false);
              }
            }}
          >
            {tlsBusy ? "Generating…" : "Generate Self-Signed TLS Cert"}
          </button>
          <button
            type="button"
            className="btn btn--sm btn--ghost"
            disabled={tlsBusy}
            onClick={async () => {
              onLocalError?.(null);
              try {
                const res = await fetch("/api/system/tls/ca-bundle");
                const body = await res.json().catch(() => ({}));
                if (!res.ok) throw new Error(body.detail || `HTTP ${res.status}`);
                const blob = new Blob([String(body.pem || "")], { type: "application/x-pem-file" });
                const url = URL.createObjectURL(blob);
                const a = document.createElement("a");
                a.href = url;
                a.download = String(body.filename || "cluster-ca.pem");
                a.click();
                URL.revokeObjectURL(url);
                onSavedNotice?.(`Downloaded ${body.filename || "cluster-ca.pem"}`);
              } catch (err) {
                onLocalError?.(err instanceof Error ? err.message : "Failed to download CA bundle");
              }
            }}
          >
            Download Cluster CA (.pem)
          </button>
          <button type="submit" className="btn btn--accent" disabled={saving}>
            <Save size={13} aria-hidden="true" />
            {saving ? "Saving…" : "Save Security Settings"}
          </button>
        </div>
        {tlsNotice && (
          <div className="pill pill--ok" style={{ fontSize: "0.75rem" }}>
            {tlsNotice}
          </div>
        )}
      </form>

      <div className="settings-subcard">
        <div className="panel-head">
          <strong>
            <KeyRound size={14} aria-hidden="true" /> Key &amp; Certificate Management
          </strong>
          {authStatus && (
            <span className={`pill ${authStatus.key_source === "auto_generated" ? "pill--ok" : "pill--accent"}`}>
              {authStatus.key_source === "auto_generated"
                ? "Auto-Generated Key"
                : authStatus.key_source === "env"
                  ? "Env-Pinned Key"
                  : "Unconfigured"}
            </span>
          )}
        </div>
        {authStatus?.agent_public_key && (
          <div className="muted code-truncate" title={authStatus.agent_public_key}>
            Agent Signing Public Key: <code>{authStatus.agent_public_key}</code>
          </div>
        )}
        <div className="settings-actions">
          <button
            type="button"
            className="btn btn--sm"
            disabled={keyBusy || authStatus?.can_rotate === false}
            title={
              authStatus?.can_rotate === false
                ? "API key is pinned via SPLITCH_API_KEY / SPLITCH_API_KEY_HASH environment variable"
                : "Generate a new router API key and revoke other browser sessions"
            }
            onClick={async () => {
              setKeyBusy(true);
              setKeyNotice(null);
              onLocalError?.(null);
              try {
                const res = await fetch("/api/auth/rotate-key", { method: "POST" });
                const body = await res.json().catch(() => ({}));
                if (!res.ok) throw new Error(body.detail || `HTTP ${res.status}`);
                const rot = body as RotateKeyResponse;
                setRotatedApiKey(rot.api_key);
                setKeyNotice(`Rotated API key (revoked ${rot.revoked_sessions} other session(s)).`);
                onSavedNotice?.("Router API key rotated");
              } catch (err) {
                onLocalError?.(err instanceof Error ? err.message : "API key rotation failed");
              } finally {
                setKeyBusy(false);
              }
            }}
          >
            Rotate API Key
          </button>
          <button
            type="button"
            className="btn btn--sm btn--ghost"
            disabled={keyBusy}
            onClick={async () => {
              setKeyBusy(true);
              setKeyNotice(null);
              onLocalError?.(null);
              try {
                const res = await fetch("/api/auth/rotate-agent-keys", { method: "POST" });
                const body = await res.json().catch(() => ({}));
                if (!res.ok) throw new Error(body.detail || `HTTP ${res.status}`);
                const rot = body as RotateAgentKeysResponse;
                setAuthStatus((prev) => ({
                  ...(prev ?? { auth_required: true, authenticated: true }),
                  agent_public_key: rot.public_key
                }));
                setKeyNotice("Regenerated Ed25519 agent signing keypair.");
                onSavedNotice?.("Agent signing keypair regenerated");
              } catch (err) {
                onLocalError?.(err instanceof Error ? err.message : "Agent key regeneration failed");
              } finally {
                setKeyBusy(false);
              }
            }}
          >
            Regenerate Agent Signing Key
          </button>
          <button
            type="button"
            className="btn btn--sm btn--ghost"
            disabled={keyBusy}
            onClick={async () => {
              setKeyBusy(true);
              setKeyNotice(null);
              onLocalError?.(null);
              try {
                const res = await fetch("/api/auth/rotate-tls", { method: "POST" });
                const body = await res.json().catch(() => ({}));
                if (!res.ok) throw new Error(body.detail || `HTTP ${res.status}`);
                const rot = body as RotateTlsResponse;
                setKeyNotice(`Regenerated TLS certificate (${rot.certfile}); restart router to serve new cert.`);
                onSavedNotice?.("TLS certificate regenerated");
              } catch (err) {
                onLocalError?.(err instanceof Error ? err.message : "TLS certificate regeneration failed");
              } finally {
                setKeyBusy(false);
              }
            }}
          >
            Regenerate TLS Cert
          </button>
        </div>
        {rotatedApiKey && (
          <div className="pill pill--warn" data-testid="rotated-api-key-banner">
            New API Key (save now, shown once): <code>{rotatedApiKey}</code>
          </div>
        )}
        {keyNotice && <div className="pill pill--ok">{keyNotice}</div>}
      </div>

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
                    const data = (await res.json()) as { created?: string[]; desktop_icon?: boolean };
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
                snapshot?.nodes?.find((n) => n.online && n.telemetry?.engine)?.telemetry?.engine || ""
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
                  <span
                    className={`pill ${c.update_available ? "pill--warn" : "pill--ok"}`}
                  >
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

        <div className="probe-list" style={{ marginTop: "0.75rem" }}>
          <div className="probe-row">
            <strong style={{ fontSize: "0.82rem" }}>Cluster Version Parity</strong>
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

        <div className="settings-stack" style={{ marginTop: "0.75rem", gap: "0.5rem" }}>
          <div className="row-actions" style={{ flexWrap: "wrap", alignItems: "center", gap: "0.6rem" }}>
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
              className="row-actions"
              style={{ gap: "0.35rem", alignItems: "center", fontSize: "0.78rem" }}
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

          <div className="row-actions" style={{ flexWrap: "wrap" }}>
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
            <div className="probe-list" style={{ padding: "0.6rem", border: "1px solid var(--border)" }}>
              <div className="probe-row">
                <span>
                  {confirmAction === "update"
                    ? `Update all online worker nodes first, then the router${withEngine ? ` (including installed engines on ${engineChannel} channel & managed runtimes)` : ""}? Services will briefly restart.`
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
            <div className="probe-list" style={{ marginTop: "0.25rem" }}>
              <div className="probe-row">
                <strong style={{ fontSize: "0.82rem" }}>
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
              <div
                className="probe-row"
                data-testid="engine-backend-mismatch-banner"
              >
                <span className="cap-tag cap-tag--warn">
                  Faster GPU backend available: installed {engineStatus.installed_backend}, recommended{" "}
                  {engineStatus.recommended_backend}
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
                  {(
                    engineStatus.supported_backends &&
                    engineStatus.supported_backends.length > 0
                      ? engineStatus.supported_backends
                      : ["auto", "cuda", "rocm", "vulkan", "sycl", "metal", "cpu"]
                  ).map((b) => (
                    <option key={b} value={b}>
                      {b === "auto"
                        ? `auto (${engineStatus.recommended_backend})`
                        : b}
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
          <div className="probe-list" style={{ marginTop: "0.5rem" }}>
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

      <div className="settings-subcard settings-stack">
        <div className="panel-head">
          <h3>Supply-Chain &amp; CVE Audit</h3>
          <div className="row-actions">
            <label className="fit-switch">
              <input
                type="checkbox"
                {...({ switch: "" } as Record<string, string>)}
                checked={includeCve}
                onChange={(e) => setIncludeCve(e.target.checked)}
              />
              <span>Check OSV.dev CVEs</span>
            </label>
            <button
              type="button"
              className="btn btn--sm btn--accent"
              disabled={auditing}
              onClick={() => void runSupplyChainAudit()}
            >
              <ShieldCheck size={12} aria-hidden="true" />
              {auditing ? "Auditing…" : "Run Security Audit"}
            </button>
          </div>
        </div>
        <p className="muted">
          Cross-checks installed Python, dashboard, and MCP packages against OSV.dev advisories (on-demand only),
          verifies engine binary SHA-256 digests, and flags unpinned MCPs or risky SKILL.md patterns.
        </p>

        {auditReport && (
          <>
            <div className="audit-summary">
              <span className={auditReport.critical_count > 0 ? "cap-tag cap-tag--warn" : "muted"}>
                Critical: <strong>{auditReport.critical_count}</strong>
              </span>
              <span className={auditReport.high_count > 0 ? "cap-tag cap-tag--warn" : "muted"}>
                High: <strong>{auditReport.high_count}</strong>
              </span>
              <span className="muted">
                Medium: <strong>{auditReport.medium_count}</strong>
              </span>
              <span className="muted">
                Packages: <strong>{auditReport.packages_checked}</strong>
              </span>
              <span className="muted">
                MCP: <strong>{auditReport.mcp_checked}</strong> · Skills: <strong>{auditReport.skills_checked}</strong> · Binaries: <strong>{auditReport.binaries_checked}</strong>
              </span>
              <span className="muted">
                OSV: <strong>{auditReport.osv_status}</strong>
              </span>
            </div>

            {auditReport.findings.length === 0 ? (
              <p className="muted" style={{ marginTop: "0.5rem" }}>
                <ShieldCheck size={13} aria-hidden="true" /> No supply-chain, CVE, or binary integrity findings.
              </p>
            ) : (
              <ul className="audit-list">
                {auditReport.findings.map((f, idx) => (
                  <li key={`${f.category}:${f.target}:${idx}`} className="audit-row">
                    <div className="audit-row__head">
                      <span
                        className={`cap-tag ${
                          f.severity === "critical" || f.severity === "high"
                            ? "cap-tag--warn"
                            : ""
                        }`}
                      >
                        <ShieldAlert size={11} aria-hidden="true" /> {f.severity}
                      </span>
                      <span className="cap-tag">{f.category.toUpperCase()}</span>
                      <strong>{f.target}</strong>
                      <span>{f.title}</span>
                      {f.advisory_url && (
                        <a
                          href={f.advisory_url}
                          target="_blank"
                          rel="noreferrer"
                          className="audit-row__link"
                        >
                          {f.advisory_id || "Advisory"} <ExternalLink size={11} aria-hidden="true" />
                        </a>
                      )}
                    </div>
                    {f.detail && <div className="muted audit-row__detail">{f.detail}</div>}
                    {f.remediation && (
                      <div className="audit-row__remediation">{f.remediation}</div>
                    )}
                  </li>
                ))}
              </ul>
            )}
          </>
        )}
      </div>
    </div>
  );
}
