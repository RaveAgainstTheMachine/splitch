import { useEffect, useId, useRef, useState } from "react";
import {
  CheckCircle2,
  Code2,
  Play,
  RefreshCw,
  Send,
  ShieldAlert,
  ShieldCheck,
  Trash2,
  Wrench,
  XCircle
} from "lucide-react";
import type {
  McpRegistryResult,
  McpServerConfig,
  McpTestResult,
  McpToolSpec,
  NodeStatus,
  ScopedExtensionsConfig
} from "../types";
import type { ConfirmState } from "./ConfirmDialog";
import { McpConfigDialog } from "./mcp/McpConfigDialog";
import { McpRegistryPane } from "./mcp/McpRegistryPane";
import { MCP_PRESETS, type DialogMode, type McpPreset } from "./mcp/mcpPresets";
import { useDialogLightDismiss } from "../utils/dialog";
import { truncateMiddle } from "../utils/paths";
import { classifyClientMcpEgress } from "../utils/mcp";

export function McpTab({
  nodes,
  initialSearch,
  onError,
  onConfirm
}: {
  nodes: NodeStatus[];
  initialSearch?: { query: string; nonce: number } | null;
  onError: (msg: string | null) => void;
  onConfirm: (state: ConfirmState) => void;
}) {
  const [servers, setServers] = useState<McpServerConfig[]>([]);
  const [globalMcps, setGlobalMcps] = useState<string[]>([]);
  const [globalSkills, setGlobalSkills] = useState<string[]>([]);
  const [testResults, setTestResults] = useState<Record<string, McpTestResult>>({});
  const [testingId, setTestingId] = useState<string | null>(null);
  const [syncMsg, setSyncMsg] = useState<string | null>(null);
  const [syncNodeId, setSyncNodeId] = useState<string>("");
  const [exportClient, setExportClient] = useState<"opencode" | "zed">("opencode");
  const [exportPreview, setExportPreview] = useState<string>("");

  // Live MCP Registry / npm Discovery state
  const [searchQuery, setSearchQuery] = useState("");
  const [searchSource, setSearchSource] = useState<"all" | "official" | "npm">("all");
  const [searching, setSearching] = useState(false);
  const [searchResults, setSearchResults] = useState<McpRegistryResult[]>([]);

  const dialogRef = useRef<HTMLDialogElement>(null);
  useDialogLightDismiss(dialogRef);
  const dialogTitleId = useId();
  const tableCaptionId = useId();

  const [dialogMode, setDialogMode] = useState<DialogMode>("preset");
  const [activePreset, setActivePreset] = useState<McpPreset>(MCP_PRESETS[0]);
  const [presetInputs, setPresetInputs] = useState<Record<string, string>>({});
  const [pasteJson, setPasteJson] = useState("");

  // Builder state
  const [buildForm, setBuildForm] = useState({
    id: "custom-tools",
    name: "Custom Tools",
    description: "Custom local Python MCP server",
    scope: "shared",
    customCode: "",
    useCustomCode: false
  });
  const [buildTools, setBuildTools] = useState<McpToolSpec[]>([
    {
      name: "check_service",
      description: "Check status of a local service",
      parameters: [{ name: "target", type: "string", description: "Host or URL", required: true }]
    }
  ]);

  // Advanced manual form state
  const [form, setForm] = useState({
    id: "",
    name: "",
    description: "",
    transport: "stdio" as McpServerConfig["transport"],
    scope: "shared",
    command: "npx",
    argsText: "-y @modelcontextprotocol/server-fetch",
    url: "",
    envText: ""
  });

  useEffect(() => {
    if (!syncNodeId && nodes.length > 0) {
      const firstOnline = nodes.find((n) => n.online) ?? nodes[0];
      setSyncNodeId(firstOnline.node_id);
    }
  }, [nodes, syncNodeId]);

  const loadServers = async () => {
    try {
      const [mRes, scRes] = await Promise.all([fetch("/api/mcp"), fetch("/api/chat/scopes")]);
      if (mRes.ok) setServers(await mRes.json());
      if (scRes.ok) {
        const sc = (await scRes.json()) as ScopedExtensionsConfig;
        setGlobalMcps(sc.global_scope.mcps ?? []);
        setGlobalSkills(sc.global_scope.skills ?? []);
      }
    } catch {
      // ignore
    }
  };

  const toggleGlobalMcp = async (id: string, checked: boolean) => {
    const next = checked
      ? Array.from(new Set([...globalMcps, id]))
      : globalMcps.filter((x) => x !== id);
    setGlobalMcps(next);
    try {
      const res = await fetch("/api/chat/scopes/global", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ skills: globalSkills, mcps: next })
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
    } catch (err) {
      onError(err instanceof Error ? err.message : "Failed to update global MCP scope");
    }
  };

  const loadExport = async (client: "opencode" | "zed") => {
    try {
      const origin = window.location.origin;
      const res = await fetch(
        `/api/mcp/export/${client}?router_url=${encodeURIComponent(origin)}`
      );
      if (res.ok) {
        setExportPreview(JSON.stringify(await res.json(), null, 2));
      }
    } catch {
      // ignore
    }
  };

  useEffect(() => {
    loadServers();
    loadExport(exportClient);
  }, [exportClient]);

  const applyPresetToManual = (preset: McpPreset, inputs: Record<string, string>) => {
    const args = [...preset.args];
    const envLines: string[] = [];
    let url = preset.url ?? "";

    for (const f of preset.fields ?? []) {
      const val = (inputs[f.key] ?? "").trim();
      if (!val) continue;
      if (f.target === "arg") {
        if (f.argPrefix) args.push(f.argPrefix);
        args.push(val);
      } else if (f.target === "env") {
        envLines.push(`${f.key}=${val}`);
      } else if (f.target === "url") {
        url = val;
      }
    }

    setForm({
      id: preset.id,
      name: preset.name,
      description: preset.description,
      transport: preset.transport,
      scope: preset.scope,
      command: preset.command ?? "",
      argsText: args.join(" "),
      url,
      envText: envLines.join("\n")
    });
  };

  const openPresetDialog = (preset: McpPreset) => {
    setActivePreset(preset);
    setPresetInputs({});
    setDialogMode("preset");
    dialogRef.current?.showModal();
  };

  const executeMcpSearch = async (queryText: string) => {
    const trimmed = queryText.trim();
    if (trimmed.length < 2) return;
    setSearching(true);
    try {
      const res = await fetch(
        `/api/mcp/search?q=${encodeURIComponent(trimmed)}&source=${searchSource}&limit=18`
      );
      if (!res.ok) throw new Error(`MCP search failed: HTTP ${res.status}`);
      setSearchResults(await res.json());
      onError(null);
    } catch (err) {
      onError(err instanceof Error ? err.message : "MCP search failed");
    } finally {
      setSearching(false);
    }
  };

  useEffect(() => {
    if (!initialSearch?.query) return;
    setSearchQuery(initialSearch.query);
    void executeMcpSearch(initialSearch.query);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [initialSearch?.nonce]);

  const runMcpSearch = async (e: React.FormEvent) => {
    e.preventDefault();
    await executeMcpSearch(searchQuery);
  };

  const installRegistryResult = (item: McpRegistryResult) => {
    const preset: McpPreset = {
      id: item.id,
      name: item.registry_name,
      description: item.description || `Installed from ${item.source} registry`,
      transport: item.transport,
      scope: "shared",
      command: item.command ?? undefined,
      args: item.args,
      url: item.url ?? undefined,
      fields: item.env_vars.map((ev) => ({
        key: ev.name,
        label: `${ev.name}${ev.is_required ? " *" : ""}${ev.description ? ` — ${ev.description}` : ""}`,
        placeholder: ev.default ?? (ev.is_secret ? "secret..." : "value..."),
        target: "env" as const,
        required: ev.is_required
      }))
    };
    const defaults: Record<string, string> = {};
    for (const ev of item.env_vars) {
      if (ev.default) defaults[ev.name] = ev.default;
    }
    setActivePreset(preset);
    setPresetInputs(defaults);
    setDialogMode("preset");
    dialogRef.current?.showModal();
  };

  const openEditor = (mode: DialogMode, srv?: McpServerConfig) => {
    setDialogMode(mode);
    if (srv) {
      setForm({
        id: srv.id,
        name: srv.name,
        description: srv.description,
        transport: srv.transport,
        scope: srv.scope,
        command: srv.command ?? "",
        argsText: srv.args.join(" "),
        url: srv.url ?? "",
        envText: Object.entries(srv.env)
          .map(([k, v]) => `${k}=${v}`)
          .join("\n")
      });
    }
    dialogRef.current?.showModal();
  };

  const openCustomScriptEditor = async (srv: McpServerConfig) => {
    try {
      const res = await fetch(`/api/mcp/${encodeURIComponent(srv.id)}/script`);
      if (!res.ok) throw new Error("No custom Python script stored for this MCP server");
      const data = await res.json();
      setBuildForm({
        id: srv.id,
        name: srv.name,
        description: srv.description,
        scope: srv.scope,
        customCode: data.code,
        useCustomCode: true
      });
      setDialogMode("build");
      dialogRef.current?.showModal();
    } catch (err) {
      onError(err instanceof Error ? err.message : "Failed to load script");
    }
  };

  const submitPreset = async (e: React.FormEvent) => {
    e.preventDefault();
    const args = [...activePreset.args];
    const env: Record<string, string> = {};
    let url: string | null = activePreset.url ?? null;

    for (const f of activePreset.fields ?? []) {
      const val = (presetInputs[f.key] ?? "").trim();
      if (!val) continue;
      if (f.target === "arg") {
        if (f.argPrefix) args.push(f.argPrefix);
        args.push(val);
      } else if (f.target === "env") {
        env[f.key] = val;
      } else if (f.target === "url") {
        url = val;
      }
    }

    const payload: McpServerConfig = {
      id: activePreset.id,
      name: activePreset.name,
      description: activePreset.description,
      transport: activePreset.transport,
      scope: activePreset.scope,
      enabled: true,
      command: activePreset.transport === "stdio" ? (activePreset.command ?? null) : null,
      args,
      url,
      env
    };

    try {
      const res = await fetch("/api/mcp", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload)
      });
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        throw new Error(body.detail || `HTTP ${res.status}`);
      }
      dialogRef.current?.close();
      await loadServers();
      await loadExport(exportClient);
      onError(null);
    } catch (err) {
      onError(err instanceof Error ? err.message : "Failed to add preset MCP");
    }
  };

  const submitPasteJson = async (e: React.FormEvent) => {
    e.preventDefault();
    try {
      const res = await fetch("/api/mcp/import-json", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ raw_json: pasteJson, default_scope: "shared" })
      });
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        throw new Error(body.detail || `HTTP ${res.status}`);
      }
      setPasteJson("");
      dialogRef.current?.close();
      await loadServers();
      await loadExport(exportClient);
      onError(null);
    } catch (err) {
      onError(err instanceof Error ? err.message : "JSON import failed");
    }
  };

  const submitBuildMcp = async (e: React.FormEvent) => {
    e.preventDefault();
    try {
      const res = await fetch("/api/mcp/build", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          id: buildForm.id,
          name: buildForm.name,
          description: buildForm.description,
          scope: buildForm.scope,
          tools: buildTools,
          code: buildForm.useCustomCode && buildForm.customCode.trim() ? buildForm.customCode : null
        })
      });
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        throw new Error(body.detail || `HTTP ${res.status}`);
      }
      dialogRef.current?.close();
      await loadServers();
      await loadExport(exportClient);
      onError(null);
    } catch (err) {
      onError(err instanceof Error ? err.message : "Custom MCP build failed");
    }
  };

  const saveServer = async (e: React.FormEvent) => {
    e.preventDefault();
    const env: Record<string, string> = {};
    for (const line of form.envText.split("\n")) {
      const idx = line.indexOf("=");
      if (idx > 0) env[line.slice(0, idx).trim()] = line.slice(idx + 1).trim();
    }
    const payload: McpServerConfig = {
      id: form.id.trim().toLowerCase(),
      name: form.name.trim() || form.id.trim(),
      description: form.description.trim(),
      transport: form.transport,
      scope: form.scope,
      enabled: true,
      command: form.transport === "stdio" ? form.command.trim() : null,
      args: form.transport === "stdio" ? form.argsText.trim().split(/\s+/).filter(Boolean) : [],
      url: form.transport !== "stdio" ? form.url.trim() : null,
      env
    };
    try {
      const res = await fetch("/api/mcp", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload)
      });
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        throw new Error(body.detail || `HTTP ${res.status}`);
      }
      dialogRef.current?.close();
      await loadServers();
      await loadExport(exportClient);
      onError(null);
    } catch (err) {
      onError(err instanceof Error ? err.message : "Failed to save MCP server");
    }
  };

  const toggleServer = async (id: string, enabled: boolean) => {
    try {
      const res = await fetch(`/api/mcp/${encodeURIComponent(id)}/toggle?enabled=${enabled}`, {
        method: "POST"
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      await loadServers();
      await loadExport(exportClient);
    } catch (err) {
      onError(err instanceof Error ? err.message : "Toggle failed");
    }
  };

  const deleteServer = (id: string) => {
    onConfirm({
      title: `Delete MCP server "${id}"?`,
      message: `Remove "${id}" from Splitch's MCP registry?`,
      confirmLabel: "Delete MCP",
      danger: true,
      onConfirm: async () => {
        try {
          const res = await fetch(`/api/mcp/${encodeURIComponent(id)}`, { method: "DELETE" });
          if (!res.ok) throw new Error(`HTTP ${res.status}`);
          await loadServers();
          await loadExport(exportClient);
        } catch (err) {
          onError(err instanceof Error ? err.message : "Delete failed");
        }
      }
    });
  };

  const testServer = async (id: string) => {
    setTestingId(id);
    try {
      const res = await fetch(`/api/mcp/${encodeURIComponent(id)}/test`, { method: "POST" });
      const data: McpTestResult = await res.json();
      setTestResults((prev) => ({ ...prev, [id]: data }));
    } catch (err) {
      onError(err instanceof Error ? err.message : "MCP probe failed");
    } finally {
      setTestingId(null);
    }
  };

  const syncToNode = async (nodeId: string, client: "opencode" | "zed") => {
    if (!nodeId) return;
    setSyncMsg(null);
    try {
      const origin = window.location.origin;
      const res = await fetch(
        `/api/mcp/sync/${encodeURIComponent(nodeId)}/${client}?router_url=${encodeURIComponent(origin)}`,
        { method: "POST" }
      );
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
      setSyncMsg(`Synced ${client} config to ${nodeId}: ${data.path}`);
      onError(null);
    } catch (err) {
      onError(err instanceof Error ? err.message : `Sync to ${nodeId} failed`);
    }
  };

  const installedIds = new Set(servers.map((s) => s.id));

  return (
    <div className="tab-stack">
      <McpRegistryPane
        installedIds={installedIds}
        searchQuery={searchQuery}
        onSearchQueryChange={setSearchQuery}
        searchSource={searchSource}
        onSearchSourceChange={setSearchSource}
        searching={searching}
        searchResults={searchResults}
        onSearchSubmit={runMcpSearch}
        onOpenEditor={(mode) => openEditor(mode)}
        onOpenBuildMode={() => {
          setBuildForm((f) => ({ ...f, useCustomCode: false }));
          openEditor("build");
        }}
        onInstallRegistryResult={installRegistryResult}
        onOpenPresetDialog={openPresetDialog}
      />

      <section className="panel" aria-labelledby={tableCaptionId}>
        <div className="panel-head">
          <h2 id={tableCaptionId}>
            <Wrench size={14} aria-hidden="true" /> MCP Servers ({servers.length})
          </h2>
          <button type="button" className="btn btn--sm" onClick={loadServers}>
            <RefreshCw size={12} aria-hidden="true" /> Refresh
          </button>
        </div>

        <div tabIndex={0} role="region" aria-labelledby={tableCaptionId} className="table-wrapper table-wrapper--fit">
          <table className="data-table mcp-table">
            <colgroup>
              <col className="mcp-col-id" />
              <col className="mcp-col-target" />
              <col className="mcp-col-egress" />
              <col className="mcp-col-scope" />
              <col className="mcp-col-flag" />
              <col className="mcp-col-flag" />
              <col className="mcp-col-status" />
              <col className="mcp-col-actions" />
            </colgroup>
            <thead>
              <tr>
                <th scope="col">ID</th>
                <th scope="col">Transport / Target</th>
                <th scope="col">Egress</th>
                <th scope="col">Scope</th>
                <th scope="col">Enabled</th>
                <th scope="col" title="Attach to all chats">
                  Global
                </th>
                <th scope="col">Status</th>
                <th scope="col">Actions</th>
              </tr>
            </thead>
            <tbody>
              {servers.length === 0 ? (
                <tr>
                  <td colSpan={8} className="muted empty-cell">
                    No MCP servers.
                  </td>
                </tr>
              ) : (
                servers.map((s) => {
                  const tr = testResults[s.id];
                  const isCustomPy =
                    s.command === "python3" &&
                    s.args.some((a) => a.includes("mcp_servers/") && a.endsWith(".py"));
                  const egress =
                    s.egress ??
                    classifyClientMcpEgress({
                      transport: s.transport,
                      command: s.command,
                      args: s.args,
                      url: s.url,
                      envKeys: Object.keys(s.env)
                    }).kind;
                  const egressTarget = s.egress_target ?? s.url ?? "";
                  return (
                    <tr key={s.id}>
                      <th scope="row">
                        <code className="code-truncate" title={s.id}>{truncateMiddle(s.id, 24)}</code>
                        {s.description && <div className="muted truncate-line" title={s.description}>{s.description}</div>}
                      </th>
                      <td>
                        {(() => {
                          const targetText =
                            s.transport === "stdio"
                              ? `${s.command ?? ""} ${s.args.join(" ")}`.trim()
                              : (s.url ?? "");
                          return (
                            <>
                              <span className="pill">{s.transport}</span>{" "}
                              <code className="code-truncate" title={targetText}>
                                {truncateMiddle(targetText, 38)}
                              </code>
                            </>
                          );
                        })()}
                      </td>
                      <td>
                        {egress === "local" ? (
                          <span className="pill pill--ok" title="Runs locally; zero external data leak">
                            <ShieldCheck size={11} aria-hidden="true" /> Local
                          </span>
                        ) : (
                          <span
                            className="pill pill--warn"
                            title={`Advised: tool calls may send workspace context externally (${egressTarget})`}
                          >
                            <ShieldAlert size={11} aria-hidden="true" />{" "}
                            {egress === "remote_mcp" ? "Remote Egress" : "External API"}
                          </span>
                        )}
                      </td>
                      <td>{s.scope}</td>
                      <td>
                        <input
                          type="checkbox"
                          aria-label={`Enable ${s.id}`}
                          checked={s.enabled}
                          onChange={(e) => toggleServer(s.id, e.target.checked)}
                        />
                      </td>
                      <td>
                        <input
                          type="checkbox"
                          aria-label={`Use ${s.id} globally in all chats`}
                          checked={globalMcps.includes(s.id)}
                          onChange={(e) => void toggleGlobalMcp(s.id, e.target.checked)}
                        />
                      </td>
                      <td>
                        {tr ? (
                          tr.ok ? (
                            <span className="pill pill--ok" title={tr.tools.join(", ")}>
                              <CheckCircle2 size={12} aria-hidden="true" /> {tr.tools.length} tools (
                              {tr.latency_ms}ms)
                            </span>
                          ) : (
                            <span className="pill pill--err" title={tr.error ?? ""}>
                              <XCircle size={12} aria-hidden="true" /> {tr.error?.slice(0, 36)}
                            </span>
                          )
                        ) : (
                          <span className="muted">untested</span>
                        )}
                      </td>
                      <td>
                        <div className="row-actions">
                          <button
                            type="button"
                            className="btn btn--sm"
                            disabled={testingId === s.id}
                            onClick={() => testServer(s.id)}
                          >
                            <Play size={12} aria-hidden="true" /> Test
                          </button>
                          {isCustomPy && (
                            <button
                              type="button"
                              className="btn btn--sm"
                              onClick={() => openCustomScriptEditor(s)}
                            >
                              <Code2 size={12} aria-hidden="true" /> Code
                            </button>
                          )}
                          <button
                            type="button"
                            className="btn btn--sm"
                            onClick={() => openEditor("manual", s)}
                          >
                            Edit
                          </button>
                          <button
                            type="button"
                            className="btn btn--sm btn--danger"
                            aria-label={`Remove MCP server ${s.id}`}
                            title={`Remove ${s.id}`}
                            onClick={() => deleteServer(s.id)}
                          >
                            <Trash2 size={12} aria-hidden="true" />
                          </button>
                        </div>
                      </td>
                    </tr>
                  );
                })
              )}
            </tbody>
          </table>
        </div>
      </section>

      <section className="panel">
        <div className="panel-head">
          <h2>Client Config</h2>
          <div className="row-actions">
            <select
              aria-label="Target node"
              value={syncNodeId}
              onChange={(e) => setSyncNodeId(e.target.value)}
            >
              {nodes.map((n) => (
                <option key={n.node_id} value={n.node_id}>
                  {n.display_name} ({n.online ? "online" : "offline"})
                </option>
              ))}
            </select>
            <select
              aria-label="Client format"
              value={exportClient}
              onChange={(e) => setExportClient(e.target.value as "opencode" | "zed")}
            >
              <option value="opencode">OpenCode (opencode.json)</option>
              <option value="zed">Zed (settings.json)</option>
            </select>
            <button
              type="button"
              className="btn btn--sm btn--accent"
              disabled={!syncNodeId}
              onClick={() => syncToNode(syncNodeId, exportClient)}
            >
              <Send size={12} aria-hidden="true" /> Sync to {syncNodeId || "Node"} ({exportClient})
            </button>
          </div>
        </div>
        {syncMsg && <p className="pill pill--ok">{syncMsg}</p>}
        <pre className="code-preview">{exportPreview}</pre>
      </section>

      <McpConfigDialog
        dialogRef={dialogRef}
        dialogTitleId={dialogTitleId}
        dialogMode={dialogMode}
        onDialogModeChange={setDialogMode}
        activePreset={activePreset}
        presetInputs={presetInputs}
        onPresetInputsChange={setPresetInputs}
        onApplyPresetToManual={applyPresetToManual}
        onSubmitPreset={submitPreset}
        pasteJson={pasteJson}
        onPasteJsonChange={setPasteJson}
        onSubmitPasteJson={submitPasteJson}
        buildForm={buildForm}
        onBuildFormChange={setBuildForm}
        buildTools={buildTools}
        onBuildToolsChange={setBuildTools}
        onSubmitBuildMcp={submitBuildMcp}
        form={form}
        onFormChange={setForm}
        onSaveServer={saveServer}
        nodes={nodes}
      />
    </div>
  );
}
