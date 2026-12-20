import { useEffect, useState, type FormEvent, type RefObject } from "react";
import type { AliasConfig, LoadedModel, NodeModelInventory, NodeStatus } from "../../types";

const CUSTOM_SENTINEL = "__splitch_custom_model__";

function collectServableModels(node: NodeStatus | undefined): Array<{ model: LoadedModel; source: string }> {
  if (!node?.telemetry) return [];
  const seen = new Set<string>();
  const out: Array<{ model: LoadedModel; source: string }> = [];
  const groups: Array<[LoadedModel[] | undefined, string]> = [
    [node.telemetry.models, "engine"],
    [node.telemetry.strata_models, "Strata"],
    [node.telemetry.mlx_models, "MLX"]
  ];
  for (const [list, source] of groups) {
    for (const m of list ?? []) {
      if (!m?.id || m.is_component || seen.has(m.id)) continue;
      seen.add(m.id);
      out.push({ model: m, source });
    }
  }
  return out;
}

function unservedDiskHint(
  node: NodeStatus | undefined,
  inventory: NodeModelInventory[] | undefined,
  servableIds: Set<string>
): string | null {
  if (!node || !inventory) return null;
  const inv = inventory.find((i) => i.node_id === node.node_id);
  if (!inv?.files?.length) return null;
  let unservedMlx = 0;
  let unservedGguf = 0;
  for (const f of inv.files) {
    if (f.is_component || f.model_kind === "component" || f.model_kind === "image-gen" || f.model_kind === "video-gen") {
      continue;
    }
    const base = f.filename.split(/[\\/]/).pop() ?? f.filename;
    const stem = base.replace(/\.gguf$/i, "");
    const mlxId = f.filename.replace(/--/g, "/");
    if (servableIds.has(f.filename) || servableIds.has(base) || servableIds.has(stem) || servableIds.has(mlxId)) {
      continue;
    }
    if (f.format === "mlx") unservedMlx += 1;
    else if (f.format === "gguf" && f.managed) unservedGguf += 1;
  }
  const parts: string[] = [];
  if (unservedMlx > 0) {
    parts.push(
      node.telemetry?.mlx_installed
        ? `${unservedMlx} MLX on disk pending scan`
        : `${unservedMlx} MLX on disk (install mlx-lm to serve)`
    );
  }
  if (unservedGguf > 0) {
    parts.push(`${unservedGguf} GGUF on disk not indexed by ${node.telemetry?.engine || "engine"} (check --models-dir)`);
  }
  return parts.length > 0 ? parts.join(" · ") : null;
}

export interface AliasEditorDialogProps {
  dialogRef: RefObject<HTMLDialogElement | null>;
  titleId: string;
  nodes: NodeStatus[];
  aliases: AliasConfig[];
  inventory?: NodeModelInventory[];
  editAlias: AliasConfig;
  setEditAlias: (next: AliasConfig) => void;
  onSubmit: (e: FormEvent) => void | Promise<void>;
}

