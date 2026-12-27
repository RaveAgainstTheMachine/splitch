import { Fragment, useEffect, useState } from "react";
import {
  CalendarClock,
  ChevronDown,
  ChevronRight,
  ExternalLink,
  Pause,
  Play,
  Plus,
  RefreshCw,
  ShieldCheck,
  Trash2
} from "lucide-react";
import { ConfirmDialog } from "./ConfirmDialog";
import type {
  AliasConfig,
  NodeStatus,
  ScheduledTaskCreate,
  ScheduledTaskRecord,
  ScheduledTaskRunRecord,
  ScheduleTriggerKind
} from "../types";

export interface SchedulesTabProps {
  nodes: NodeStatus[];
  aliases?: AliasConfig[];
  onError: (msg: string | null) => void;
  onOpenConversation: (convId: string) => void;
}

const SCHEDULE_TEMPLATES: {
  label: string;
  name: string;
  triggerKind: ScheduleTriggerKind;
  triggerSpec: string;
  prompt: string;
}[] = [
  {
    label: "Daily Health Digest",
    name: "Daily Cluster Health Digest",
    triggerKind: "cron",
    triggerSpec: "0 8 * * *",
    prompt: "Summarize cluster node health, GPU VRAM status, and any offline engines."
  },
  {
    label: "Hourly Telemetry Check",
    name: "Hourly Node Telemetry Check",
    triggerKind: "interval",
    triggerSpec: "3600",
    prompt: "Report current active models, GPU utilization, and any gaming-mode yields."
  },
  {
    label: "Weekly Model Audit",
    name: "Weekly Model Inventory Audit",
    triggerKind: "cron",
    triggerSpec: "0 9 * * 1",
    prompt: "Audit downloaded models across nodes and suggest unused or duplicate weights."
  }
];

function fmtTs(ts: number | null | undefined): string {
  if (!ts) return "—";
  return new Date(ts * 1000).toLocaleString([], {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit"
  });
}

function runStatusClass(status: ScheduledTaskRunRecord["status"]): string {
  if (status === "succeeded") return "pill--ok";
  if (status === "failed" || status === "timed_out") return "pill--err";
  if (status === "deferred_gaming" || status === "skipped_overlap") return "pill--warn";
  return "";
}

