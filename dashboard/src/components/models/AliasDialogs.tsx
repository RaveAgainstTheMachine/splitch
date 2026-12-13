import { useId, type FormEvent, type RefObject } from "react";
import type { AliasConfig, NodeStatus } from "../../types";

export interface AliasEditorDialogProps {
  dialogRef: RefObject<HTMLDialogElement | null>;
  titleId: string;
  nodes: NodeStatus[];
  aliases: AliasConfig[];
  editAlias: AliasConfig;
  setEditAlias: (next: AliasConfig) => void;
  onSubmit: (e: FormEvent) => void | Promise<void>;
}

export function AliasEditorDialog({
  dialogRef,
  titleId,
  nodes,
  aliases,
  editAlias,
  setEditAlias,
  onSubmit
}: AliasEditorDialogProps) {
  const primaryDatalistId = useId();
  const fallbackDatalistId = useId();
  const trimmedName = editAlias.alias.trim().toLowerCase();
  const matchedAlias = trimmedName
    ? aliases.find((a) => a.alias.toLowerCase() === trimmedName)
    : undefined;
  const primaryModels =
    nodes.find((n) => n.node_id === editAlias.primary_node)?.telemetry?.models ?? [];
  const fallbackModels =
    nodes.find((n) => n.node_id === editAlias.fallback_node)?.telemetry?.models ?? [];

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
            <input
              required
              list={primaryDatalistId}
              value={editAlias.primary_model}
              onChange={(e) => setEditAlias({ ...editAlias, primary_model: e.target.value })}
              placeholder="e.g. qwen3-coder:30b"
            />
            <datalist id={primaryDatalistId}>
              {primaryModels.map((m) => (
                <option key={m.id} value={m.id} />
              ))}
            </datalist>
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
            <input
              list={fallbackDatalistId}
              value={editAlias.fallback_model ?? ""}
              onChange={(e) =>
                setEditAlias({ ...editAlias, fallback_model: e.target.value || null })
              }
              placeholder="e.g. qwen3-8b"
            />
            <datalist id={fallbackDatalistId}>
              {fallbackModels.map((m) => (
                <option key={m.id} value={m.id} />
              ))}
            </datalist>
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
