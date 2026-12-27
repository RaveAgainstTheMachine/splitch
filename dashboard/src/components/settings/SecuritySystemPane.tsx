import { useEffect, useState } from "react";
import { ClusterUpdatesPane } from "./ClusterUpdatesPane";
import { SecurityKeysPane } from "./SecurityKeysPane";
import { SystemLogsServicesPane } from "./SystemLogsServicesPane";
import type {
  AuthStatusResponse,
  ClusterUpdateJob,
  DashboardSnapshot,
  DesktopConfigView,
  DoctorReport,
  EngineStatus,
  RuntimeSettings,
  UpdateStatus
} from "../../types";

export { buildReportBugUrl } from "./ClusterUpdatesPane";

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
  const [clusterJob, setClusterJob] = useState<ClusterUpdateJob | null>(null);
  const [authStatus, setAuthStatus] = useState<AuthStatusResponse | null>(null);
  const [loadingSys, setLoadingSys] = useState(false);
  const [checkingUpdates, setCheckingUpdates] = useState(false);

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

  useEffect(() => {
    fetch("/api/auth/status")
      .then((r) => (r.ok ? (r.json() as Promise<AuthStatusResponse>) : null))
      .then((data) => {
        if (data) setAuthStatus(data);
      })
      .catch(() => {});
  }, []);

  useEffect(() => {
    void loadSystemDiagnostics(false);
  }, []);

  return (
    <div className="settings-stack">
      <div className="row-actions row-actions--wrap">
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

      <SecurityKeysPane
        settings={settings}
        setSettings={setSettings}
        originsText={originsText}
        setOriginsText={setOriginsText}
        saving={saving}
        saveSettings={saveSettings}
        authStatus={authStatus}
        setAuthStatus={setAuthStatus}
        onSavedNotice={onSavedNotice}
        onLocalError={onLocalError}
      />

      <ClusterUpdatesPane
        settings={settings}
        setSettings={setSettings}
        snapshot={snapshot}
        doctor={doctor}
        engineStatus={engineStatus}
        updateStatus={updateStatus}
        desktopCfg={desktopCfg}
        setDesktopCfg={setDesktopCfg}
        clusterJob={clusterJob}
        setClusterJob={setClusterJob}
        loadingSys={loadingSys}
        checkingUpdates={checkingUpdates}
        engineChannel={engineChannel}
        loadSystemDiagnostics={loadSystemDiagnostics}
        onSavedNotice={onSavedNotice}
        onLocalError={onLocalError}
      />

      <SystemLogsServicesPane onNotice={onSavedNotice} onError={onLocalError} />
    </div>
  );
}
