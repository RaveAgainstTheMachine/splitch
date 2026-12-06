import { useCallback, useEffect, useState } from "react";
import {
  ArrowUpRight,
  Bookmark,
  Download,
  Pencil,
  Plus,
  Search,
  Trash2
} from "lucide-react";
import type { MemoryKind, MemoryMode, MemoryRecord, MemorySearchResponse } from "../../types";

export interface MemoryDrawerProps {
  activeConvId: string | null;
  activeWorkspaceKey: string;
  memoryMode: MemoryMode;
  streaming: boolean;
  onMemoryModeChange: (mode: MemoryMode) => Promise<void>;
}

const KIND_OPTIONS: MemoryKind[] = ["core", "fact", "decision", "gotcha", "preference"];

export function MemoryDrawer({
  activeConvId,
  activeWorkspaceKey,
  memoryMode,
  streaming,
  onMemoryModeChange
}: MemoryDrawerProps) {
  const [items, setItems] = useState<MemoryRecord[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [query, setQuery] = useState("");
  const [scopeFilter, setScopeFilter] = useState<"all" | "global" | "project" | "chat">("all");
  const [kindFilter, setKindFilter] = useState<string>("all");
  const [staleOnly, setStaleOnly] = useState(false);

  const [newContent, setNewContent] = useState("");
  const [newScope, setNewScope] = useState<"project" | "global" | "chat">("project");
  const [newKind, setNewKind] = useState<MemoryKind>("fact");
  const [creating, setCreating] = useState(false);

  const [editingId, setEditingId] = useState<string | null>(null);
  const [editContent, setEditContent] = useState("");

  const resolveScopeString = useCallback(
    (s: "global" | "project" | "chat"): string => {
      if (s === "global") return "global";
      if (s === "chat" && activeConvId) return `chat:${activeConvId}`;
      return `project:${activeWorkspaceKey || "default"}`;
    },
    [activeConvId, activeWorkspaceKey]
  );

  const fetchMemories = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const params = new URLSearchParams();
      if (query.trim() && !staleOnly) params.set("q", query.trim());
      if (scopeFilter !== "all") params.set("scope", resolveScopeString(scopeFilter));
      if (kindFilter !== "all") params.set("kind", kindFilter);
      if (staleOnly) params.set("stale_only", "true");
      const res = await fetch(`/api/memories?${params.toString()}`);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = (await res.json()) as MemorySearchResponse;
      setItems(data.items ?? []);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load memories");
    } finally {
      setLoading(false);
    }
  }, [query, scopeFilter, kindFilter, staleOnly, resolveScopeString]);

  useEffect(() => {
    void fetchMemories();
  }, [fetchMemories]);

  const handleCreate = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!newContent.trim() || creating) return;
    setCreating(true);
    setError(null);
    try {
      const res = await fetch("/api/memories", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          scope: resolveScopeString(newScope),
          kind: newKind,
          content: newContent.trim(),
          importance: newKind === "core" ? 0.9 : 0.6
        })
      });
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        throw new Error(body.detail || `HTTP ${res.status}`);
      }
      setNewContent("");
      await fetchMemories();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to save memory");
    } finally {
      setCreating(false);
    }
  };

  const handleSaveEdit = async (id: string) => {
    if (!editContent.trim()) return;
    setError(null);
    try {
      const res = await fetch(`/api/memories/${encodeURIComponent(id)}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ content: editContent.trim() })
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      setEditingId(null);
      await fetchMemories();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to update memory");
    }
  };

  const handlePromote = async (rec: MemoryRecord) => {
    const nextScope = rec.scope.startsWith("chat:")
      ? `project:${activeWorkspaceKey || "default"}`
      : "global";
    if (nextScope === rec.scope) return;
    setError(null);
    try {
      const res = await fetch(`/api/memories/${encodeURIComponent(rec.id)}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ scope: nextScope })
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      await fetchMemories();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to promote memory");
    }
  };

  const handleDelete = async (id: string) => {
    setError(null);
    try {
      const res = await fetch(`/api/memories/${encodeURIComponent(id)}`, {
        method: "DELETE"
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      setItems((prev) => prev.filter((m) => m.id !== id));
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to delete memory");
    }
  };

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: "0.75rem" }}>
      <div
        style={{
          display: "flex",
          flexWrap: "wrap",
          gap: "0.5rem",
          alignItems: "center",
          justifyContent: "space-between"
        }}
      >
        <label style={{ display: "flex", alignItems: "center", gap: "0.45rem", fontSize: "0.8rem" }}>
          <span>Chat Memory Mode</span>
          <select
            aria-label="Chat Memory Mode"
            value={memoryMode}
            disabled={!activeConvId || streaming}
            onChange={(e) => void onMemoryModeChange(e.target.value as MemoryMode)}
          >
            <option value="read_write">Read + Write</option>
            <option value="read_only">Read-Only</option>
            <option value="off">Off</option>
          </select>
        </label>
        <a
          className="btn btn--sm"
          href="/api/memories/export"
          download="splitch-memories.md"
          title="Export all memories as Markdown"
        >
          <Download size={12} aria-hidden="true" /> Export .md
        </a>
      </div>

      <div style={{ display: "flex", flexWrap: "wrap", gap: "0.4rem", alignItems: "center" }}>
        <div style={{ position: "relative", flex: "1 1 180px" }}>
          <input
            type="search"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="Hybrid search memories (FTS5 + vector)…"
            aria-label="Search memories"
            style={{ width: "100%", paddingLeft: "1.8rem" }}
          />
          <Search
            size={12}
            aria-hidden="true"
            style={{ position: "absolute", left: "0.55rem", top: "50%", transform: "translateY(-50%)", opacity: 0.6 }}
          />
        </div>
        <select
          aria-label="Filter memory scope"
          value={scopeFilter}
          onChange={(e) => setScopeFilter(e.target.value as "all" | "global" | "project" | "chat")}
        >
          <option value="all">All Scopes</option>
          <option value="global">Global</option>
          <option value="project">This Project</option>
          {activeConvId && <option value="chat">This Chat</option>}
        </select>
        <select
          aria-label="Filter memory kind"
          value={kindFilter}
          onChange={(e) => setKindFilter(e.target.value)}
        >
          <option value="all">All Kinds</option>
          {KIND_OPTIONS.map((k) => (
            <option key={k} value={k}>
              {k}
            </option>
          ))}
        </select>
        <button
          type="button"
          className={`btn btn--sm ${staleOnly ? "btn--accent" : "btn--ghost"}`}
          aria-pressed={staleOnly}
          onClick={() => setStaleOnly((v) => !v)}
          title="Show unused auto-distilled memories older than 60 days"
        >
          Unused / Stale
        </button>
        {staleOnly && items.length > 0 && (
          <button
            type="button"
            className="btn btn--sm btn--danger"
            onClick={() => {
              void (async () => {
                const params = new URLSearchParams();
                if (scopeFilter !== "all") params.set("scope", resolveScopeString(scopeFilter));
                const res = await fetch(`/api/memories/stale?${params.toString()}`, {
                  method: "DELETE"
                });
                if (res.ok) await fetchMemories();
              })();
            }}
          >
            <Trash2 size={11} aria-hidden="true" /> Purge Stale
          </button>
        )}
      </div>

      <form onSubmit={handleCreate} style={{ display: "flex", flexWrap: "wrap", gap: "0.4rem" }}>
        <input
          type="text"
          value={newContent}
          onChange={(e) => setNewContent(e.target.value)}
          placeholder="Add durable fact, decision, or gotcha…"
          aria-label="New memory content"
          style={{ flex: "1 1 220px" }}
        />
        <select
          aria-label="New memory scope"
          value={newScope}
          onChange={(e) => setNewScope(e.target.value as "project" | "global" | "chat")}
        >
          <option value="project">Project</option>
          <option value="global">Global</option>
          {activeConvId && <option value="chat">Chat</option>}
        </select>
        <select
          aria-label="New memory kind"
          value={newKind}
          onChange={(e) => setNewKind(e.target.value as MemoryKind)}
        >
          {KIND_OPTIONS.map((k) => (
            <option key={k} value={k}>
              {k}
            </option>
          ))}
        </select>
        <button type="submit" className="btn btn--sm btn--accent" disabled={creating || !newContent.trim()}>
          <Plus size={12} aria-hidden="true" /> Save
        </button>
      </form>

      {error && <p className="text-err" style={{ margin: 0 }}>{error}</p>}

      <div
        style={{
          maxHeight: "300px",
          overflowY: "auto",
          display: "flex",
          flexDirection: "column",
          gap: "0.45rem"
        }}
      >
        {loading && items.length === 0 ? (
          <p className="muted" style={{ margin: 0 }}>Loading memories…</p>
        ) : items.length === 0 ? (
          <p className="muted" style={{ margin: 0 }}>
            <Bookmark size={12} aria-hidden="true" /> No memories match the current filter. Use{" "}
            <code>/remember &lt;fact&gt;</code> in chat or add one above.
          </p>
        ) : (
          items.map((m) => (
            <div
              key={m.id}
              style={{
                border: "1px solid var(--border)",
                borderRadius: "6px",
                padding: "0.5rem 0.65rem",
                display: "flex",
                flexDirection: "column",
                gap: "0.35rem"
              }}
            >
              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: "0.4rem" }}>
                <div style={{ display: "flex", gap: "0.35rem", flexWrap: "wrap", alignItems: "center" }}>
                  <span className={`pill ${m.kind === "core" ? "pill--accent" : ""}`}>{m.kind}</span>
                  <span className="pill">{m.scope}</span>
                  {m.source && m.source !== "user" && (
                    <span className="pill">{m.source}</span>
                  )}
                  <span className="muted" style={{ fontSize: "0.72rem" }}>
                    {m.hit_count} hits
                  </span>
                </div>
                <div style={{ display: "flex", gap: "0.25rem" }}>
                  {m.scope !== "global" && (
                    <button
                      type="button"
                      className="btn btn--sm btn--ghost"
                      title={m.scope.startsWith("chat:") ? "Promote to Project" : "Promote to Global"}
                      onClick={() => void handlePromote(m)}
                    >
                      <ArrowUpRight size={11} aria-hidden="true" /> Promote
                    </button>
                  )}
                  <button
                    type="button"
                    className="btn btn--sm btn--ghost"
                    title="Edit memory"
                    onClick={() => {
                      setEditingId(m.id);
                      setEditContent(m.content);
                    }}
                  >
                    <Pencil size={11} aria-hidden="true" />
                  </button>
                  <button
                    type="button"
                    className="btn btn--sm btn--ghost"
                    title="Delete memory"
                    onClick={() => void handleDelete(m.id)}
                  >
                    <Trash2 size={11} aria-hidden="true" />
                  </button>
                </div>
              </div>
              {editingId === m.id ? (
                <div style={{ display: "flex", gap: "0.35rem" }}>
                  <input
                    type="text"
                    value={editContent}
                    onChange={(e) => setEditContent(e.target.value)}
                    style={{ flex: 1 }}
                  />
                  <button type="button" className="btn btn--sm btn--accent" onClick={() => void handleSaveEdit(m.id)}>
                    Save
                  </button>
                  <button type="button" className="btn btn--sm" onClick={() => setEditingId(null)}>
                    Cancel
                  </button>
                </div>
              ) : (
                <div style={{ fontSize: "0.84rem", lineHeight: 1.4 }}>{m.content}</div>
              )}
            </div>
          ))
        )}
      </div>
    </div>
  );
}
