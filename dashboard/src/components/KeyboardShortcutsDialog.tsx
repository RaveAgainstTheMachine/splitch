import { useEffect, useId, useRef } from "react";
import { Keyboard, X } from "lucide-react";
import { useDialogLightDismiss } from "../utils/dialog";

interface ShortcutItem {
  keys: string;
  description: string;
  group: "Global" | "Navigation" | "Chat & Composer";
}

const SHORTCUTS: ShortcutItem[] = [
  { group: "Global", keys: "?", description: "Show keyboard shortcuts cheat sheet" },
  { group: "Global", keys: "Ctrl / Cmd + ,", description: "Open Settings dialog" },
  { group: "Global", keys: "Esc", description: "Close open dialog or modal" },
  { group: "Navigation", keys: "Alt + 1", description: "Switch to Agent Chat" },
  { group: "Navigation", keys: "Alt + 2", description: "Switch to Media Studio" },
  { group: "Navigation", keys: "Alt + 3", description: "Switch to Overview" },
  { group: "Navigation", keys: "Alt + 4", description: "Switch to Models & Aliases" },
  { group: "Navigation", keys: "Alt + 5", description: "Switch to MCP Servers" },
  { group: "Navigation", keys: "Alt + 6", description: "Switch to Skills Library" },
  { group: "Navigation", keys: "Alt + 7", description: "Switch to Schedules" },
  { group: "Navigation", keys: "↑ / ↓", description: "Move between vertical nav-rail tabs" },
  { group: "Chat & Composer", keys: "Enter", description: "Send prompt (Shift+Enter for newline)" }
];

const GROUPS: ShortcutItem["group"][] = ["Global", "Navigation", "Chat & Composer"];

export function KeyboardShortcutsDialog({
  open,
  onClose
}: {
  open: boolean;
  onClose: () => void;
}) {
  const dialogRef = useRef<HTMLDialogElement | null>(null);
  const titleId = useId();
  useDialogLightDismiss(dialogRef);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    if (open && !dialog.open) {
      dialog.showModal();
    } else if (!open && dialog.open) {
      dialog.close();
    }
  }, [open]);

  if (!open) return null;

  return (
    <dialog
      ref={dialogRef}
      className="confirm-dialog shortcuts-dialog"
      aria-labelledby={titleId}
      onClose={onClose}
      {...({ closedby: "any" } as Record<string, string>)}
    >
      <div className="shortcuts-dialog__head">
        <h2 id={titleId}>
          <Keyboard size={16} aria-hidden="true" /> Keyboard Shortcuts
        </h2>
        <button
          type="button"
          className="btn btn--sm btn--ghost"
          onClick={onClose}
          aria-label="Close keyboard shortcuts"
        >
          <X size={15} aria-hidden="true" />
        </button>
      </div>
      <div className="shortcuts-dialog__body">
        {GROUPS.map((group) => (
          <section key={group} className="shortcuts-group">
            <h3>{group}</h3>
            <dl className="shortcuts-list">
              {SHORTCUTS.filter((s) => s.group === group).map((item) => (
                <div key={item.keys} className="shortcuts-row">
                  <dt>
                    <kbd className="kbd-chip">{item.keys}</kbd>
                  </dt>
                  <dd>{item.description}</dd>
                </div>
              ))}
            </dl>
          </section>
        ))}
      </div>
    </dialog>
  );
}
