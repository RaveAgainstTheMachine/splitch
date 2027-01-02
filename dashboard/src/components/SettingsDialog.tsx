import { useEffect, useId, useMemo, useRef, useState } from "react";
import { X } from "lucide-react";
import { useDialogLightDismiss } from "../utils/dialog";
import { AppearancePanel } from "./ThemeDialog";
import { AgentChatSettingsPane } from "./settings/AgentChatSettingsPane";
import { AuditSandboxesPane } from "./settings/AuditSandboxesPane";
import { BenchmarksPane } from "./settings/BenchmarksPane";
import { ClientsApiPane } from "./settings/ClientsApiPane";
import {
  buildClientSnippets,
  type ClientId,
  PUSHABLE_CLIENTS,
  SETTINGS_NAV_GROUPS,
  SETTINGS_TABS,
  type SettingsTabId
} from "./settings/clientSnippets";
import { NodesProvisionPane } from "./settings/NodesProvisionPane";
import { RoutingGuardsPane } from "./settings/RoutingGuardsPane";
import { SecuritySystemPane } from "./settings/SecuritySystemPane";
import { SettingsSaveBar } from "./settings/SettingsSaveBar";
import { SettingsSectionHeader } from "./settings/SettingsSectionHeader";
import { SystemLogsServicesPane } from "./settings/SystemLogsServicesPane";
import { VaultSecretsPane } from "./settings/VaultSecretsPane";
import type {
  ClientProbeResponse,
  ControlState,
  DashboardSnapshot,
  RuntimeSettings
} from "../types";

export type { SettingsTabId };

