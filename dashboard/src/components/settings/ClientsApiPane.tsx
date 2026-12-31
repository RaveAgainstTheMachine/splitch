import { Check, Copy, Play, Send } from "lucide-react";
import { CLIENTS, type ClientId, PUSHABLE_CLIENTS } from "./clientSnippets";
import { SettingsSectionHeader } from "./SettingsSectionHeader";
import type { ClientProbeResponse, NodeStatus, RuntimeSettings } from "../../types";

export function ClientsApiPane({
  settings,
  clientId,
  setClientId,
  clientModel,
  setClientModel,
  customBaseUrl,
  setCustomBaseUrl,
  availableModels,
  snippet,
  copiedKey,
  copyText,
  onlineNodes,
  pushNodeId,
  setPushNodeId,
  pushing,
  pushResult,
  setPushResult,
  pushClientConfig,
  probeBusy,
  probeResults,
  runProbe
}: {
  settings: RuntimeSettings | null;
  clientId: ClientId;
  setClientId: (id: ClientId) => void;
  clientModel: string;
  setClientModel: (m: string) => void;
  customBaseUrl: string;
  setCustomBaseUrl: (u: string) => void;
  availableModels: string[];
  snippet: { runCmd: string; configTitle?: string; configBody?: string };
  copiedKey: string | null;
  copyText: (key: string, text: string) => Promise<void>;
  onlineNodes: NodeStatus[];
  pushNodeId: string;
  setPushNodeId: (id: string) => void;
  pushing: boolean;
  pushResult: string | null;
  setPushResult: (msg: string | null) => void;
  pushClientConfig: () => Promise<void>;
  probeBusy: string | null;
  probeResults: Record<string, ClientProbeResponse>;
  runProbe: (
    protocol:
      | "models"
      | "openai_chat"
      | "openai_responses"
      | "anthropic_messages"
      | "anthropic_count_tokens"
  ) => Promise<void>;
}) {
  return (
    <div className="settings-stack">
      <SettingsSectionHeader
        title="Clients & API"
        description="Ready-to-run OpenAI, Anthropic, Responses, and MCP configs for your cluster endpoint."
        scope="cluster"
        scopeLabel="CLUSTER-WIDE"
      />

      <div className="two-col">
        <label className="media-field">
          <span>Model / Alias</span>
          <select value={clientModel} onChange={(e) => setClientModel(e.target.value)}>
            {availableModels.map((m) => (
              <option key={m} value={m}>
                {m}
              </option>
            ))}
          </select>
        </label>
        <label className="media-field">
          <span>Base URL Override</span>
          <input
            type="url"
            value={customBaseUrl}
            onChange={(e) => setCustomBaseUrl(e.target.value)}
            placeholder={settings?.public_url || window.location.origin}
          />
        </label>
      </div>

      <div className="client-pill-row" role="group" aria-label="CLI and IDE clients">
        {CLIENTS.map((c) => (
          <button
            key={c.id}
            type="button"
            className={`btn btn--sm ${clientId === c.id ? "btn--accent" : ""}`}
            aria-pressed={clientId === c.id}
            onClick={() => {
              setClientId(c.id);
              setPushResult(null);
            }}
          >
            {c.label}
          </button>
        ))}
      </div>

      <div className="snippet-card">
        <div className="snippet-card__head">
          <span className="muted">
            Command · {CLIENTS.find((c) => c.id === clientId)?.proto}
          </span>
          <button
            type="button"
            className="btn btn--sm"
            onClick={() => void copyText("run", snippet.runCmd)}
          >
            {copiedKey === "run" ? <Check size={12} /> : <Copy size={12} />}
            {copiedKey === "run" ? "Copied" : "Copy"}
          </button>
        </div>
        <pre className="snippet-pre">
          <code>{snippet.runCmd}</code>
        </pre>
      </div>

      {snippet.configBody && (
        <div className="snippet-card">
          <div className="snippet-card__head">
            <code>{snippet.configTitle}</code>
            <button
              type="button"
              className="btn btn--sm"
              onClick={() => void copyText("cfg", snippet.configBody ?? "")}
            >
              {copiedKey === "cfg" ? <Check size={12} /> : <Copy size={12} />}
              {copiedKey === "cfg" ? "Copied" : "Copy"}
            </button>
          </div>
          <pre className="snippet-pre">
            <code>{snippet.configBody}</code>
          </pre>
        </div>
      )}

      {PUSHABLE_CLIENTS.has(clientId) && onlineNodes.length > 0 && (
        <div className="settings-subcard">
          <div className="panel-head panel-head--wrap">
            <strong>Push Config to Node</strong>
            <div className="row-actions row-actions--wrap">
              <select
                aria-label="Target node for config push"
                value={pushNodeId}
                onChange={(e) => setPushNodeId(e.target.value)}
              >
                {onlineNodes.map((n) => (
                  <option key={n.node_id} value={n.node_id}>
                    {n.display_name} ({n.node_id})
                  </option>
                ))}
              </select>
              <button
                type="button"
                className="btn btn--sm btn--accent"
                disabled={pushing}
                onClick={() => void pushClientConfig()}
              >
                <Send size={12} aria-hidden="true" />
                {pushing ? "Pushing…" : `Write to ${pushNodeId}`}
              </button>
            </div>
          </div>
          {pushResult && <p className="pill pill--ok">{pushResult}</p>}
        </div>
      )}

      {clientId === "claude_code" && (
        <p className="muted sec-tls-notice">
          Native Anthropic <code>/v1/messages</code> &amp; <code>/v1/messages/count_tokens</code>{" "}
          adapter translates streaming, thinking blocks, and tool calls to any local engine.
          Standard <code>claude-sonnet-*</code> / <code>claude-opus-*</code> requests map
          automatically to <code>heavy</code>, and <code>claude-haiku-*</code> maps to{" "}
          <code>fast</code>.
        </p>
      )}

      <div className="settings-subcard">
        <div className="panel-head panel-head--wrap">
          <strong>Live Protocol Probe</strong>
          <div className="row-actions row-actions--wrap">
            {(
              [
                { id: "models", label: "/v1/models" },
                { id: "openai_chat", label: "/v1/chat/completions" },
                { id: "openai_responses", label: "/v1/responses" },
                { id: "anthropic_messages", label: "/v1/messages" },
                { id: "anthropic_count_tokens", label: "/v1/messages/count_tokens" }
              ] as const
            ).map((p) => (
              <button
                key={p.id}
                type="button"
                className="btn btn--sm"
                disabled={probeBusy !== null}
                onClick={() => void runProbe(p.id)}
              >
                <Play size={11} aria-hidden="true" />
                {probeBusy === p.id ? "Testing…" : p.label}
              </button>
            ))}
          </div>
        </div>
        {Object.values(probeResults).length > 0 && (
          <div className="probe-list">
            {Object.values(probeResults).map((pr) => (
              <div key={pr.protocol} className="probe-row">
                <code>{pr.endpoint}</code>
                <span className={`pill ${pr.ok ? "pill--ok" : "pill--err"}`}>
                  HTTP {pr.status_code} · {pr.latency_ms}ms
                </span>
                <span className="muted probe-row__snippet">
                  {pr.ok
                    ? `${pr.resolved_model}${pr.snippet ? ` — ${pr.snippet}` : ""}`
                    : pr.error}
                </span>
              </div>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}
