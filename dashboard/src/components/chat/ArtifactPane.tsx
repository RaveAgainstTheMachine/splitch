import { useEffect, useMemo, useState } from "react";
import ReactMarkdown, { type Components } from "react-markdown";
import remarkGfm from "remark-gfm";
import { Check, Copy, Download, Edit3, FileText, GitCompare, Play, Save, Send, Trash2, X } from "lucide-react";
import type { ArtifactRecord, ArtifactVersionRecord } from "../../types";

export interface ArtifactPaneProps {
  convId: string;
  artifacts: ArtifactRecord[];
  selectedId: string | null;
  markdownComponents: Components;
  onSelectId: (id: string) => void;
  onUpdateArtifact: (artId: string, content: string) => Promise<void>;
  onDeleteArtifact: (artId: string) => Promise<void>;
  onApproveAndExecute?: (artId: string) => Promise<void>;
  onRequestChanges?: (artId: string, comment: string) => Promise<void>;
  onClose: () => void;
}

function computeLineDiff(prevText: string, nextText: string): string {
  const prevLines = prevText.split("\n");
  const nextLines = nextText.split("\n");
  const out: string[] = [];
  const maxLen = Math.max(prevLines.length, nextLines.length);
  for (let i = 0; i < maxLen; i++) {
    const a = prevLines[i];
    const b = nextLines[i];
    if (a === b) {
      if (a !== undefined) out.push(`  ${a}`);
    } else {
      if (a !== undefined) out.push(`- ${a}`);
      if (b !== undefined) out.push(`+ ${b}`);
    }
  }
  return out.join("\n");
}