export function SchedulesTab({ nodes, aliases = [], onError, onOpenConversation }: SchedulesTabProps) {
  const [tasks, setTasks] = useState<ScheduledTaskRecord[]>([]);
  const [loading, setLoading] = useState(true);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [pendingDelete, setPendingDelete] = useState<ScheduledTaskRecord | null>(null);
  const [expandedId, setExpandedId] = useState<string | null>(null);
  const [runsByTask, setRunsByTask] = useState<Record<string, ScheduledTaskRunRecord[]>>({});
  const [showCreate, setShowCreate] = useState(false);

  const [name, setName] = useState("");
  const [prompt, setPrompt] = useState("");
  const [triggerKind, setTriggerKind] = useState<ScheduleTriggerKind>("cron");
  const [triggerSpec, setTriggerSpec] = useState("0 8 * * 1-5");
  const [timezone, setTimezone] = useState(
    () => Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC"
  );
  const [modelOrAlias, setModelOrAlias] = useState("auto");
  const [execNode, setExecNode] = useState("");
  const [workspaceSubpath, setWorkspaceSubpath] = useState("");
  const [deferGaming, setDeferGaming] = useState(true);
  const [idleGpuOnly, setIdleGpuOnly] = useState(false);
  const [creating, setCreating] = useState(false);

  const loadTasks = async () => {
    try {
      const res = await fetch("/api/schedules");
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      setTasks((await res.json()) as ScheduledTaskRecord[]);
    } catch (err) {
      onError(err instanceof Error ? err.message : "Failed to load schedules");
    } finally {
      setLoading(false);
    }
  };

  const loadRuns = async (taskId: string) => {
    try {
      const res = await fetch(`/api/schedules/${encodeURIComponent(taskId)}/runs?limit=20`);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const list = (await res.json()) as ScheduledTaskRunRecord[];
      setRunsByTask((prev) => ({ ...prev, [taskId]: list }));
    } catch (err) {
      onError(err instanceof Error ? err.message : "Failed to load schedule runs");
    }
  };

  useEffect(() => {
    void loadTasks();
  }, []);

  const handleKindChange = (kind: ScheduleTriggerKind) => {
    setTriggerKind(kind);
    if (kind === "cron") setTriggerSpec("0 8 * * 1-5");
    else if (kind === "interval") setTriggerSpec("3600");
    else {
      const soon = new Date(Date.now() + 30 * 60_000);
      setTriggerSpec(soon.toISOString().slice(0, 16));
    }
  };

  const handleCreate = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!name.trim() || !prompt.trim() || !triggerSpec.trim()) return;
    setCreating(true);
    try {
      const payload: ScheduledTaskCreate = {
        name: name.trim(),
        prompt: prompt.trim(),
        trigger_kind: triggerKind,
        trigger_spec: triggerSpec.trim(),
        timezone: timezone.trim() || "UTC",
        model_or_alias: modelOrAlias.trim() || "auto",
        exec_node: execNode,
        workspace_subpath: workspaceSubpath.trim(),
        defer_during_gaming: deferGaming,
        idle_gpu_only: idleGpuOnly
      };
      const res = await fetch("/api/schedules", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload)
      });
      if (!res.ok) {
        let detail = `HTTP ${res.status}`;
        try {
          const body = (await res.json()) as { detail?: string };
          if (body?.detail) detail = body.detail;
        } catch {
          // ignore
        }
        throw new Error(detail);
      }
      setName("");
      setPrompt("");
      setShowCreate(false);
      await loadTasks();
    } catch (err) {
      onError(err instanceof Error ? err.message : "Failed to create schedule");
    } finally {
      setCreating(false);
    }
  };

  const toggleEnabled = async (task: ScheduledTaskRecord) => {
    setBusyId(task.id);
    try {
      const res = await fetch(`/api/schedules/${encodeURIComponent(task.id)}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled: !task.enabled })
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      await loadTasks();
    } catch (err) {
      onError(err instanceof Error ? err.message : "Failed to update schedule");
    } finally {
      setBusyId(null);
    }
  };

  const runNow = async (task: ScheduledTaskRecord) => {
    setBusyId(task.id);
    try {
      const res = await fetch(`/api/schedules/${encodeURIComponent(task.id)}/run-now`, {
        method: "POST"
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      setExpandedId(task.id);
      await Promise.all([loadTasks(), loadRuns(task.id)]);
    } catch (err) {
      onError(err instanceof Error ? err.message : "Failed to trigger schedule");
    } finally {
      setBusyId(null);
    }
  };

  const deleteTask = async (task: ScheduledTaskRecord) => {
    setBusyId(task.id);
    try {
      const res = await fetch(`/api/schedules/${encodeURIComponent(task.id)}`, {
        method: "DELETE"
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      if (expandedId === task.id) setExpandedId(null);
      await loadTasks();
    } catch (err) {
      onError(err instanceof Error ? err.message : "Failed to delete schedule");
    } finally {
      setBusyId(null);
    }
  };

  const toggleExpand = (taskId: string) => {
    if (expandedId === taskId) {
      setExpandedId(null);
    } else {
      setExpandedId(taskId);
      void loadRuns(taskId);
    }
  };

  return (
    <section className="panel" aria-label="Scheduled tasks">
      <header className="panel__head">
        <div>
          <h2 className="panel__title">
            <CalendarClock size={18} aria-hidden="true" /> Schedules
          </h2>
          <p className="panel__sub">
            GPU &amp; Gaming-Mode aware unattended tasks (capped at read-only plan mode).
          </p>
        </div>
        <div className="row-actions">
          <span className="pill pill--ok" title="Unattended runs cannot edit files or run shell commands">
            <ShieldCheck size={12} aria-hidden="true" /> Read-Only Default
          </span>
          <button
            type="button"
            className="btn btn--sm btn--ghost"
            onClick={() => void loadTasks()}
            title="Refresh schedules"
          >
            <RefreshCw size={13} aria-hidden="true" />
          </button>
          <button
            type="button"
            className="btn btn--sm btn--accent"
            data-testid="schedule-new-btn"
            onClick={() => setShowCreate((v) => !v)}
          >
            <Plus size={13} aria-hidden="true" /> New Schedule
          </button>
        </div>
      </header>

      {showCreate && (
        <form
          className="card"
          data-testid="schedule-create-form"
          onSubmit={(e) => void handleCreate(e)}
        >
          <div className="schedule-templates" role="group" aria-label="Schedule starter templates">
            <span className="schedule-templates__label">Templates:</span>
            {SCHEDULE_TEMPLATES.map((tpl) => (
              <button
                key={tpl.name}
                type="button"
                className="btn btn--sm btn--ghost"
                onClick={() => {
                  setName(tpl.name);
                  setTriggerKind(tpl.triggerKind);
                  setTriggerSpec(tpl.triggerSpec);
                  setPrompt(tpl.prompt);
                }}
              >
                {tpl.label}
              </button>
            ))}
          </div>
          <div className="form-grid">
            <label className="field">
              <span>Name</span>
              <input
                type="text"
                required
                placeholder="Morning Repo Digest"
                value={name}
                onChange={(e) => setName(e.target.value)}
              />
            </label>
            <label className="field">
              <span>Trigger</span>
              <select
                value={triggerKind}
                onChange={(e) => handleKindChange(e.target.value as ScheduleTriggerKind)}
              >
                <option value="cron">Cron (5-field)</option>
                <option value="interval">Interval (seconds &gt;= 60)</option>
                <option value="once">Once (ISO-8601)</option>
              </select>
            </label>
            <label className="field">
              <span>
                {triggerKind === "cron"
                  ? "Cron Expression"
                  : triggerKind === "interval"
                    ? "Interval (seconds)"
                    : "Run At (ISO-8601)"}
              </span>
              <input
                type="text"
                required
                value={triggerSpec}
                onChange={(e) => setTriggerSpec(e.target.value)}
                placeholder={triggerKind === "cron" ? "0 8 * * 1-5" : "3600"}
              />
            </label>
            <label className="field">
              <span>Timezone</span>
              <input
                type="text"
                value={timezone}
                onChange={(e) => setTimezone(e.target.value)}
              />
            </label>
            <label className="field">
              <span>Model / Alias</span>
              <input
                type="text"
                list="schedule-models-datalist"
                value={modelOrAlias}
                onChange={(e) => setModelOrAlias(e.target.value)}
              />
              <datalist id="schedule-models-datalist">
                <option value="auto" />
                {aliases.map((a) => (
                  <option key={a.alias} value={a.alias} />
                ))}
                {nodes.flatMap((n) =>
                  (n.telemetry?.models ?? []).map((m) => (
                    <option key={`${n.node_id}/${m.id}`} value={`${n.node_id}/${m.id}`} />
                  ))
                )}
              </datalist>
            </label>
            <label className="field">
              <span>Node Pin (optional)</span>
              <select value={execNode} onChange={(e) => setExecNode(e.target.value)}>
                <option value="">Auto (any eligible)</option>
                {nodes.map((n) => (
                  <option key={n.node_id} value={n.node_id}>
                    {n.display_name || n.node_id}
                  </option>
                ))}
              </select>
            </label>
          </div>

          <label className="field">
            <span>Workspace Subpath (optional)</span>
            <input
              type="text"
              placeholder="e.g. my-repo"
              value={workspaceSubpath}
              onChange={(e) => setWorkspaceSubpath(e.target.value)}
            />
          </label>

          <label className="field">
            <span>Task Prompt</span>
            <textarea
              rows={3}
              required
              placeholder="Summarize overnight changes and open TODOs."
              value={prompt}
              onChange={(e) => setPrompt(e.target.value)}
            />
          </label>

          <div className="row-actions">
            <label className="gaming-toggle">
              <input
                type="checkbox"
                checked={deferGaming}
                onChange={(e) => setDeferGaming(e.target.checked)}
              />
              <span>Defer during Gaming Mode</span>
            </label>
            <label className="gaming-toggle">
              <input
                type="checkbox"
                checked={idleGpuOnly}
                onChange={(e) => setIdleGpuOnly(e.target.checked)}
              />
              <span>Idle GPU only</span>
            </label>
            <button
              type="button"
              className="btn btn--sm btn--ghost"
              onClick={() => setShowCreate(false)}
            >
              Cancel
            </button>
            <button
              type="submit"
              className="btn btn--sm btn--accent"
              data-testid="schedule-submit-btn"
              disabled={creating}
            >
              {creating ? "Saving…" : "Create Schedule"}
            </button>
          </div>
        </form>
      )}

      {loading ? (
        <div className="empty-state">Loading schedules…</div>
      ) : tasks.length === 0 ? (
        <div className="empty-state">
          No scheduled tasks yet. Click <strong>New Schedule</strong> to add a timed or repeating run.
        </div>
      ) : (
        <div className="table-wrapper table-wrapper--fit">
          <table className="data-table">
            <thead>
              <tr>
                <th scope="col">Task</th>
                <th scope="col">Trigger</th>
                <th scope="col">Next Run</th>
                <th scope="col">Policies</th>
                <th scope="col">Status</th>
                <th scope="col">Actions</th>
              </tr>
            </thead>
            <tbody>
              {tasks.map((task) => {
                const isExp = expandedId === task.id;
                const runs = runsByTask[task.id] ?? [];
                return (
                  <Fragment key={task.id}>
                    <tr data-testid={`schedule-row-${task.id}`}>
                      <td>
                        <button
                          type="button"
                          className="btn btn--sm btn--ghost"
                          onClick={() => toggleExpand(task.id)}
                          aria-expanded={isExp}
                          title="Toggle run history"
                        >
                          {isExp ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
                          <strong>{task.name}</strong>
                        </button>
                      </td>
                      <td className="code-truncate">
                        {task.trigger_kind}: <code>{task.trigger_spec}</code>
                      </td>
                      <td>{task.enabled ? fmtTs(task.next_run_at) : "Paused"}</td>
                      <td>
                        {task.defer_during_gaming ? "Game-Defer" : "Always"}
                        {task.idle_gpu_only ? " · Idle-GPU" : ""}
                      </td>
                      <td>
                        <span className={`pill ${task.enabled ? "pill--ok" : "pill--warn"}`}>
                          {task.enabled ? "Active" : "Paused"}
                        </span>
                      </td>
                      <td>
                        <div className="row-actions">
                          <button
                            type="button"
                            className="btn btn--sm btn--ghost"
                            disabled={busyId === task.id}
                            onClick={() => void runNow(task)}
                            title="Run now"
                            aria-label={`Run schedule ${task.name} now`}
                          >
                            <Play size={12} aria-hidden="true" />
                          </button>
                          <button
                            type="button"
                            className="btn btn--sm btn--ghost"
                            data-testid={`schedule-toggle-${task.id}`}
                            disabled={busyId === task.id}
                            onClick={() => void toggleEnabled(task)}
                            title={task.enabled ? "Pause schedule" : "Resume schedule"}
                            aria-label={task.enabled ? `Pause schedule ${task.name}` : `Resume schedule ${task.name}`}
                          >
                            {task.enabled ? (
                              <Pause size={12} aria-hidden="true" />
                            ) : (
                              <Play size={12} aria-hidden="true" />
                            )}
                          </button>
                          <button
                            type="button"
                            className="btn btn--sm btn--danger"
                            disabled={busyId === task.id}
                            onClick={() => setPendingDelete(task)}
                            title="Delete schedule"
                            aria-label={`Delete schedule ${task.name}`}
                          >
                            <Trash2 size={12} aria-hidden="true" />
                          </button>
                        </div>
                      </td>
                    </tr>
                    {isExp && (
                      <tr key={`${task.id}-runs`}>
                        <td colSpan={6}>
                          {runs.length === 0 ? (
                            <div className="muted">No runs recorded yet.</div>
                          ) : (
                            <div className="schedule-runs-list">
                              {runs.map((r) => (
                                <div key={r.id} className="schedule-run-row">
                                  <span className={`pill ${runStatusClass(r.status)}`}>
                                    {r.status}
                                  </span>
                                  <span>{fmtTs(r.started_at)}</span>
                                  {r.node_id && <span>{r.node_id}</span>}
                                  {r.duration_ms != null && (
                                    <span>{Math.round(r.duration_ms)}ms</span>
                                  )}
                                  <span className="code-truncate">
                                    {r.error || r.summary || "—"}
                                  </span>
                                  {r.conversation_id && (
                                    <button
                                      type="button"
                                      className="btn btn--sm btn--ghost"
                                      data-testid="schedule-open-transcript"
                                      onClick={() => onOpenConversation(r.conversation_id)}
                                    >
                                      <ExternalLink size={11} aria-hidden="true" /> Open Transcript
                                    </button>
                                  )}
                                </div>
                              ))}
                            </div>
                          )}
                        </td>
                      </tr>
                    )}
                  </Fragment>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
      {pendingDelete && (
        <ConfirmDialog
          pending={{
            title: `Delete schedule "${pendingDelete.name}"?`,
            message: "This removes the schedule and its run history. Existing chat transcripts are kept.",
            confirmLabel: "Delete Schedule",
            danger: true,
            onConfirm: () => deleteTask(pendingDelete)
          }}
          onClose={() => setPendingDelete(null)}
        />
      )}
    </section>
  );
}
