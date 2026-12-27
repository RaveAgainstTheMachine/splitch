import { useState } from "react";
import { ExternalLink, KeyRound, Save, ShieldAlert, ShieldCheck } from "lucide-react";
import type {
  AuthStatusResponse,
  RotateAgentKeysResponse,
  RotateKeyResponse,
  RotateTlsResponse,
  RuntimeSettings,
  SecurityAuditReport
} from "../../types";

export interface SecurityKeysPaneProps {
  settings: RuntimeSettings;
  setSettings: React.Dispatch<React.SetStateAction<RuntimeSettings | null>>;
  originsText: string;
  setOriginsText: (val: string) => void;
  saving: boolean;
  saveSettings: (e: React.FormEvent) => Promise<void>;
  authStatus: AuthStatusResponse | null;
  setAuthStatus: React.Dispatch<React.SetStateAction<AuthStatusResponse | null>>;
  onSavedNotice?: (msg: string) => void;
  onLocalError?: (msg: string | null) => void;
}

export function SecurityKeysPane({
  settings,
  setSettings,
  originsText,
  setOriginsText,
  saving,
  saveSettings,
  authStatus,
  setAuthStatus,
  onSavedNotice,
  onLocalError
}: SecurityKeysPaneProps) {
  const [tlsBusy, setTlsBusy] = useState(false);
  const [tlsNotice, setTlsNotice] = useState<string | null>(null);
  const [keyBusy, setKeyBusy] = useState(false);
  const [rotatedApiKey, setRotatedApiKey] = useState<string | null>(null);
  const [keyNotice, setKeyNotice] = useState<string | null>(null);
  const [auditReport, setAuditReport] = useState<SecurityAuditReport | null>(null);
  const [auditing, setAuditing] = useState(false);
  const [includeCve, setIncludeCve] = useState(true);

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

  return (
    <>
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
        {tlsNotice && <div className="pill pill--ok sec-tls-notice">{tlsNotice}</div>}
      </form>

      <div className="settings-subcard">
        <div className="panel-head">
          <strong>
            <KeyRound size={14} aria-hidden="true" /> Key &amp; Certificate Management
          </strong>
          {authStatus && (
            <span
              className={`pill ${authStatus.key_source === "auto_generated" ? "pill--ok" : "pill--accent"}`}
            >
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
                setKeyNotice(
                  `Regenerated TLS certificate (${rot.certfile}); restart router to serve new cert.`
                );
                onSavedNotice?.("TLS certificate regenerated");
              } catch (err) {
                onLocalError?.(
                  err instanceof Error ? err.message : "TLS certificate regeneration failed"
                );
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
          Cross-checks installed Python, dashboard, and MCP packages against OSV.dev advisories
          (on-demand only), verifies engine binary SHA-256 digests, and flags unpinned MCPs or risky
          SKILL.md patterns.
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
                MCP: <strong>{auditReport.mcp_checked}</strong> · Skills:{" "}
                <strong>{auditReport.skills_checked}</strong> · Binaries:{" "}
                <strong>{auditReport.binaries_checked}</strong>
              </span>
              <span className="muted">
                OSV: <strong>{auditReport.osv_status}</strong>
              </span>
            </div>

            {auditReport.findings.length === 0 ? (
              <p className="muted sec-audit-empty">
                <ShieldCheck size={13} aria-hidden="true" /> No supply-chain, CVE, or binary
                integrity findings.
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
                    {f.remediation && <div className="audit-row__remediation">{f.remediation}</div>}
                  </li>
                ))}
              </ul>
            )}
          </>
        )}
      </div>
    </>
  );
}