export function ArtifactPane({
  convId,
  artifacts,
  selectedId,
  markdownComponents,
  onSelectId,
  onUpdateArtifact,
  onDeleteArtifact,
  onApproveAndExecute,
  onRequestChanges,
  onClose
}: ArtifactPaneProps) {
  const [kindFilter, setKindFilter] = useState<"all" | "plan" | "report" | "diagram" | "html" | "code">("all");
  const [versions, setVersions] = useState<ArtifactVersionRecord[]>([]);
  const [selectedVersion, setSelectedVersion] = useState<number | null>(null);
  const [showDiff, setShowDiff] = useState(false);
  const [editing, setEditing] = useState(false);
  const [editBody, setEditBody] = useState("");
  const [saving, setSaving] = useState(false);
  const [copied, setCopied] = useState(false);
  const [feedbackInput, setFeedbackInput] = useState("");
  const [gateBusy, setGateBusy] = useState(false);

  const filtered = useMemo(
    () =>
      kindFilter === "all"
        ? artifacts
        : artifacts.filter((a) => a.kind === kindFilter),
    [artifacts, kindFilter]
  );

  const active = useMemo(
    () =>
      filtered.find((a) => a.id === selectedId) ??
      artifacts.find((a) => a.id === selectedId) ??
      filtered[0] ??
      artifacts[0] ??
      null,
    [artifacts, filtered, selectedId]
  );

  useEffect(() => {
    setEditing(false);
    setShowDiff(false);
    setSelectedVersion(null);
    if (!active || !convId) {
      setVersions([]);
      return;
    }
    let cancelled = false;
    void (async () => {
      try {
        const res = await fetch(
          `/api/chat/conversations/${encodeURIComponent(convId)}/artifacts/${encodeURIComponent(active.id)}/versions`
        );
        if (res.ok && !cancelled) {
          const list = (await res.json()) as ArtifactVersionRecord[];
          setVersions(list);
          setSelectedVersion(active.current_version);
        }
      } catch {
        // ignore transient errors
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [convId, active?.id, active?.current_version]);

  if (!active) {
    return (
      <aside className="chat-inspector-pane">
        <div className="panel-head">
          <strong>
            <FileText size={14} aria-hidden="true" /> Artifacts
          </strong>
          <button type="button" className="btn btn--sm btn--ghost" onClick={onClose} aria-label="Close Artifact Pane">
            <X size={13} aria-hidden="true" />
          </button>
        </div>
        <p className="muted">No persistent artifacts in this conversation yet.</p>
      </aside>
    );
  }

  const displayedVerNum = selectedVersion ?? active.current_version;
  const verObj = versions.find((v) => v.version === displayedVerNum);
  const displayedContent = verObj ? verObj.content : active.content;
  const prevVerObj = versions.find((v) => v.version === displayedVerNum - 1);

  const handleCopy = async () => {
    try {
      await navigator.clipboard.writeText(displayedContent);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    } catch {
      // ignore clipboard errors
    }
  };

  const handleSaveEdit = async () => {
    if (saving || !editBody.trim()) return;
    setSaving(true);
    try {
      await onUpdateArtifact(active.id, editBody);
      setEditing(false);
    } finally {
      setSaving(false);
    }
  };

  return (
    <aside className="chat-inspector-pane artifact-pane artifact-pane--stack">
      <div className="panel-head artifact-pane__stack-head">
        <div className="artifact-pane__title-row">
          <FileText size={14} aria-hidden="true" />
          <strong className="artifact-pane__title">
            {active.title}
          </strong>
          <span className="pill">{active.kind}</span>
          <span className="pill">v{displayedVerNum}</span>
        </div>
        <button type="button" className="btn btn--sm btn--ghost" onClick={onClose} aria-label="Close Artifact Pane">
          <X size={13} aria-hidden="true" />
        </button>
      </div>

      <div className="artifact-pane__filters">
        <select
          aria-label="Filter artifact kind"
          value={kindFilter}
          onChange={(e) => setKindFilter(e.target.value as typeof kindFilter)}
        >
          <option value="all">All ({artifacts.length})</option>
          <option value="plan">Plans</option>
          <option value="report">Reports</option>
          <option value="diagram">Diagrams</option>
          <option value="html">HTML</option>
          <option value="code">Code</option>
        </select>

        {filtered.length > 1 && (
          <select
            aria-label="Select artifact"
            value={active.id}
            onChange={(e) => onSelectId(e.target.value)}
            className="artifact-pane__select"
          >
            {filtered.map((a) => (
              <option key={a.id} value={a.id}>
                {a.slug} (v{a.current_version})
              </option>
            ))}
          </select>
        )}

        {versions.length > 1 && (
          <select
            aria-label="Select artifact version"
            value={displayedVerNum}
            onChange={(e) => setSelectedVersion(Number(e.target.value))}
          >
            {versions.map((v) => (
              <option key={v.id} value={v.version}>
                v{v.version}
              </option>
            ))}
          </select>
        )}
      </div>

      <div className="artifact-pane__toolbar">
        {prevVerObj && (
          <button
            type="button"
            className={`btn btn--sm ${showDiff ? "btn--accent" : "btn--ghost"}`}
            onClick={() => setShowDiff((v) => !v)}
          >
            <GitCompare size={12} aria-hidden="true" /> Diff v{prevVerObj.version}→v{displayedVerNum}
          </button>
        )}
        <button
          type="button"
          className="btn btn--sm btn--ghost"
          onClick={() => void handleCopy()}
        >
          {copied ? <Check size={12} aria-hidden="true" /> : <Copy size={12} aria-hidden="true" />}
          {copied ? "Copied" : "Copy"}
        </button>
        <a
          className="btn btn--sm btn--ghost"
          href={`/api/chat/conversations/${encodeURIComponent(convId)}/artifacts/${encodeURIComponent(active.id)}/export`}
          download
        >
          <Download size={12} aria-hidden="true" /> Export
        </a>
        <button
          type="button"
          className="btn btn--sm btn--ghost"
          onClick={() => {
            setEditBody(active.content);
            setEditing((v) => !v);
          }}
        >
          <Edit3 size={12} aria-hidden="true" /> {editing ? "Cancel" : "Edit"}
        </button>
        <button
          type="button"
          className="btn btn--sm btn--danger"
          onClick={() => void onDeleteArtifact(active.id)}
          aria-label="Delete artifact"
        >
          <Trash2 size={12} aria-hidden="true" />
        </button>
      </div>

      <div className="artifact-pane__scroll">
        {editing ? (
          <div className="artifact-pane__editor">
            <textarea
              value={editBody}
              onChange={(e) => setEditBody(e.target.value)}
              rows={16}
              className="artifact-pane__textarea"
            />
            <button
              type="button"
              className="btn btn--sm btn--accent"
              disabled={saving || !editBody.trim()}
              onClick={() => void handleSaveEdit()}
            >
              <Save size={12} aria-hidden="true" /> {saving ? "Saving…" : "Save New Version"}
            </button>
          </div>
        ) : showDiff && prevVerObj ? (
          <pre className="artifact-pane__diff">
            {computeLineDiff(prevVerObj.content, displayedContent)}
          </pre>
        ) : active.kind === "html" ? (
          <iframe
            title={active.title}
            sandbox="allow-scripts"
            srcDoc={displayedContent}
            className="artifact-pane__iframe"
          />
        ) : active.kind === "code" || active.kind === "diagram" ? (
          <pre className="artifact-pane__pre">
            <code>{displayedContent}</code>
          </pre>
        ) : (
          <div className="markdown-body">
            <ReactMarkdown remarkPlugins={[remarkGfm]} components={markdownComponents}>
              {displayedContent}
            </ReactMarkdown>
          </div>
        )}
      </div>

      {active.status === "awaiting_approval" && (onApproveAndExecute || onRequestChanges) && (
        <div className="artifact-approval-bar">
          <div className="artifact-approval-bar__head">
            <span className="pill pill--warn">Awaiting Approval</span>
            {onApproveAndExecute && (
              <button
                type="button"
                className="btn btn--sm btn--accent"
                disabled={gateBusy}
                onClick={() => {
                  setGateBusy(true);
                  void onApproveAndExecute(active.id).finally(() => setGateBusy(false));
                }}
              >
                <Play size={12} aria-hidden="true" /> Approve &amp; Execute
              </button>
            )}
          </div>
          {onRequestChanges && (
            <form
              onSubmit={(e) => {
                e.preventDefault();
                const msg = feedbackInput.trim();
                if (!msg || gateBusy) return;
                setGateBusy(true);
                void onRequestChanges(active.id, msg)
                  .then(() => setFeedbackInput(""))
                  .finally(() => setGateBusy(false));
              }}
              className="artifact-approval-bar__form"
            >
              <input
                type="text"
                value={feedbackInput}
                onChange={(e) => setFeedbackInput(e.target.value)}
                placeholder="Request changes to this plan…"
                aria-label="Request changes"
                className="artifact-approval-bar__input"
              />
              <button
                type="submit"
                className="btn btn--sm btn--ghost artifact-approval-bar__submit"
                disabled={gateBusy || !feedbackInput.trim()}
              >
                <Send size={12} aria-hidden="true" /> Request Changes
              </button>
            </form>
          )}
        </div>
      )}
    </aside>
  );
}