export function AliasEditorDialog({
  dialogRef,
  titleId,
  nodes,
  aliases,
  inventory,
  editAlias,
  setEditAlias,
  onSubmit
}: AliasEditorDialogProps) {
  const [primaryCustomMode, setPrimaryCustomMode] = useState(false);
  const [fallbackCustomMode, setFallbackCustomMode] = useState(false);

  const trimmedName = editAlias.alias.trim().toLowerCase();
  const matchedAlias = trimmedName
    ? aliases.find((a) => a.alias.toLowerCase() === trimmedName)
    : undefined;
  const primaryNode = nodes.find((n) => n.node_id === editAlias.primary_node);
  const fallbackNode = nodes.find((n) => n.node_id === editAlias.fallback_node);
  const primaryEntries = collectServableModels(primaryNode);
  const fallbackEntries = collectServableModels(fallbackNode);
  const primaryIds = new Set(primaryEntries.map((e) => e.model.id));
  const fallbackIds = new Set(fallbackEntries.map((e) => e.model.id));
  const primaryHint = unservedDiskHint(primaryNode, inventory, primaryIds);
  const fallbackHint = unservedDiskHint(fallbackNode, inventory, fallbackIds);

  useEffect(() => {
    setPrimaryCustomMode(false);
    setFallbackCustomMode(false);
  }, [editAlias.alias, editAlias.primary_node, editAlias.fallback_node]);

  const primaryHasCurrent = !editAlias.primary_model || primaryIds.has(editAlias.primary_model);
  const fallbackHasCurrent = !editAlias.fallback_model || fallbackIds.has(editAlias.fallback_model);

  return (
    <dialog
      ref={dialogRef}
      aria-labelledby={titleId}
      {...({ closedby: "any" } as Record<string, string>)}
    >
      <h2 id={titleId}>Configure Routing Alias</h2>
      <form className="modal-form" onSubmit={onSubmit}>
        <label>
          Alias Name
          <input
            required
            autoFocus
            value={editAlias.alias}
            onChange={(e) => setEditAlias({ ...editAlias, alias: e.target.value })}
            placeholder="e.g. heavy, fast, coder, vision"
          />
        </label>
        {trimmedName && (
          <p className="muted" style={{ margin: "-0.25rem 0 0.25rem", fontSize: "0.78rem" }}>
            {matchedAlias?.managed_by === "auto" ? (
              <span className="pill pill--accent">
                Overriding auto-managed alias (will switch to Manual)
              </span>
            ) : matchedAlias ? (
              <span className="pill">Editing existing manual alias</span>
            ) : (
              <span className="pill pill--ok">Creating new custom alias</span>
            )}
          </p>
        )}
        <label>
          Task Kind
          <select
            value={editAlias.task_kind}
            onChange={(e) =>
              setEditAlias({
                ...editAlias,
                task_kind: e.target.value as AliasConfig["task_kind"]
              })
            }
          >
            <option value="code">code</option>
            <option value="chat">chat</option>
            <option value="vision">vision</option>
            <option value="fim">fim</option>
            <option value="embed">embed</option>
          </select>
        </label>
        <div className="two-col">
          <label>
            Primary Node
            <select
              value={editAlias.primary_node}
              onChange={(e) => setEditAlias({ ...editAlias, primary_node: e.target.value })}
            >
              {nodes.map((n) => (
                <option key={n.node_id} value={n.node_id}>
                  {n.display_name} ({n.node_id})
                </option>
              ))}
            </select>
          </label>
          <label>
            Primary Model ID
            {primaryCustomMode ? (
              <input
                required
                value={editAlias.primary_model}
                onChange={(e) => setEditAlias({ ...editAlias, primary_model: e.target.value })}
                placeholder="e.g. qwen3-coder:30b"
              />
            ) : (
              <select
                required
                aria-label="Primary Model ID"
                value={editAlias.primary_model}
                onChange={(e) => {
                  if (e.target.value === CUSTOM_SENTINEL) {
                    setPrimaryCustomMode(true);
                    return;
                  }
                  setEditAlias({ ...editAlias, primary_model: e.target.value });
                }}
              >
                <option value="">Select model…</option>
                {!primaryHasCurrent && (
                  <option value={editAlias.primary_model}>
                    {editAlias.primary_model} (not in live inventory)
                  </option>
                )}
                {primaryEntries.map(({ model, source }) => (
                  <option key={model.id} value={model.id}>
                    {model.id} ({source === "engine" ? model.status : `${source}, ${model.status}`})
                  </option>
                ))}
                <option value={CUSTOM_SENTINEL}>Custom model ID…</option>
              </select>
            )}
            {primaryHint && (
              <small className="muted">{primaryHint}</small>
            )}
          </label>
        </div>
        <div className="two-col">
          <label>
            Fallback Node
            <select
              value={editAlias.fallback_node ?? ""}
              onChange={(e) =>
                setEditAlias({ ...editAlias, fallback_node: e.target.value || null })
              }
            >
              <option value="">None</option>
              {nodes.map((n) => (
                <option key={n.node_id} value={n.node_id}>
                  {n.display_name} ({n.node_id})
                </option>
              ))}
            </select>
          </label>
          <label>
            Fallback Model ID
            {fallbackCustomMode ? (
              <input
                value={editAlias.fallback_model ?? ""}
                onChange={(e) =>
                  setEditAlias({ ...editAlias, fallback_model: e.target.value || null })
                }
                placeholder="e.g. qwen3-8b"
              />
            ) : (
              <select
                aria-label="Fallback Model ID"
                disabled={!editAlias.fallback_node}
                value={editAlias.fallback_model ?? ""}
                onChange={(e) => {
                  if (e.target.value === CUSTOM_SENTINEL) {
                    setFallbackCustomMode(true);
                    return;
                  }
                  setEditAlias({ ...editAlias, fallback_model: e.target.value || null });
                }}
              >
                <option value="">None</option>
                {!fallbackHasCurrent && editAlias.fallback_model && (
                  <option value={editAlias.fallback_model}>
                    {editAlias.fallback_model} (not in live inventory)
                  </option>
                )}
                {fallbackEntries.map(({ model, source }) => (
                  <option key={model.id} value={model.id}>
                    {model.id} ({source === "engine" ? model.status : `${source}, ${model.status}`})
                  </option>
                ))}
                <option value={CUSTOM_SENTINEL}>Custom model ID…</option>
              </select>
            )}
            {fallbackHint && (
              <small className="muted">{fallbackHint}</small>
            )}
          </label>
        </div>
        <div className="modal-actions">
          <button
            type="button"
            className="btn"
            onClick={() => dialogRef.current?.close()}
          >
            Cancel
          </button>
          <button type="submit" className="btn btn--accent">
            Save Alias
          </button>
        </div>
      </form>
    </dialog>
  );
}

