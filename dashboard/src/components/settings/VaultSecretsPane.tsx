import { Lock } from "lucide-react";
import { SettingsSectionHeader } from "./SettingsSectionHeader";
import type { RuntimeSettings } from "../../types";

export function VaultSecretsPane({
  settings,
  routerHostLabel,
  secretInputs,
  setSecretInputs,
  secretBusy,
  saveSecretKey,
  clearSecretKey
}: {
  settings: RuntimeSettings;
  routerHostLabel: string;
  secretInputs: { brave_api_key: string; tavily_api_key: string; hf_token: string };
  setSecretInputs: React.Dispatch<
    React.SetStateAction<{ brave_api_key: string; tavily_api_key: string; hf_token: string }>
  >;
  secretBusy: string | null;
  saveSecretKey: (name: "brave_api_key" | "tavily_api_key" | "hf_token") => Promise<void>;
  clearSecretKey: (name: "brave_api_key" | "tavily_api_key" | "hf_token") => Promise<void>;
}) {
  const items = [
    {
      name: "hf_token" as const,
      label: "Hugging Face Token (HF_TOKEN)",
      hint: "Used for gated model downloads from Hugging Face Hub.",
      isSet: settings.hf_token_set,
      placeholder: "hf_..."
    },
    {
      name: "brave_api_key" as const,
      label: "Brave Search API Key",
      hint: "Write-only credential for Brave web search provider.",
      isSet: settings.brave_api_key_set,
      placeholder: "BSA..."
    },
    {
      name: "tavily_api_key" as const,
      label: "Tavily API Key",
      hint: "Write-only credential for Tavily AI web search provider.",
      isSet: settings.tavily_api_key_set,
      placeholder: "tvly-..."
    }
  ];

  return (
    <div className="settings-stack">
      <SettingsSectionHeader
        title="Encrypted Vault"
        description="Write-only API credentials stored AES-256-GCM encrypted on the router host."
        scope="router"
        scopeLabel={`ROUTER HOST · ${routerHostLabel}`}
      />

      <div className="settings-subcard settings-stack">
        <div className="panel-head">
          <strong>
            <Lock size={13} aria-hidden="true" /> Stored Credentials (Write-Only)
          </strong>
          <span className="pill pill--ok">AES-256-GCM</span>
        </div>

        {items.map((item) => (
          <div key={item.name} className="settings-vault-row">
            <div className="settings-row__label">
              <div className="row-actions row-actions--tight">
                <span className={`pill ${item.isSet ? "pill--ok" : ""}`}>
                  {item.isSet ? "Set" : "Unset"}
                </span>
                <span>{item.label}</span>
              </div>
              <span className="muted settings-row__hint">{item.hint}</span>
            </div>
            <div className="settings-vault-row__actions">
              <input
                type="password"
                autoComplete="off"
                aria-label={item.label}
                value={secretInputs[item.name]}
                onChange={(e) =>
                  setSecretInputs((prev) => ({ ...prev, [item.name]: e.target.value }))
                }
                placeholder={item.isSet ? "•••••••• (replace)" : item.placeholder}
              />
              <button
                type="button"
                className="btn btn--sm btn--accent"
                disabled={secretBusy !== null || !secretInputs[item.name].trim()}
                onClick={() => void saveSecretKey(item.name)}
              >
                Save Key
              </button>
              {item.isSet && (
                <button
                  type="button"
                  className="btn btn--sm btn--danger"
                  disabled={secretBusy !== null}
                  onClick={() => void clearSecretKey(item.name)}
                >
                  Clear
                </button>
              )}
            </div>
          </div>
        ))}
      </div>

      <p className="muted sec-tls-notice">
        Manage additional custom <code>vault:*</code> secrets and <code>allowed_hosts</code>{" "}
        bindings via <code>splitch secret set &lt;name&gt; --allowed-host &lt;host&gt;</code>.
      </p>
    </div>
  );
}
