import { useEffect, useState } from "react";
import { AuditSandboxesPane } from "./AuditSandboxesPane";
import { ClusterUpdatesPane } from "./ClusterUpdatesPane";
import { SecurityKeysPane } from "./SecurityKeysPane";
import { SettingsSectionHeader } from "./SettingsSectionHeader";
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
  mode = "all",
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
  mode?: "security" | "updates" | "all";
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
  const updateBranch: "main" | "dev" =
    settings.update_branch ?? (updateStatus?.branch === "dev" ? "dev" : "main");

  const loadSystemDiagnostics = async (
    checkRemote = false,
    channelOverride?: "tested" | "latest",
    branchOverride?: "main" | "dev"
  ) => {
    const ch = channelOverride ?? engineChannel;
    const brQuery = branchOverride ? `&branch=${branchOverride}` : "";
    if (checkRemote) setCheckingUpdates(true);
    else setLoadingSys(true);
    try {
      const [docRes, engRes, updRes, jobRes, deskRes, authRes] = await Promise.all([
        fetch(`/api/system/doctor?check_updates=${checkRemote ? "true" : "false"}`),
        fetch(`/api/system/engine?check_remote=${checkRemote ? "true" : "false"}&channel=${ch}`),
        fetch(`/api/system/update-status?fetch=${checkRemote ? "true" : "false"}${brQuery}`),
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
    if (mode === "security" || mode === "all") {
      fetch("/api/auth/status")
        .then((r) => (r.ok ? (r.json() as Promise<AuthStatusResponse>) : null))
        .then((data) => {
          if (data) setAuthStatus(data);
        })
        .catch(() => {});
    }
  }, [mode]);

  useEffect(() => {
    if (mode === "updates" || mode === "all") {
      void loadSystemDiagnostics(false);
    }
  }, [mode]);

  if (mode === "security") {
    return (
      <SecurityKeysPane
        settings={settings}
        setSettings={setSettings}
        originsText={originsText}
        setOriginsText={setOriginsText}
        saving={saving}
        saveSettings={saveSettings}
        authStatus={authStatus}
        setAuthStatus={setAuthStatus}
        routerHostLabel={settings.router_host_label}
        onSavedNotice={onSavedNotice}
        onLocalError={onLocalError}
      />
    );
  }

  if (mode === "updates") {
    return (
      <div className="settings-stack">
        <SettingsSectionHeader
          title="Updates & Doctor"
          description="Cluster rolling updates, rollbacks, engine update channel, and host Environment Doctor."
          scope="cluster"
          scopeLabel="CLUSTER-WIDE"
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
          updateBranch={updateBranch}
          loadSystemDiagnostics={loadSystemDiagnostics}
          onSavedNotice={onSavedNotice}
          onLocalError={onLocalError}
        />
      </div>
    );
  }

  return (
    <div className="settings-stack">
      <SecurityKeysPane
        settings={settings}
        setSettings={setSettings}
        originsText={originsText}
        setOriginsText={setOriginsText}
        saving={saving}
        saveSettings={saveSettings}
        authStatus={authStatus}
        setAuthStatus={setAuthStatus}
        routerHostLabel={settings.router_host_label}
        onSavedNotice={onSavedNotice}
        onLocalError={onLocalError}
      />

      <AuditSandboxesPane onLocalError={onLocalError} />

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
        updateBranch={updateBranch}
        loadSystemDiagnostics={loadSystemDiagnostics}
        onSavedNotice={onSavedNotice}
        onLocalError={onLocalError}
      />

      <SystemLogsServicesPane
        snapshot={snapshot}
        routerHostLabel={settings.router_host_label}
        onNotice={onSavedNotice}
        onError={onLocalError}
      />
    </div>
  );
}