export interface AssignAliasesDialogProps {
  dialogRef: RefObject<HTMLDialogElement | null>;
  titleId: string;
  assignTarget: { nodeId: string; modelId: string } | null;
  aliases: AliasConfig[];
  assignSelected: Record<string, boolean>;
  setAssignSelected: React.Dispatch<React.SetStateAction<Record<string, boolean>>>;
  assignSaving: boolean;
  onSubmit: (e: FormEvent) => void | Promise<void>;
}

export function AssignAliasesDialog({
  dialogRef,
  titleId,
  assignTarget,
  aliases,
  assignSelected,
  setAssignSelected,
  assignSaving,
  onSubmit
}: AssignAliasesDialogProps) {
  return (
    <dialog
      ref={dialogRef}
      aria-labelledby={titleId}
      {...({ closedby: "any" } as Record<string, string>)}
    >
      <h2 id={titleId}>Update Aliases for {assignTarget?.nodeId}</h2>
      {assignTarget && (
        <form className="modal-form" onSubmit={onSubmit}>
          <p className="muted" style={{ margin: 0 }}>
            Choose which aliases targeting <strong>{assignTarget.nodeId}</strong> should point to{" "}
            <code>{assignTarget.modelId}</code>:
          </p>
          <div className="assign-alias-list">
            {aliases
              .filter(
                (a) =>
                  a.primary_node === assignTarget.nodeId ||
                  a.fallback_node === assignTarget.nodeId
              )
              .map((a) => {
                const isPrimary = a.primary_node === assignTarget.nodeId;
                const currentModel = isPrimary ? a.primary_model : a.fallback_model;
                return (
                  <label key={a.alias} className="assign-alias-row">
                    <input
                      type="checkbox"
                      checked={Boolean(assignSelected[a.alias])}
                      onChange={(e) =>
                        setAssignSelected((prev) => ({ ...prev, [a.alias]: e.target.checked }))
                      }
                    />
                    <span className="assign-alias-row__info">
                      <span>
                        <code>{a.alias}</code>{" "}
                        <span className="pill">{a.task_kind}</span>{" "}
                        <span className="muted">({isPrimary ? "primary" : "fallback"})</span>
                      </span>
                      <span className="muted" style={{ fontSize: "0.75rem" }}>
                        Currently: <code>{currentModel || "none"}</code>
                      </span>
                    </span>
                  </label>
                );
              })}
            {aliases.every(
              (a) =>
                a.primary_node !== assignTarget.nodeId &&
                a.fallback_node !== assignTarget.nodeId
            ) && (
              <p className="muted" style={{ margin: 0 }}>
                No existing aliases target {assignTarget.nodeId}. Use{" "}
                <strong>Add Alias</strong> to create one.
              </p>
            )}
          </div>
          <div className="modal-actions">
            <button
              type="button"
              className="btn"
              onClick={() => dialogRef.current?.close()}
            >
              Cancel
            </button>
            <button type="submit" className="btn btn--accent" disabled={assignSaving}>
              {assignSaving ? "Updating…" : "Update Selected"}
            </button>
          </div>
        </form>
      )}
    </dialog>
  );
}
