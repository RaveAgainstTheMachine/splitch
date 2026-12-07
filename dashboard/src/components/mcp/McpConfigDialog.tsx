import type { FormEvent, RefObject } from "react";
import { AlertTriangle, Hammer, Plus } from "lucide-react";
import type { McpServerConfig, McpToolSpec, NodeStatus } from "../../types";
import { classifyClientMcpEgress } from "../../utils/mcp";
import type { DialogMode, McpPreset } from "./mcpPresets";

export interface BuildFormState {
  id: string;
  name: string;
  description: string;
  scope: string;
  customCode: string;
  useCustomCode: boolean;
}

export interface ManualFormState {
  id: string;
  name: string;
  description: string;
  transport: McpServerConfig["transport"];
  scope: string;
  command: string;
  argsText: string;
  url: string;
  envText: string;
}

export interface McpConfigDialogProps {
  dialogRef: RefObject<HTMLDialogElement | null>;
  dialogTitleId: string;
  dialogMode: DialogMode;
  onDialogModeChange: (mode: DialogMode) => void;
  activePreset: McpPreset;
  presetInputs: Record<string, string>;
  onPresetInputsChange: React.Dispatch<React.SetStateAction<Record<string, string>>>;
  onApplyPresetToManual: (preset: McpPreset, inputs: Record<string, string>) => void;
  onSubmitPreset: (e: FormEvent) => void | Promise<void>;
  pasteJson: string;
  onPasteJsonChange: (v: string) => void;
  onSubmitPasteJson: (e: FormEvent) => void | Promise<void>;
  buildForm: BuildFormState;
  onBuildFormChange: (next: BuildFormState) => void;
  buildTools: McpToolSpec[];
  onBuildToolsChange: React.Dispatch<React.SetStateAction<McpToolSpec[]>>;
  onSubmitBuildMcp: (e: FormEvent) => void | Promise<void>;
  form: ManualFormState;
  onFormChange: (next: ManualFormState) => void;
  onSaveServer: (e: FormEvent) => void | Promise<void>;
  nodes: NodeStatus[];
}

