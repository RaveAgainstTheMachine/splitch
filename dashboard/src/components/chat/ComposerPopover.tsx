import { Bot, FileCode2, FileText, GitCompare, Sparkles, Terminal } from "lucide-react";

export type ComposerPopoverItemKind = "action" | "skill" | "file" | "artifact" | "git" | "worker";

export interface ComposerPopoverItem {
  id: string;
  kind: ComposerPopoverItemKind;
  label: string;
  description: string;
  badge: string;
  value: string;
  active?: boolean;
}

export interface ComposerPopoverProps {
  mode: "slash" | "mention";
  items: ComposerPopoverItem[];
  selectedIndex: number;
  loading?: boolean;
  onHoverIndex: (idx: number) => void;
  onSelect: (item: ComposerPopoverItem) => void;
}

function itemIcon(kind: ComposerPopoverItemKind) {
  switch (kind) {
    case "action":
      return <Terminal size={13} aria-hidden="true" />;
    case "skill":
      return <Sparkles size={13} aria-hidden="true" />;
    case "file":
      return <FileCode2 size={13} aria-hidden="true" />;
    case "artifact":
      return <FileText size={13} aria-hidden="true" />;
    case "git":
      return <GitCompare size={13} aria-hidden="true" />;
    case "worker":
      return <Bot size={13} aria-hidden="true" />;
  }
}

export function ComposerPopover({
  mode,
  items,
  selectedIndex,
  loading = false,
  onHoverIndex,
  onSelect
}: ComposerPopoverProps) {
  return (
    <div
      className="composer-popover"
      role="listbox"
      aria-label={mode === "slash" ? "Slash commands and skills" : "Context mentions"}
    >
      <div className="composer-popover__head">
        <span>{mode === "slash" ? "Actions & Skills (/)" : "Mention Context (@)"}</span>
        <span className="muted">↑↓ navigate · Enter/Tab select · Esc close</span>
      </div>
      {loading && items.length === 0 ? (
        <div className="composer-popover__empty muted">Searching workspace…</div>
      ) : items.length === 0 ? (
        <div className="composer-popover__empty muted">
          {mode === "slash" ? "No matching actions or skills" : "No matching files, artifacts, or workers"}
        </div>
      ) : (
        <div className="composer-popover__list">
          {items.map((item, idx) => {
            const selected = idx === selectedIndex;
            return (
              <button
                key={`${item.kind}:${item.id}`}
                type="button"
                role="option"
                aria-selected={selected}
                className={`composer-popover__item ${
                  selected ? "composer-popover__item--selected" : ""
                }`}
                onMouseEnter={() => onHoverIndex(idx)}
                onMouseDown={(e) => {
                  e.preventDefault();
                  onSelect(item);
                }}
              >
                <span className="composer-popover__icon">{itemIcon(item.kind)}</span>
                <span className="composer-popover__main">
                  <span className="composer-popover__label">{item.label}</span>
                  {item.description && (
                    <span className="composer-popover__desc muted">{item.description}</span>
                  )}
                </span>
                <span className="composer-popover__badge">{item.badge}</span>
              </button>
            );
          })}
        </div>
      )}
    </div>
  );
}
