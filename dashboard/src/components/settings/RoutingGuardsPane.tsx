import { Save } from "lucide-react";
import { SettingsSectionHeader } from "./SettingsSectionHeader";
import type { ControlState, DashboardSnapshot, RuntimeSettings } from "../../types";

export function RoutingGuardsPane({
  settings,
  setSettings,
  snapshot,
  controlBusy,
  patchClusterControl,
  saving,
  saveSettings
}: {
  settings: RuntimeSettings;
  setSettings: React.Dispatch<React.SetStateAction<RuntimeSettings | null>>;
  snapshot: DashboardSnapshot | null;
  controlBusy: boolean;
  patchClusterControl: (patch: Partial<ControlState>) => Promise<void>;
  saving: boolean;
  saveSettings: (e: React.FormEvent) => Promise<void>;
}) {
  return (
    <form className="settings-stack" onSubmit={saveSettings}>
      <SettingsSectionHeader
        title="Routing & GPU Yield"
        description="Cluster-wide VRAM preemption thresholds, failover hysteresis, and request routing."
        scope="cluster"
        scopeLabel="CLUSTER-WIDE"
      />

      <div className="settings-subcard">
        <div className="panel-head">
          <strong>Live Cluster Overrides</strong>
          <div className="row-actions row-actions--wrap">
            <span className="pill pill--ok">Model-Aware VRAM Fit</span>
            <span className="pill pill--ok">Pre-Stream Failover</span>
          </div>
        </div>
        <div className="settings-row">
          <div className="settings-row__label">
            <span>Manual Gaming Mode</span>
            <span className="muted settings-row__hint">
              Immediately yield all gaming GPUs and route traffic to standby nodes.
            </span>
          </div>
          <label className="gaming-toggle settings-row__control">
            <input
              type="checkbox"
              {...({ switch: "" } as Record<string, string>)}
              disabled={controlBusy}
              checked={Boolean(snapshot?.control.gaming_mode)}
              onChange={(e) => void patchClusterControl({ gaming_mode: e.target.checked })}
            />
            <span>{snapshot?.control.gaming_mode ? "Yielding" : "Auto"}</span>
          </label>
        </div>
        <div className="settings-row">
          <div className="settings-row__label">
            <span>Force Routing Target</span>
            <span className="muted settings-row__hint">
              Pin all requests to a single node or let Splitch choose automatically.
            </span>
          </div>
          <select
            className="settings-row__control"
            aria-label="Force Routing Target"
            disabled={controlBusy}
            value={snapshot?.control.force_node ?? "auto"}
            onChange={(e) => void patchClusterControl({ force_node: e.target.value })}
          >
            <option value="auto">Auto Split (Hardware-Aware)</option>
            {(snapshot?.nodes ?? []).map((n) => (
              <option key={n.node_id} value={n.node_id}>
                Force {n.display_name} ({n.node_id})
              </option>
            ))}
          </select>
        </div>
      </div>

      <div className="settings-subcard">
        <div className="panel-head">
          <strong>GPU Auto-Yield &amp; VRAM Guards</strong>
        </div>
        <div className="settings-row">
          <div className="settings-row__label">
            <span>Non-LLM VRAM Yield Threshold (MB)</span>
            <span className="muted settings-row__hint">
              Trigger yield when external apps/games exceed this VRAM usage.
            </span>
          </div>
          <input
            className="settings-row__control"
            aria-label="Non-LLM VRAM Yield Threshold (MB)"
            type="number"
            min={256}
            max={262144}
            value={settings.non_llm_vram_threshold_mb}
            onChange={(e) =>
              setSettings({ ...settings, non_llm_vram_threshold_mb: Number(e.target.value) })
            }
          />
        </div>
        <div className="settings-row">
          <div className="settings-row__label">
            <span>Min Free VRAM Guard (MB)</span>
            <span className="muted settings-row__hint">
              Minimum free VRAM required before placing a model on a GPU.
            </span>
          </div>
          <input
            className="settings-row__control"
            aria-label="Min Free VRAM Guard (MB)"
            type="number"
            min={0}
            max={262144}
            value={settings.min_vram_free_mb}
            onChange={(e) =>
              setSettings({ ...settings, min_vram_free_mb: Number(e.target.value) })
            }
          />
        </div>
        <div className="settings-row">
          <div className="settings-row__label">
            <span>Max External GPU Util (%)</span>
            <span className="muted settings-row__hint">
              Yield GPU if non-LLM compute utilization sustains above this percentage.
            </span>
          </div>
          <input
            className="settings-row__control"
            aria-label="Max External GPU Util (%)"
            type="number"
            min={10}
            max={100}
            value={settings.max_external_gpu_util_percent}
            onChange={(e) =>
              setSettings({
                ...settings,
                max_external_gpu_util_percent: Number(e.target.value)
              })
            }
          />
        </div>
        <div className="settings-row">
          <div className="settings-row__label">
            <span>Yield Cooldown (seconds)</span>
            <span className="muted settings-row__hint">
              Wait period before reclaiming a GPU after an app exits.
            </span>
          </div>
          <input
            className="settings-row__control"
            aria-label="Yield Cooldown (seconds)"
            type="number"
            min={0}
            max={3600}
            value={settings.yield_cooldown_s}
            onChange={(e) =>
              setSettings({ ...settings, yield_cooldown_s: Number(e.target.value) })
            }
          />
        </div>
        <div className="settings-row">
          <div className="settings-row__label">
            <span>Auto-evict LLM models on yield</span>
            <span className="muted settings-row__hint">
              Unload active models from VRAM so games do not spill over PCIe.
            </span>
          </div>
          <label className="gaming-toggle settings-row__control">
            <input
              type="checkbox"
              {...({ switch: "" } as Record<string, string>)}
              checked={settings.auto_evict_on_yield}
              onChange={(e) =>
                setSettings({ ...settings, auto_evict_on_yield: e.target.checked })
              }
            />
            <span>{settings.auto_evict_on_yield ? "Enabled" : "Disabled"}</span>
          </label>
        </div>
      </div>

      <div className="settings-subcard">
        <div className="panel-head">
          <strong>Router Polling &amp; Health Hysteresis</strong>
        </div>
        <div className="settings-row">
          <div className="settings-row__label">
            <span>Poll Interval (seconds)</span>
            <span className="muted settings-row__hint">
              Telemetry polling cadence from router to worker agents.
            </span>
          </div>
          <input
            className="settings-row__control"
            aria-label="Poll Interval (seconds)"
            type="number"
            step={0.5}
            min={1}
            max={60}
            value={settings.poll_interval_s}
            onChange={(e) =>
              setSettings({ ...settings, poll_interval_s: Number(e.target.value) })
            }
          />
        </div>
        <div className="settings-row">
          <div className="settings-row__label">
            <span>Offline Threshold (failed polls)</span>
            <span className="muted settings-row__hint">
              Consecutive failed polls before marking a node offline (1–20).
            </span>
          </div>
          <input
            className="settings-row__control"
            aria-label="Offline Threshold (failed polls)"
            data-testid="health-offline-threshold-input"
            type="number"
            min={1}
            max={20}
            value={settings.health_offline_threshold ?? 3}
            onChange={(e) =>
              setSettings({ ...settings, health_offline_threshold: Number(e.target.value) })
            }
          />
        </div>
        <div className="settings-row">
          <div className="settings-row__label">
            <span>Online Threshold (healthy polls)</span>
            <span className="muted settings-row__hint">
              Consecutive healthy polls required to restore a node online (1–10).
            </span>
          </div>
          <input
            className="settings-row__control"
            aria-label="Online Threshold (healthy polls)"
            data-testid="health-online-threshold-input"
            type="number"
            min={1}
            max={10}
            value={settings.health_online_threshold ?? 2}
            onChange={(e) =>
              setSettings({ ...settings, health_online_threshold: Number(e.target.value) })
            }
          />
        </div>
        <div className="settings-row">
          <div className="settings-row__label">
            <span>Auto-Heavy Char Threshold</span>
            <span className="muted settings-row__hint">
              Promote prompts longer than this character count to the heavy tier.
            </span>
          </div>
          <input
            className="settings-row__control"
            aria-label="Auto-Heavy Char Threshold"
            type="number"
            min={500}
            max={500000}
            value={settings.auto_heavy_char_threshold}
            onChange={(e) =>
              setSettings({ ...settings, auto_heavy_char_threshold: Number(e.target.value) })
            }
          />
        </div>
        <div className="settings-row">
          <div className="settings-row__label">
            <span>Max Routing Traces</span>
            <span className="muted settings-row__hint">
              Maximum recent routing trace records kept in memory.
            </span>
          </div>
          <input
            className="settings-row__control"
            aria-label="Max Routing Traces"
            type="number"
            min={10}
            max={1000}
            value={settings.max_traces}
            onChange={(e) => setSettings({ ...settings, max_traces: Number(e.target.value) })}
          />
        </div>
        <div className="settings-row">
          <div className="settings-row__label">
            <span>Public / Proxy Base URL</span>
            <span className="muted settings-row__hint">
              External URL used in generated client configs and join commands.
            </span>
          </div>
          <input
            className="settings-row__control"
            aria-label="Public / Proxy Base URL"
            type="url"
            value={settings.public_url}
            onChange={(e) => setSettings({ ...settings, public_url: e.target.value })}
            placeholder="https://ai.example.com"
          />
        </div>
      </div>

      <div className="row-actions">
        <button type="submit" className="btn btn--accent ms-auto" disabled={saving}>
          <Save size={13} aria-hidden="true" />
          {saving ? "Saving…" : "Save Settings"}
        </button>
      </div>
    </form>
  );
}
