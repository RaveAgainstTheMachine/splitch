import { useState } from "react";
import { KeyRound, Save } from "lucide-react";
import { SettingsSectionHeader } from "./SettingsSectionHeader";
import type {
  AuthStatusResponse,
  RotateAgentKeysResponse,
  RotateKeyResponse,
  RotateTlsResponse,
  RuntimeSettings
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
  routerHostLabel?: string;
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
  routerHostLabel,
  onSavedNotice,
  onLocalError
}: SecurityKeysPaneProps) {
  const [tlsBusy, setTlsBusy] = useState(false);
  const [tlsNotice, setTlsNotice] = useState<string | null>(null);
  const [keyBusy, setKeyBusy] = useState(false);
  const [rotatedApiKey, setRotatedApiKey] = useState<string | null>(null);
  const [keyNotice, setKeyNotice] = useState<string | null>(null);

  return (
    <div className="settings-stack">
      <SettingsSectionHeader
        title="Auth, Keys & TLS"
        description="API key rotation, Ed25519 agent signing keys, Cluster Root CA, HSTS, CORS, and login limits."
        scope="router"
        scopeLabel={`ROUTER HOST · ${routerHostLabel || settings.router_host_label || "router"}`}
      />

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
        <span className="pill pill--ok">SSRF Guard: Active</span>
      </div>

      <form className="settings-stack" onSubmit={saveSettings}>
        <div className="settings-subcard">
          <div className="panel-head">
            <strong>Transport &amp; Access Policy</strong>
          </div>
          <div className="settings-row">
            <div className="settings-row__label">
              <span>HSTS Header</span>
              <span className="muted settings-row__hint">
                Send Strict-Transport-Security on HTTPS / proxied TLS requests.
              </span>
            </div>
            <label className="gaming-toggle settings-row__control">
              <input
                type="checkbox"
                {...({ switch: "" } as Record<string, string>)}
                checked={settings.hsts_enabled}
                onChange={(e) => setSettings({ ...settings, hsts_enabled: e.target.checked })}
              />
              <span>{settings.hsts_enabled ? "Enabled" : "Off"}</span>
            </label>
          </div>
          <div className="settings-row">
            <div className="settings-row__label">
              <span>Trusted Reverse Proxy IPs / CIDRs</span>
              <span className="muted settings-row__hint">
                Addresses allowed to supply X-Forwarded-* headers.
              </span>
            </div>
            <input
              className="settings-row__control"
              aria-label="Trusted Reverse Proxy IPs / CIDRs"
              value={settings.trusted_proxies}
              onChange={(e) => setSettings({ ...settings, trusted_proxies: e.target.value })}
              placeholder="127.0.0.1,::1"
            />
          </div>
          <div className="settings-row">
            <div className="settings-row__label">
              <span>Allowed CORS Origins</span>
              <span className="muted settings-row__hint">
                Comma-separated list of external browser origins permitted by CSRF/CORS.
              </span>
            </div>
            <input
              className="settings-row__control"
              aria-label="Allowed CORS Origins"
              value={originsText}
              onChange={(e) => setOriginsText(e.target.value)}
              placeholder="https://ai.example.com"
            />
          </div>
          <div className="settings-row">
            <div className="settings-row__label">
              <span>Max Failed Login Attempts</span>
              <span className="muted settings-row__hint">
                Failed attempts before temporary IP backoff (1–100).
              </span>
            </div>
            <input
              className="settings-row__control"
              aria-label="Max Failed Login Attempts"
              type="number"
              min={1}
              max={100}
              value={settings.login_max_attempts}
              onChange={(e) =>
                setSettings({ ...settings, login_max_attempts: Number(e.target.value) })
              }
            />
          </div>
          <div className="settings-row">
            <div className="settings-row__label">
              <span>Login Rate-Limit Window (seconds)</span>
              <span className="muted settings-row__hint">
                Sliding window for login backoff (5–3600s).
              </span>
            </div>
            <input
              className="settings-row__control"
              aria-label="Login Rate-Limit Window (seconds)"
              type="number"
              min={5}
              max={3600}
              value={settings.login_window_s}
              onChange={(e) => setSettings({ ...settings, login_window_s: Number(e.target.value) })}
            />
          </div>
        </div>

        <div className="row-actions row-actions--wrap">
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
          <button type="submit" className="btn btn--accent ms-auto" disabled={saving}>
            <Save size={13} aria-hidden="true" />
            {saving ? "Saving…" : "Save Security Settings"}
          </button>
        </div>
        {tlsNotice && <div className="pill pill--ok sec-tls-notice">{tlsNotice}</div>}
      </form>

      <div className="settings-subcard settings-stack">
        <div className="panel-head panel-head--wrap">
          <strong>
            <KeyRound size={14} aria-hidden="true" /> Key &amp; Certificate Rotation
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
        <div className="row-actions row-actions--wrap">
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
    </div>
  );
}