export function McpConfigDialog({
  dialogRef,
  dialogTitleId,
  dialogMode,
  onDialogModeChange,
  activePreset,
  presetInputs,
  onPresetInputsChange,
  onApplyPresetToManual,
  onSubmitPreset,
  pasteJson,
  onPasteJsonChange,
  onSubmitPasteJson,
  buildForm,
  onBuildFormChange,
  buildTools,
  onBuildToolsChange,
  onSubmitBuildMcp,
  form,
  onFormChange,
  onSaveServer,
  nodes
}: McpConfigDialogProps) {
  return (
    <dialog
      ref={dialogRef}
      aria-labelledby={dialogTitleId}
      {...({ closedby: "any" } as Record<string, string>)}
    >
      <div className="panel-head">
        <h2 id={dialogTitleId}>
          {dialogMode === "preset"
            ? activePreset.name
            : dialogMode === "json"
              ? "Import JSON"
              : dialogMode === "build"
                ? "Build Python MCP"
                : "Manual MCP"}
        </h2>
        <div className="dialog-modes" role="group" aria-label="Configuration mode">
          {(
            [
              { id: "preset", label: "Preset" },
              { id: "json", label: "Paste JSON" },
              { id: "build", label: "Build Python" },
              { id: "manual", label: "Manual" }
            ] as const
          ).map((m) => (
            <button
              key={m.id}
              type="button"
              className={`btn btn--sm ${dialogMode === m.id ? "btn--accent" : ""}`}
              aria-pressed={dialogMode === m.id}
              onClick={() => {
                if (m.id === "manual" && dialogMode === "preset") {
                  onApplyPresetToManual(activePreset, presetInputs);
                }
                onDialogModeChange(m.id);
              }}
            >
              {m.label}
            </button>
          ))}
        </div>
      </div>

      {dialogMode === "preset" && (
        <form className="modal-form" onSubmit={onSubmitPreset}>
          <p className="muted" style={{ margin: 0 }}>
            {activePreset.description} — runs{" "}
            <code>
              {activePreset.transport === "stdio"
                ? `${activePreset.command ?? ""} ${activePreset.args.join(" ")}`
                : "HTTP/SSE endpoint"}
            </code>
          </p>
          {(() => {
            const eg = classifyClientMcpEgress({
              transport: activePreset.transport,
              command: activePreset.command,
              args: activePreset.args,
              url: presetInputs.url || activePreset.url,
              envKeys: (activePreset.fields ?? [])
                .filter((f) => f.target === "env")
                .map((f) => f.key)
            });
            if (eg.kind !== "local") {
              return (
                <div role="alert" className="banner banner--warn" style={{ fontSize: "0.78rem" }}>
                  <AlertTriangle size={14} aria-hidden="true" />{" "}
                  External egress: <code>{eg.target ?? "external endpoint"}</code>
                </div>
              );
            }
            return null;
          })()}
          {(activePreset.fields ?? []).map((f, idx) => (
            <label key={f.key}>
              {f.label}
              <input
                autoFocus={idx === 0}
                required={f.required}
                value={presetInputs[f.key] ?? ""}
                onChange={(e) =>
                  onPresetInputsChange((prev) => ({ ...prev, [f.key]: e.target.value }))
                }
                placeholder={f.placeholder}
              />
            </label>
          ))}
          <div className="modal-actions">
            <button
              type="button"
              className="btn"
              onClick={() => {
                onApplyPresetToManual(activePreset, presetInputs);
                onDialogModeChange("manual");
              }}
            >
              Customize in Manual →
            </button>
            <button type="button" className="btn" onClick={() => dialogRef.current?.close()}>
              Cancel
            </button>
            <button type="submit" className="btn btn--accent">
              Add {activePreset.name}
            </button>
          </div>
        </form>
      )}

      {dialogMode === "json" && (
        <form className="modal-form" onSubmit={onSubmitPasteJson}>
          <label>
            MCP JSON
            <textarea
              required
              autoFocus
              rows={10}
              value={pasteJson}
              onChange={(e) => onPasteJsonChange(e.target.value)}
              placeholder={`{\n  "mcpServers": {\n    "fetch": { "command": "uvx", "args": ["mcp-server-fetch"] }\n  }\n}`}
            />
          </label>
          <div className="modal-actions">
            <button type="button" className="btn" onClick={() => dialogRef.current?.close()}>
              Cancel
            </button>
            <button type="submit" className="btn btn--accent">
              Import JSON
            </button>
          </div>
        </form>
      )}

      {dialogMode === "build" && (
        <form className="modal-form" onSubmit={onSubmitBuildMcp}>
          <div className="two-col">
            <label>
              Server ID
              <input
                required
                autoFocus
                value={buildForm.id}
                onChange={(e) => onBuildFormChange({ ...buildForm, id: e.target.value })}
                placeholder="homelab-tools"
              />
            </label>
            <label>
              Scope
              <select
                value={buildForm.scope}
                onChange={(e) =>
                  onBuildFormChange({
                    ...buildForm,
                    scope: e.target.value
                  })
                }
              >
                <option value="shared">shared</option>
                {nodes.map((n) => (
                  <option key={n.node_id} value={n.node_id}>
                    {n.display_name} ({n.node_id})
                  </option>
                ))}
              </select>
            </label>
          </div>
          <div className="two-col">
            <label>
              Display Name
              <input
                value={buildForm.name}
                onChange={(e) => onBuildFormChange({ ...buildForm, name: e.target.value })}
              />
            </label>
            <label>
              Description
              <input
                value={buildForm.description}
                onChange={(e) => onBuildFormChange({ ...buildForm, description: e.target.value })}
              />
            </label>
          </div>

          {!buildForm.useCustomCode ? (
            <div className="tool-builder-list">
              <div className="panel-head">
                <span className="muted">Defined Tools ({buildTools.length})</span>
                <button
                  type="button"
                  className="btn btn--sm"
                  onClick={() =>
                    onBuildToolsChange((prev) => [
                      ...prev,
                      { name: `tool_${prev.length + 1}`, description: "", parameters: [] }
                    ])
                  }
                >
                  <Plus size={12} aria-hidden="true" /> Add Tool
                </button>
              </div>
              {buildTools.map((tool, ti) => (
                <div key={ti} className="tool-builder-card">
                  <div className="two-col">
                    <input
                      required
                      value={tool.name}
                      placeholder="tool_name"
                      onChange={(e) =>
                        onBuildToolsChange((prev) =>
                          prev.map((t, i) => (i === ti ? { ...t, name: e.target.value } : t))
                        )
                      }
                    />
                    <input
                      value={tool.description}
                      placeholder="What this tool does"
                      onChange={(e) =>
                        onBuildToolsChange((prev) =>
                          prev.map((t, i) =>
                            i === ti ? { ...t, description: e.target.value } : t
                          )
                        )
                      }
                    />
                  </div>
                  <div className="row-actions">
                    <span className="muted">
                      Params:{" "}
                      {tool.parameters.map((p) => `${p.name}:${p.type}`).join(", ") || "none"}
                    </span>
                    <button
                      type="button"
                      className="btn btn--sm"
                      onClick={() =>
                        onBuildToolsChange((prev) =>
                          prev.map((t, i) =>
                            i === ti
                              ? {
                                  ...t,
                                  parameters: [
                                    ...t.parameters,
                                    {
                                      name: `arg_${t.parameters.length + 1}`,
                                      type: "string",
                                      description: "",
                                      required: true
                                    }
                                  ]
                                }
                              : t
                          )
                        )
                      }
                    >
                      + Param
                    </button>
                    {buildTools.length > 1 && (
                      <button
                        type="button"
                        className="btn btn--sm btn--danger"
                        onClick={() =>
                          onBuildToolsChange((prev) => prev.filter((_, i) => i !== ti))
                        }
                      >
                        Remove
                      </button>
                    )}
                  </div>
                </div>
              ))}
            </div>
          ) : (
            <label>
              Python Script
              <textarea
                required
                rows={14}
                value={buildForm.customCode}
                onChange={(e) => onBuildFormChange({ ...buildForm, customCode: e.target.value })}
              />
            </label>
          )}

          <label className="gaming-toggle">
            <input
              type="checkbox"
              checked={buildForm.useCustomCode}
              onChange={(e) =>
                onBuildFormChange({ ...buildForm, useCustomCode: e.target.checked })
              }
            />
            <span>Edit raw Python script</span>
          </label>

          <div className="modal-actions">
            <button type="button" className="btn" onClick={() => dialogRef.current?.close()}>
              Cancel
            </button>
            <button type="submit" className="btn btn--accent">
              <Hammer size={12} aria-hidden="true" /> Build & Register MCP
            </button>
          </div>
        </form>
      )}

      {dialogMode === "manual" && (
        <form className="modal-form" onSubmit={onSaveServer}>
          <div className="two-col">
            <label>
              Server ID
              <input
                required
                autoFocus
                value={form.id}
                onChange={(e) => onFormChange({ ...form, id: e.target.value })}
                placeholder="fetch"
              />
            </label>
            <label>
              Display Name
              <input
                value={form.name}
                onChange={(e) => onFormChange({ ...form, name: e.target.value })}
                placeholder="Web Fetch"
              />
            </label>
          </div>
          <label>
            Description
            <input
              value={form.description}
              onChange={(e) => onFormChange({ ...form, description: e.target.value })}
              placeholder="Description"
            />
          </label>
          <div className="two-col">
            <label>
              Transport
              <select
                value={form.transport}
                onChange={(e) =>
                  onFormChange({ ...form, transport: e.target.value as McpServerConfig["transport"] })
                }
              >
                <option value="stdio">stdio</option>
                <option value="http">http</option>
                <option value="sse">sse</option>
              </select>
            </label>
            <label>
              Scope
              <select
                value={form.scope}
                onChange={(e) =>
                  onFormChange({ ...form, scope: e.target.value })
                }
              >
                <option value="shared">shared</option>
                {nodes.map((n) => (
                  <option key={n.node_id} value={n.node_id}>
                    {n.display_name} ({n.node_id})
                  </option>
                ))}
              </select>
            </label>
          </div>

          {form.transport === "stdio" ? (
            <>
              <label>
                Command
                <input
                  required
                  value={form.command}
                  onChange={(e) => onFormChange({ ...form, command: e.target.value })}
                  placeholder="npx or uvx"
                />
              </label>
              <label>
                Arguments
                <input
                  value={form.argsText}
                  onChange={(e) => onFormChange({ ...form, argsText: e.target.value })}
                  placeholder="-y @modelcontextprotocol/server-fetch"
                />
              </label>
            </>
          ) : (
            <>
              <label>
                Server URL
                <input
                  required
                  type="url"
                  value={form.url}
                  onChange={(e) => onFormChange({ ...form, url: e.target.value })}
                  placeholder="http://localhost:8900/mcp"
                />
              </label>
              {classifyClientMcpEgress({ transport: form.transport, url: form.url }).kind !==
                "local" && (
                <div role="alert" className="banner banner--warn" style={{ fontSize: "0.78rem" }}>
                  <AlertTriangle size={14} aria-hidden="true" />{" "}
                  External egress: <code>{form.url || "external endpoint"}</code>
                </div>
              )}
            </>
          )}

          <label>
            Environment (KEY=VALUE)
            <textarea
              rows={3}
              value={form.envText}
              onChange={(e) => onFormChange({ ...form, envText: e.target.value })}
              placeholder="API_KEY=..."
            />
          </label>

          <div className="modal-actions">
            <button type="button" className="btn" onClick={() => dialogRef.current?.close()}>
              Cancel
            </button>
            <button type="submit" className="btn btn--accent">
              Save MCP
            </button>
          </div>
        </form>
      )}
    </dialog>
  );
}
