import { RotateCcw, Save } from "lucide-react";

export function SettingsSaveBar({
  dirty,
  saving,
  onDiscard,
  onSave
}: {
  dirty: boolean;
  saving: boolean;
  onDiscard: () => void;
  onSave: () => void;
}) {
  if (!dirty) return null;
  return (
    <div className="settings-save-bar" role="status" aria-live="polite">
      <span className="settings-save-bar__msg">
        Unsaved changes — apply to persist and update live router state.
      </span>
      <div className="row-actions row-actions--tight">
        <button
          type="button"
          className="btn btn--sm btn--ghost"
          disabled={saving}
          onClick={onDiscard}
        >
          <RotateCcw size={12} aria-hidden="true" />
          Discard
        </button>
        <button
          type="button"
          className="btn btn--sm btn--accent"
          disabled={saving}
          onClick={onSave}
        >
          <Save size={12} aria-hidden="true" />
          {saving ? "Saving…" : "Save & Apply Live"}
        </button>
      </div>
    </div>
  );
}