export function SettingsDialog({
  dialogRef,
  activeTab,
  onTabChange,
  snapshot,
  onStatusRefresh,
  onError
}: {
  dialogRef: React.RefObject<HTMLDialogElement | null>;
  activeTab: SettingsTabId;
  onTabChange: (tab: SettingsTabId) => void;
  snapshot: DashboardSnapshot | null;
  onStatusRefresh: () => Promise<void>;
  onError: (msg: string | null) => void;
}) {
  useDialogLightDismiss(dialogRef);
  const titleId = useId();
  const [settings, setSettingsState] = useState<RuntimeSettings | null>(null);
  const [savedSnapshot, setSavedSnapshot] = useState<RuntimeSettings | null>(null);
  const [savedOrigins, setSavedOrigins] = useState("");
  const [dirty, setDirty] = useState(false);
  const dirtyRef = useRef(false);

  const setSettings: React.Dispatch<React.SetStateAction<RuntimeSettings | null>> = (next) => {
    dirtyRef.current = true;
    setDirty(true);
    setSettingsState(next);
  };

  const [saving, setSaving] = useState(false);
  const [savedNotice, setSavedNotice] = useState<string | null>(null);
  const [localError, setLocalError] = useState<string | null>(null);
  const [originsText, setOriginsTextState] = useState("");
  const setOriginsText = (val: string) => {
    dirtyRef.current = true;
    setDirty(true);
    setOriginsTextState(val);
  };

  const [controlBusy, setControlBusy] = useState(false);
  const [secretInputs, setSecretInputs] = useState<{
    brave_api_key: string;
    tavily_api_key: string;
    hf_token: string;
  }>({ brave_api_key: "", tavily_api_key: "", hf_token: "" });
  const [secretBusy, setSecretBusy] = useState<string | null>(null);

  // Connect Clients state
  const [clientId, setClientId] = useState<ClientId>("hermes");
  const [clientModel, setClientModel] = useState<string>("heavy");
  const [customBaseUrl, setCustomBaseUrl] = useState<string>("");
  const [copiedKey, setCopiedKey] = useState<string | null>(null);
  const [pushNodeId, setPushNodeId] = useState<string>("");
  const [pushResult, setPushResult] = useState<string | null>(null);
  const [pushing, setPushing] = useState(false);
  const [probeBusy, setProbeBusy] = useState<string | null>(null);
  const [probeResults, setProbeResults] = useState<Record<string, ClientProbeResponse>>({});

  const onlineNodes = useMemo(
    () => (snapshot?.nodes ?? []).filter((n) => n.online),
    [snapshot?.nodes]
  );

  useEffect(() => {
    if (!pushNodeId && onlineNodes.length > 0) {
      setPushNodeId(onlineNodes[0].node_id);
    }
  }, [onlineNodes, pushNodeId]);

  const showSavedNotice = (msg: string) => {
    setSavedNotice(msg);
    window.setTimeout(() => setSavedNotice(null), 2500);
  };

  const loadSettings = async () => {
    try {
      const res = await fetch("/api/settings");
      if (res.ok && !dirtyRef.current) {
        const data = (await res.json()) as RuntimeSettings;
        if (dirtyRef.current) return;
        const orig = (data.allowed_origins ?? []).join(", ");
        setSettingsState(data);
        setSavedSnapshot(data);
        setOriginsTextState(orig);
        setSavedOrigins(orig);
      }
    } catch {
      // ignore transient errors
    }
  };

  useEffect(() => {
    if (!dirtyRef.current) {
      void loadSettings();
    }
  }, [activeTab]);

  const discardChanges = () => {
    dirtyRef.current = false;
    setDirty(false);
    setLocalError(null);
    if (savedSnapshot) setSettingsState(savedSnapshot);
    setOriginsTextState(savedOrigins);
  };

  const copyText = async (key: string, text: string) => {
    try {
      await navigator.clipboard.writeText(text);
      setCopiedKey(key);
      window.setTimeout(() => setCopiedKey((prev) => (prev === key ? null : prev)), 1800);
    } catch {
      setLocalError("Clipboard write blocked by browser");
    }
  };

  const persistSettings = async () => {
    if (!settings) return;
    setSaving(true);
    setLocalError(null);
    setSavedNotice(null);
    try {
      const allowed_origins = originsText
        .split(",")
        .map((s) => s.trim())
        .filter(Boolean);
      const res = await fetch("/api/settings", {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          non_llm_vram_threshold_mb: settings.non_llm_vram_threshold_mb,
          min_vram_free_mb: settings.min_vram_free_mb,
          max_external_gpu_util_percent: settings.max_external_gpu_util_percent,
          yield_cooldown_s: settings.yield_cooldown_s,
          auto_evict_on_yield: settings.auto_evict_on_yield,
          poll_interval_s: settings.poll_interval_s,
          health_offline_threshold: settings.health_offline_threshold ?? 3,
          health_online_threshold: settings.health_online_threshold ?? 2,
          auto_heavy_char_threshold: settings.auto_heavy_char_threshold,
          max_traces: settings.max_traces,
          public_url: settings.public_url,
          searxng_url: settings.searxng_url,
          web_search_provider: settings.web_search_provider,
          hsts_enabled: settings.hsts_enabled,
          trusted_proxies: settings.trusted_proxies,
          allowed_origins,
          login_max_attempts: settings.login_max_attempts,
          login_window_s: settings.login_window_s,
          approval_policy: settings.approval_policy,
          shell_allowlist: settings.shell_allowlist,
          shell_denylist: settings.shell_denylist,
          max_agent_steps: settings.max_agent_steps,
          max_parallel_agents: settings.max_parallel_agents,
          auto_compact_threshold: settings.auto_compact_threshold,
          thinking_display: settings.thinking_display,
          completion_notifications: settings.completion_notifications,
          memory_auto_extract: settings.memory_auto_extract,
          memory_extract_model: settings.memory_extract_model,
          memory_max_recall_tokens: settings.memory_max_recall_tokens
        })
      });
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        throw new Error(body.detail || `HTTP ${res.status}`);
      }
      const updated = (await res.json()) as RuntimeSettings;
      const orig = (updated.allowed_origins ?? []).join(", ");
      dirtyRef.current = false;
      setDirty(false);
      setSettingsState(updated);
      setSavedSnapshot(updated);
      setOriginsTextState(orig);
      setSavedOrigins(orig);
      showSavedNotice("Saved and applied live");
      await onStatusRefresh();
    } catch (err) {
      setLocalError(err instanceof Error ? err.message : "Failed to save settings");
    } finally {
      setSaving(false);
    }
  };

  const saveSettings = async (e: React.FormEvent) => {
    e.preventDefault();
    await persistSettings();
  };

  const saveSecretKey = async (name: "brave_api_key" | "tavily_api_key" | "hf_token") => {
    const val = secretInputs[name].trim();
    if (!val) return;
    setSecretBusy(name);
    setLocalError(null);
    try {
      const res = await fetch("/api/settings/secrets", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name, value: val })
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(body.detail || `HTTP ${res.status}`);
      const updated = body as RuntimeSettings;
      dirtyRef.current = false;
      setDirty(false);
      setSettingsState(updated);
      setSavedSnapshot(updated);
      setSecretInputs((prev) => ({ ...prev, [name]: "" }));
      showSavedNotice(`Saved ${name} to encrypted Vault`);
    } catch (err) {
      setLocalError(err instanceof Error ? err.message : "Failed to store secret");
    } finally {
      setSecretBusy(null);
    }
  };

  const clearSecretKey = async (name: "brave_api_key" | "tavily_api_key" | "hf_token") => {
    setSecretBusy(name);
    setLocalError(null);
    try {
      const res = await fetch(`/api/settings/secrets/${encodeURIComponent(name)}`, {
        method: "DELETE"
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(body.detail || `HTTP ${res.status}`);
      const updated = body as RuntimeSettings;
      dirtyRef.current = false;
      setDirty(false);
      setSettingsState(updated);
      setSavedSnapshot(updated);
      showSavedNotice(`Cleared ${name} from Vault`);
    } catch (err) {
      setLocalError(err instanceof Error ? err.message : "Failed to remove secret");
    } finally {
      setSecretBusy(null);
    }
  };

  const patchClusterControl = async (patch: Partial<ControlState>) => {
    setControlBusy(true);
    setLocalError(null);
    try {
      const res = await fetch("/api/control", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(patch)
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      await onStatusRefresh();
    } catch (err) {
      setLocalError(err instanceof Error ? err.message : "Control update failed");
    } finally {
      setControlBusy(false);
    }
  };

  const runProbe = async (
    protocol:
      | "models"
      | "openai_chat"
      | "openai_responses"
      | "anthropic_messages"
      | "anthropic_count_tokens"
  ) => {
    setProbeBusy(protocol);
    setLocalError(null);
    try {
      const res = await fetch("/api/clients/probe", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ protocol, model: clientModel })
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = (await res.json()) as ClientProbeResponse;
      setProbeResults((prev) => ({ ...prev, [protocol]: data }));
    } catch (err) {
      setLocalError(err instanceof Error ? err.message : "Probe failed");
    } finally {
      setProbeBusy(null);
    }
  };

  const pushClientConfig = async () => {
    if (!pushNodeId || !PUSHABLE_CLIENTS.has(clientId)) return;
    setPushing(true);
    setPushResult(null);
    setLocalError(null);
    try {
      const res = await fetch("/api/clients/push", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          client: clientId,
          node_id: pushNodeId,
          model: clientModel,
          router_url: effectiveOrigin
        })
      });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(body.detail || `HTTP ${res.status}`);
      setPushResult(`Written to ${body.path} on ${pushNodeId}`);
    } catch (err) {
      setLocalError(err instanceof Error ? err.message : "Push failed");
    } finally {
      setPushing(false);
    }
  };

  const availableModels = useMemo(() => {
    const list: string[] = ["auto"];
    for (const a of snapshot?.aliases ?? []) {
      if (!list.includes(a.alias)) list.push(a.alias);
    }
    for (const n of snapshot?.nodes ?? []) {
      for (const m of n.telemetry?.models ?? []) {
        const key = `${n.node_id}/${m.id}`;
        if (!list.includes(key)) list.push(key);
      }
    }
    return list;
  }, [snapshot]);

  const effectiveOrigin = (
    customBaseUrl.trim() ||
    settings?.public_url ||
    window.location.origin
  ).replace(/\/+$/, "");
  const apiKeySnippet = settings?.auth_enabled ? "$SPLITCH_API_KEY" : "splitch-local";
  const snippet = useMemo(
    () => buildClientSnippets(clientId, effectiveOrigin, clientModel, apiKeySnippet),
    [clientId, effectiveOrigin, clientModel, apiKeySnippet]
  );

  const tabBtnRefs = useRef<Partial<Record<SettingsTabId, HTMLButtonElement | null>>>({});
  const routerHostLabel = settings?.router_host_label || "router";

  const handleTabKeyDown = (e: React.KeyboardEvent<HTMLButtonElement>, currentId: SettingsTabId) => {
    const idx = SETTINGS_TABS.findIndex((t) => t.id === currentId);
    if (idx < 0) return;
    let next = -1;
    if (e.key === "ArrowDown" || e.key === "ArrowRight") next = (idx + 1) % SETTINGS_TABS.length;
    else if (e.key === "ArrowUp" || e.key === "ArrowLeft")
      next = (idx - 1 + SETTINGS_TABS.length) % SETTINGS_TABS.length;
    else if (e.key === "Home") next = 0;
    else if (e.key === "End") next = SETTINGS_TABS.length - 1;
    if (next >= 0) {
      e.preventDefault();
      const nextId = SETTINGS_TABS[next].id;
      onTabChange(nextId);
      tabBtnRefs.current[nextId]?.focus();
    }
  };

  return (
    <dialog
      ref={dialogRef}
      className="settings-dialog"
      aria-labelledby={titleId}
      {...({ closedby: "any" } as Record<string, string>)}
    >
      <div className="settings-modal">
        <header className="settings-modal__header">
          <div className="row-actions row-actions--tight">
            <h2 id={titleId}>Settings</h2>
            <span className="settings-scope-badge settings-scope-badge--router">
              ROUTER · {routerHostLabel}
            </span>
          </div>
          <div className="row-actions">
            {savedNotice && <span className="pill pill--ok">{savedNotice}</span>}
            <button
              type="button"
              className="btn btn--sm btn--ghost"
              onClick={() => dialogRef.current?.close()}
              aria-label="Close settings"
            >
              <X size={15} aria-hidden="true" />
            </button>
          </div>
        </header>

        {localError && (
          <div role="alert" className="banner banner--error settings-error-banner">
            {localError}
          </div>
        )}

        <div className="settings-modal__body">
          <nav
            className="settings-nav"
            role="tablist"
            aria-label="Settings sections"
            aria-orientation="vertical"
          >
            {SETTINGS_NAV_GROUPS.map((group) => (
              <div key={group.id} className="settings-nav__group">
                <div className="settings-nav__group-label">{group.label}</div>
                {group.items.map(({ id, label, icon: Icon }) => (
                  <button
                    key={id}
                    ref={(el) => {
                      tabBtnRefs.current[id] = el;
                    }}
                    type="button"
                    role="tab"
                    aria-selected={activeTab === id}
                    tabIndex={activeTab === id ? 0 : -1}
                    className="settings-nav__item"
                    onClick={() => {
                      setLocalError(null);
                      onTabChange(id);
                    }}
                    onKeyDown={(e) => handleTabKeyDown(e, id)}
                  >
                    <Icon size={14} aria-hidden="true" />
                    <span>{label}</span>
                  </button>
                ))}
              </div>
            ))}
          </nav>

          <div className="settings-pane" role="tabpanel">
            {activeTab === "routing" && settings && (
              <RoutingGuardsPane
                settings={settings}
                setSettings={setSettings}
                snapshot={snapshot}
                controlBusy={controlBusy}
                patchClusterControl={patchClusterControl}
                saving={saving}
                saveSettings={saveSettings}
              />
            )}

            {activeTab === "agent" && settings && (
              <AgentChatSettingsPane
                settings={settings}
                setSettings={setSettings}
                saving={saving}
                saveSettings={saveSettings}
                onSavedNotice={showSavedNotice}
                onLocalError={setLocalError}
              />
            )}

            {activeTab === "nodes" && (
              <div className="settings-stack">
                <SettingsSectionHeader
                  title="Nodes & Runtimes"
                  description="Manage registered compute nodes, engine runtime tuning, storage, provisioning, and worker join."
                  scope="cluster"
                  scopeLabel="CLUSTER-WIDE"
                />
                <NodesProvisionPane
                  settings={settings}
                  snapshot={snapshot}
                  copiedKey={copiedKey}
                  copyText={copyText}
                  onStatusRefresh={onStatusRefresh}
                  onSavedNotice={showSavedNotice}
                  onLocalError={setLocalError}
                  onParentError={onError}
                />
              </div>
            )}

            {activeTab === "clients" && (
              <ClientsApiPane
                settings={settings}
                clientId={clientId}
                setClientId={setClientId}
                clientModel={clientModel}
                setClientModel={setClientModel}
                customBaseUrl={customBaseUrl}
                setCustomBaseUrl={setCustomBaseUrl}
                availableModels={availableModels}
                snippet={snippet}
                copiedKey={copiedKey}
                copyText={copyText}
                onlineNodes={onlineNodes}
                pushNodeId={pushNodeId}
                setPushNodeId={setPushNodeId}
                pushing={pushing}
                pushResult={pushResult}
                setPushResult={setPushResult}
                pushClientConfig={pushClientConfig}
                probeBusy={probeBusy}
                probeResults={probeResults}
                runProbe={runProbe}
              />
            )}

            {activeTab === "security" && settings && (
              <SecuritySystemPane
                mode="security"
                settings={settings}
                setSettings={setSettings}
                originsText={originsText}
                setOriginsText={setOriginsText}
                saving={saving}
                saveSettings={saveSettings}
                snapshot={snapshot}
                onSavedNotice={showSavedNotice}
                onLocalError={setLocalError}
              />
            )}

            {activeTab === "vault" && settings && (
              <VaultSecretsPane
                settings={settings}
                routerHostLabel={routerHostLabel}
                secretInputs={secretInputs}
                setSecretInputs={setSecretInputs}
                secretBusy={secretBusy}
                saveSecretKey={saveSecretKey}
                clearSecretKey={clearSecretKey}
              />
            )}

            {activeTab === "audit" && <AuditSandboxesPane onLocalError={setLocalError} />}

            {activeTab === "services" && (
              <SystemLogsServicesPane
                snapshot={snapshot}
                routerHostLabel={routerHostLabel}
                onNotice={showSavedNotice}
                onError={setLocalError}
              />
            )}

            {activeTab === "updates" && settings && (
              <SecuritySystemPane
                mode="updates"
                settings={settings}
                setSettings={setSettings}
                originsText={originsText}
                setOriginsText={setOriginsText}
                saving={saving}
                saveSettings={saveSettings}
                snapshot={snapshot}
                onSavedNotice={showSavedNotice}
                onLocalError={setLocalError}
              />
            )}

            {activeTab === "benchmarks" && (
              <div className="settings-stack">
                <SettingsSectionHeader
                  title="Benchmarks"
                  description="Run TTFT, prompt/generation throughput, concurrency, and tool/JSON eval suites."
                  scope="cluster"
                  scopeLabel="CLUSTER-WIDE"
                />
                <BenchmarksPane
                  availableModels={availableModels}
                  effectiveOrigin={effectiveOrigin}
                  copiedKey={copiedKey}
                  copyText={copyText}
                  onStatusRefresh={onStatusRefresh}
                  onLocalError={setLocalError}
                  snapshot={snapshot}
                />
              </div>
            )}

            {activeTab === "appearance" && (
              <div className="settings-stack">
                <SettingsSectionHeader
                  title="Appearance & Preferences"
                  description="Theme, surface preset, and accent color stored locally for this browser."
                  scope="browser"
                  scopeLabel="THIS BROWSER"
                />
                <AppearancePanel />
              </div>
            )}
          </div>
        </div>

        <SettingsSaveBar
          dirty={dirty}
          saving={saving}
          onDiscard={discardChanges}
          onSave={() => void persistSettings()}
        />
      </div>
    </dialog>
  );
}
