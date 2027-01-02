import { Fragment, lazy, Suspense, useEffect, useId, useRef, useState } from "react";
import {
  Activity,
  BookOpen,
  CalendarClock,
  Cpu,
  Download,
  Gamepad2,
  Gauge,
  HardDrive,
  Keyboard,
  Layers,
  Lock,
  MessageSquare,
  Plus,
  Power,
  Server,
  Settings,
  Sparkles,
  Trash2,
  Wrench
} from "lucide-react";
import { ChatTab } from "./components/ChatTab";
import { ConfirmDialog, type ConfirmState } from "./components/ConfirmDialog";
import { ErrorBanner } from "./components/ErrorBanner";
import { KeyboardShortcutsDialog } from "./components/KeyboardShortcutsDialog";
import { ScrollToTopButton } from "./components/ScrollToTopButton";
import type { SettingsTabId } from "./components/SettingsDialog";
import { truncateMiddle } from "./utils/paths";

const BenchmarksTab = lazy(() =>
  import("./components/BenchmarksTab").then((m) => ({ default: m.BenchmarksTab }))
);
const McpTab = lazy(() => import("./components/McpTab").then((m) => ({ default: m.McpTab })));
const MediaTab = lazy(() => import("./components/MediaTab").then((m) => ({ default: m.MediaTab })));
const ModelsTab = lazy(() => import("./components/ModelsTab").then((m) => ({ default: m.ModelsTab })));
const SettingsDialog = lazy(() =>
  import("./components/SettingsDialog").then((m) => ({ default: m.SettingsDialog }))
);
const SkillsTab = lazy(() => import("./components/SkillsTab").then((m) => ({ default: m.SkillsTab })));
const SchedulesTab = lazy(() =>
  import("./components/SchedulesTab").then((m) => ({ default: m.SchedulesTab }))
);
import { SplitchLogo } from "./components/SplitchLogo";
import { SplitchWordmark } from "./components/SplitchWordmark";
import {
  applyThemeToDom,
  hasLocalThemeOverride,
  pushThemeToRouter,
  readLocalTheme,
  syncFaviconFromTheme,
  THEME_SYNC_EVENT
} from "./utils/favicon";
import type {
  AuthStatusResponse,
  ControlState,
  DashboardSnapshot,
  NodeStatus
} from "./types";

type TabId = "chat" | "media" | "overview" | "models" | "benchmarks" | "mcp" | "skills" | "schedules";
const TAB_ORDER: TabId[] = ["chat", "media", "overview", "models", "benchmarks", "mcp", "skills", "schedules"];

function fmtGb(mb: number): string {
  return `${(mb / 1024).toFixed(1)} GB`;
}

function fmtTime(ts: number): string {
  return new Date(ts * 1000).toLocaleTimeString([], {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit"
  });
}

function fmtUptime(seconds: number): string {
  const h = Math.floor(seconds / 3600);
  const m = Math.floor((seconds % 3600) / 60);
  const s = Math.floor(seconds % 60);
  return h > 0 ? `${h}h ${m}m` : `${m}m ${s}s`;
}

export default function App() {
  const [snapshot, setSnapshot] = useState<DashboardSnapshot | null>(null);
  const [wsConnected, setWsConnected] = useState(false);
  const [wsGraceElapsed, setWsGraceElapsed] = useState(false);

  useEffect(() => {
    const t = window.setTimeout(() => setWsGraceElapsed(true), 2500);
    return () => window.clearTimeout(t);
  }, []);
  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [activeTab, setActiveTab] = useState<TabId>("chat");
  const [pendingMcpSearch, setPendingMcpSearch] = useState<{
    query: string;
    nonce: number;
  } | null>(null);
  const [pendingSkillSearch, setPendingSkillSearch] = useState<{
    query: string;
    nonce: number;
  } | null>(null);
  const [confirmState, setConfirmState] = useState<ConfirmState | null>(null);
  const [shortcutsOpen, setShortcutsOpen] = useState(false);
  const [authStatus, setAuthStatus] = useState<AuthStatusResponse>({
    auth_required: false,
    authenticated: true
  });
  const [loginKey, setLoginKey] = useState("");
  const [loginError, setLoginError] = useState<string | null>(null);
  const [expandedTraceId, setExpandedTraceId] = useState<string | null>(null);

  const tabRefs = useRef<Partial<Record<TabId, HTMLButtonElement | null>>>({});
  const panelRefs = useRef<Partial<Record<TabId, HTMLDivElement | null>>>({});
  const settingsDialogRef = useRef<HTMLDialogElement | null>(null);
  const authDialogRef = useRef<HTMLDialogElement | null>(null);
  const lastRemoteThemeTsRef = useRef<number>(0);
  const initialLocalThemePushedRef = useRef<boolean>(false);
  const [settingsTab, setSettingsTab] = useState<SettingsTabId>("clients");
  const [visitedTabs, setVisitedTabs] = useState<Record<string, boolean>>(() => ({
    [activeTab]: true
  }));

  useEffect(() => {
    setVisitedTabs((prev) => (prev[activeTab] ? prev : { ...prev, [activeTab]: true }));
  }, [activeTab]);

  useEffect(() => {
    const onGlobalKey = (e: KeyboardEvent) => {
      const target = e.target as HTMLElement | null;
      const isEditable =
        target &&
        (target.tagName === "INPUT" ||
          target.tagName === "TEXTAREA" ||
          target.tagName === "SELECT" ||
          target.isContentEditable);
      if ((e.ctrlKey || e.metaKey) && e.key === ",") {
        e.preventDefault();
        openSettings("clients");
        return;
      }
      if (isEditable) return;
      if (e.key === "?" && !e.ctrlKey && !e.metaKey && !e.altKey) {
        e.preventDefault();
        setShortcutsOpen((v) => !v);
        return;
      }
      if (e.altKey && !e.ctrlKey && !e.metaKey) {
        const idx = Number(e.key) - 1;
        if (idx >= 0 && idx < TAB_ORDER.length) {
          e.preventDefault();
          selectTab(TAB_ORDER[idx]);
        }
      }
    };
    window.addEventListener("keydown", onGlobalKey);
    return () => window.removeEventListener("keydown", onGlobalKey);
  }, []);

  const openSettings = (tab: SettingsTabId) => {
    setSettingsTab(tab);
    if (!settingsDialogRef.current?.open) {
      settingsDialogRef.current?.showModal();
    }
  };

  const aliasCaptionId = useId();
  const traceCaptionId = useId();
  const autoYieldTipId = useId();
  const authTitleId = useId();
  const tabIds: Record<TabId, string> = {
    chat: useId(),
    media: useId(),
    overview: useId(),
    models: useId(),
    benchmarks: useId(),
    mcp: useId(),
    skills: useId(),
    schedules: useId()
  };

  const checkAuthStatus = async () => {
    try {
      const res = await fetch("/api/auth/status");
      if (res.ok) {
        const st = (await res.json()) as AuthStatusResponse;
        setAuthStatus(st);
        if (st.auth_required && !st.authenticated && !authDialogRef.current?.open) {
          authDialogRef.current?.showModal();
        }
      }
    } catch {
      // ignore
    }
  };

  const submitLogin = async (e: React.FormEvent) => {
    e.preventDefault();
    setLoginError(null);
    try {
      const res = await fetch("/api/auth/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ api_key: loginKey })
      });
      if (!res.ok) {
        setLoginError("Invalid SPLITCH_API_KEY");
        return;
      }
      const st = (await res.json()) as AuthStatusResponse;
      setAuthStatus(st);
      setLoginKey("");
      authDialogRef.current?.close();
      await fetchStatus();
      window.location.reload();
    } catch (err) {
      setLoginError(err instanceof Error ? err.message : "Login failed");
    }
  };

  const logoutSession = async () => {
    try {
      const res = await fetch("/api/auth/logout", { method: "POST" });
      if (res.ok) {
        const st = (await res.json()) as AuthStatusResponse;
        setAuthStatus(st);
        if (st.auth_required && !st.authenticated) {
          authDialogRef.current?.showModal();
        }
      }
    } catch {
      // ignore
    }
  };

  const fetchStatus = async () => {
    try {
      const res = await fetch("/api/status");
      if (res.status === 401) {
        await checkAuthStatus();
        return;
      }
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data: DashboardSnapshot = await res.json();
      setSnapshot(data);
      setErrorMsg((prev) => (prev && prev.includes("Splitch router") ? null : prev));
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : "Failed to reach Splitch router");
    }
  };

  // Sync hidden="until-found" beforematch events to tab selection
  useEffect(() => {
    const cleanups: Array<() => void> = [];
    for (const id of TAB_ORDER) {
      const el = panelRefs.current[id];
      if (!el) continue;
      const onBeforeMatch = () => setActiveTab(id);
      el.addEventListener("beforematch", onBeforeMatch);
      cleanups.push(() => el.removeEventListener("beforematch", onBeforeMatch));
    }
    return () => cleanups.forEach((fn) => fn());
  }, []);

  // interest-triggered-tooltips: upfront ARIA wiring, popover="hint" beforetoggle fallback, and conditional polyfills
  useEffect(() => {
    const ownedTriggers = new Set<HTMLElement>();
    const wireHints = () => {
      document.querySelectorAll<HTMLElement>("[interestfor]").forEach((trigger) => {
        const targetId = trigger.getAttribute("interestfor");
        if (!targetId) return;
        const hint = document.getElementById(targetId);
        if (!hint || hint.getAttribute("popover") !== "hint") return;

        const hintText = (hint.textContent ?? "").trim().replace(/\s+/g, " ");
        const triggerName = (
          trigger.getAttribute("aria-label") ??
          trigger.textContent ??
          trigger.getAttribute("title") ??
          ""
        )
          .trim()
          .replace(/\s+/g, " ");
        if (hintText && hintText === triggerName) return;

        if (!hint.hasAttribute("role")) {
          hint.setAttribute("role", "tooltip");
        }
        if (!triggerName) {
          if (!trigger.hasAttribute("aria-labelledby")) {
            trigger.setAttribute("aria-labelledby", targetId);
          }
        } else if (
          trigger.getAttribute("popovertarget") === targetId ||
          trigger.getAttribute("commandfor") === targetId
        ) {
          if (!trigger.hasAttribute("aria-expanded") || ownedTriggers.has(trigger)) {
            ownedTriggers.add(trigger);
            const isOpen = hint.matches(":popover-open, .\\:popover-open");
            trigger.setAttribute("aria-expanded", String(isOpen));
          }
        } else if (!trigger.hasAttribute("aria-describedby")) {
          trigger.setAttribute("aria-describedby", targetId);
        }
      });
    };

    wireHints();

    const onToggle = (ev: Event) => {
      const target = ev.target;
      if (!(target instanceof HTMLElement) || !target.id) return;
      const isOpen =
        (ev as ToggleEvent).newState === "open" ||
        target.matches(":popover-open, .\\:popover-open");
      document
        .querySelectorAll<HTMLElement>(`[interestfor="${CSS.escape(target.id)}"]`)
        .forEach((tr) => {
          if (ownedTriggers.has(tr)) {
            tr.setAttribute("aria-expanded", String(isOpen));
          }
        });
    };
    document.addEventListener("toggle", onToggle, true);

    const probe = document.createElement("div");
    probe.setAttribute("popover", "hint");
    let onBeforeToggle: ((ev: Event) => void) | null = null;
    if ((probe as HTMLElement & { popover?: string }).popover !== "hint") {
      onBeforeToggle = (ev: Event) => {
        const target = ev.target;
        const newState = (ev as ToggleEvent).newState;
        if (!(target instanceof HTMLElement) || !target.id) return;
        const isToggletip =
          target.getAttribute("popover") === "hint" &&
          document.querySelector(`[popovertarget="${CSS.escape(target.id)}"]`);
        if (newState === "open" && isToggletip) {
          target.setAttribute("popover", "auto");
        }
      };
      document.addEventListener("beforetoggle", onBeforeToggle, true);
    }

    if (!Object.hasOwn(HTMLElement.prototype, "popover")) {
      void import("@oddbird/popover-polyfill");
    }
    if (!("interestForElement" in HTMLButtonElement.prototype)) {
      void import("interestfor");
    }
    if (!("switch" in HTMLInputElement.prototype)) {
      void import("input-switch-polyfill");
    }

    syncFaviconFromTheme();
    const mq =
      typeof window !== "undefined" && typeof window.matchMedia === "function"
        ? window.matchMedia("(prefers-color-scheme: light)")
        : null;
    const onSchemeChange = () => {
      syncFaviconFromTheme();
      const cur = readLocalTheme();
      if (cur.scheme === "system") {
        void pushThemeToRouter(cur);
      }
    };
    mq?.addEventListener("change", onSchemeChange);

    return () => {
      document.removeEventListener("toggle", onToggle, true);
      if (onBeforeToggle) {
        document.removeEventListener("beforetoggle", onBeforeToggle, true);
      }
      mq?.removeEventListener("change", onSchemeChange);
    };
  }, []);

  useEffect(() => {
    void checkAuthStatus();
    fetchStatus();
    let ws: WebSocket | null = null;
    let reconnectTimer: number | null = null;
    let disposed = false;

    const connect = () => {
      if (disposed) return;
      const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
      ws = new WebSocket(`${proto}//${window.location.host}/ws/status`);
      ws.onopen = () => setWsConnected(true);
      ws.onmessage = (evt) => {
        try {
          setSnapshot(JSON.parse(evt.data) as DashboardSnapshot);
          setErrorMsg((prev) => (prev && prev.includes("Splitch router") ? null : prev));
        } catch {
          // ignore malformed frames
        }
      };
      ws.onclose = () => {
        setWsConnected(false);
        if (!disposed) {
          reconnectTimer = window.setTimeout(connect, 2500);
        }
      };
      ws.onerror = () => ws?.close();
    };

    connect();
    return () => {
      disposed = true;
      if (reconnectTimer !== null) window.clearTimeout(reconnectTimer);
      ws?.close();
    };
  }, []);

  // Track local Appearance commits so an in-flight older WS snapshot cannot revert a user pick
  const localThemeEditAtRef = useRef<number>(0);
  useEffect(() => {
    const onThemeSync = (e: Event) => {
      const detail = (e as CustomEvent<DashboardSnapshot["theme"]>).detail;
      if (!detail) return;
      if (detail.updated_at && detail.updated_at > lastRemoteThemeTsRef.current) {
        lastRemoteThemeTsRef.current = detail.updated_at;
      } else if (!detail.updated_at) {
        localThemeEditAtRef.current = Date.now();
      }
    };
    window.addEventListener(THEME_SYNC_EVENT, onThemeSync);
    return () => window.removeEventListener(THEME_SYNC_EVENT, onThemeSync);
  }, []);

  // Synchronize shared Appearance theme between router snapshots & browser DOM/favicon
  useEffect(() => {
    const remote = snapshot?.theme;
    if (!remote) return;
    const ts = remote.updated_at ?? 0;
    if (ts > 0 && ts > lastRemoteThemeTsRef.current) {
      if (Date.now() - localThemeEditAtRef.current < 1500 && lastRemoteThemeTsRef.current === 0) {
        // Wait for our in-flight PATCH response rather than reverting to an older initial snapshot
        lastRemoteThemeTsRef.current = ts;
        return;
      }
      lastRemoteThemeTsRef.current = ts;
      applyThemeToDom(remote);
    } else if (ts === 0 && !initialLocalThemePushedRef.current && hasLocalThemeOverride()) {
      initialLocalThemePushedRef.current = true;
      void pushThemeToRouter(readLocalTheme());
    }
  }, [snapshot?.theme]);

  const selectTab = (id: TabId) => {
    setActiveTab(id);
    tabRefs.current[id]?.scrollIntoView({ block: "nearest", inline: "nearest" });
  };

  const handleTabKeyDown = (e: React.KeyboardEvent<HTMLButtonElement>, current: TabId) => {
    const idx = TAB_ORDER.indexOf(current);
    let nextIdx = -1;
    if (e.key === "ArrowDown" || e.key === "ArrowRight") nextIdx = (idx + 1) % TAB_ORDER.length;
    else if (e.key === "ArrowUp" || e.key === "ArrowLeft")
      nextIdx = (idx - 1 + TAB_ORDER.length) % TAB_ORDER.length;
    else if (e.key === "Home") nextIdx = 0;
    else if (e.key === "End") nextIdx = TAB_ORDER.length - 1;
    if (nextIdx >= 0) {
      e.preventDefault();
      const target = TAB_ORDER[nextIdx];
      selectTab(target);
      tabRefs.current[target]?.focus();
    }
  };

  const updateControl = async (patch: Partial<ControlState>) => {
    setBusyAction("control");
    try {
      const res = await fetch("/api/control", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(patch)
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      await fetchStatus();
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : "Control update failed");
    } finally {
      setBusyAction(null);
    }
  };

  const triggerModelAction = async (
    nodeId: string,
    model: string,
    action: "load" | "unload"
  ) => {
    const key = `${nodeId}:${model}:${action}`;
    setBusyAction(key);
    try {
      const res = await fetch(`/api/nodes/${encodeURIComponent(nodeId)}/models/${action}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ model })
      });
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        throw new Error(body.detail || `HTTP ${res.status}`);
      }
      await fetchStatus();
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : "Model action failed");
    } finally {
      setBusyAction(null);
    }
  };

  const removeNode = (nodeId: string, displayName: string) => {
    setConfirmState({
      title: `Remove node "${displayName}"?`,
      message: `Splitch will stop polling and routing to ${nodeId}. You can re-add it anytime.`,
      confirmLabel: "Remove Node",
      danger: true,
      onConfirm: async () => {
        setBusyAction(`rm:${nodeId}`);
        try {
          const res = await fetch(`/api/nodes/${encodeURIComponent(nodeId)}`, { method: "DELETE" });
          if (!res.ok) throw new Error(`HTTP ${res.status}`);
          await fetchStatus();
        } catch (err) {
          setErrorMsg(err instanceof Error ? err.message : "Failed to remove node");
        } finally {
          setBusyAction(null);
        }
      }
    });
  };

  const control = snapshot?.control ?? { gaming_mode: false, force_node: "auto" };
  const hostLabel = window.location.host || "localhost:8080";

  return (
    <div className={`shell ${activeTab === "chat" ? "shell--ide" : ""}`}>
      <header className="topbar">
        <div className="brand">
          <SplitchLogo size={24} />
          <h1>
            <SplitchWordmark />
          </h1>
          {snapshot?.version && (
            <span className="brand__version" title={`Running Splitch v${snapshot.version}`}>
              v{snapshot.version}
            </span>
          )}
        </div>

        <div className="topbar__meta">
          {snapshot?.update_summary?.update_available && (
            <button
              type="button"
              className="endpoint-pill endpoint-pill--btn pill--accent"
              onClick={() => openSettings("security")}
              title={`Splitch update available (${snapshot.update_summary.behind_count} commit${snapshot.update_summary.behind_count === 1 ? "" : "s"} behind)`}
            >
              <Download size={12} aria-hidden="true" />
              <span>
                {snapshot.update_summary.remote_version
                  ? `Update → v${snapshot.update_summary.remote_version}`
                  : "Update"}
              </span>
            </button>
          )}
          <button
            type="button"
            className={`endpoint-pill endpoint-pill--btn status-pill ${
              wsConnected ? "status-pill--ok" : wsGraceElapsed ? "status-pill--warn" : ""
            }`}
            onClick={() => openSettings("clients")}
            title="Connect CLI agents, IDEs & SDKs (/v1)"
          >
            <span className="status-pill__dot" aria-hidden="true" />
            <strong className="status-pill__state">
              {wsConnected ? "LIVE" : wsGraceElapsed ? "RECONNECTING" : "CONNECTING"}
            </strong>
            <span className="status-pill__host">
              <span className="status-pill__sep">•</span>
              <code>{hostLabel}</code>
            </span>
            {snapshot && (
              <span className="status-pill__uptime">
                <span className="status-pill__sep">•</span>
                <span>{fmtUptime(snapshot.uptime_s)}</span>
              </span>
            )}
          </button>
        </div>
      </header>

      <div className="shell-body">
        <aside className="nav-rail" aria-label="Primary navigation">
          <div
            className="nav-rail__tabs"
            role="tablist"
            aria-label="Splitch workspace sections"
            aria-orientation="vertical"
            {...({ focusgroup: "tablist nomemory" } as Record<string, string>)}
          >
            {(
              [
                { id: "chat", label: "Agent Chat", icon: MessageSquare, dividerAfter: false },
                { id: "media", label: "Media Studio", icon: Sparkles, dividerAfter: true },
                { id: "overview", label: "Overview", icon: Activity, dividerAfter: false },
                { id: "models", label: "Models & Aliases", icon: Layers, dividerAfter: false },
                { id: "benchmarks", label: "Benchmarks", icon: Gauge, dividerAfter: false },
                { id: "mcp", label: "MCP Servers", icon: Wrench, dividerAfter: false },
                { id: "skills", label: "Skills Library", icon: BookOpen, dividerAfter: false },
                { id: "schedules", label: "Schedules", icon: CalendarClock, dividerAfter: false }
              ] as const
            ).map(({ id, label, icon: Icon, dividerAfter }) => {
              const selected = activeTab === id;
              return (
                <Fragment key={id}>
                  <button
                    ref={(el) => {
                      tabRefs.current[id] = el;
                    }}
                    type="button"
                    role="tab"
                    id={tabIds[id]}
                    className="nav-rail__btn"
                    aria-selected={selected}
                    aria-label={label}
                    title={label}
                    tabIndex={selected ? 0 : -1}
                    {...(selected ? ({ focusgroupstart: "" } as Record<string, string>) : {})}
                    onClick={() => selectTab(id)}
                    onKeyDown={(e) => handleTabKeyDown(e, id)}
                  >
                    <Icon size={17} aria-hidden="true" />
                    <span className="visually-hidden">{label}</span>
                  </button>
                  {dividerAfter && <span className="nav-rail__sep" aria-hidden="true" />}
                </Fragment>
              );
            })}
          </div>

          <div className="nav-rail__footer">
            {authStatus.auth_required && authStatus.authenticated && (
              <button
                type="button"
                className="nav-rail__btn"
                onClick={() => void logoutSession()}
                title="Lock session (log out)"
                aria-label="Lock session"
              >
                <Lock size={16} aria-hidden="true" />
              </button>
            )}
            <button
              type="button"
              className="nav-rail__btn"
              onClick={() => setShortcutsOpen(true)}
              aria-label="Keyboard shortcuts"
              title="Keyboard shortcuts (?)"
            >
              <Keyboard size={16} aria-hidden="true" />
            </button>
            <button
              type="button"
              className="nav-rail__btn"
              onClick={() => openSettings("clients")}
              aria-label="Settings"
              title="Settings"
            >
              <Settings size={17} aria-hidden="true" />
            </button>
          </div>
        </aside>

        <main className="shell-main">
          {errorMsg && <ErrorBanner message={errorMsg} onDismiss={() => setErrorMsg(null)} />}

          <div className="tabs">
        <div className="tabpanels-stage">
          <div
            ref={(el) => {
              panelRefs.current.chat = el;
            }}
            role="tabpanel"
            aria-labelledby={tabIds.chat}
            hidden={activeTab !== "chat" ? ("until-found" as unknown as boolean) : undefined}
          >
            <ChatTab
              snapshot={snapshot}
              onError={setErrorMsg}
              onConfirm={setConfirmState}
              onOpenMcpTab={(query) => {
                if (query) {
                  setPendingMcpSearch({ query, nonce: Date.now() });
                }
                setActiveTab("mcp");
              }}
              onOpenSkillsTab={(query) => {
                if (query) {
                  setPendingSkillSearch({ query, nonce: Date.now() });
                }
                setActiveTab("skills");
              }}
              onOpenOverviewTab={() => setActiveTab("overview")}
              onOpenModelsTab={() => setActiveTab("models")}
            />
          </div>

          <div
            ref={(el) => {
              panelRefs.current.media = el;
            }}
            role="tabpanel"
            aria-labelledby={tabIds.media}
            hidden={activeTab !== "media" ? ("until-found" as unknown as boolean) : undefined}
          >
            {(activeTab === "media" || visitedTabs.media) && (
              <Suspense fallback={<div className="empty-state">Loading Media Studio…</div>}>
                <MediaTab onError={setErrorMsg} onConfirm={setConfirmState} />
              </Suspense>
            )}
          </div>

          <div
            ref={(el) => {
              panelRefs.current.overview = el;
            }}
            role="tabpanel"
            aria-labelledby={tabIds.overview}
            hidden={activeTab !== "overview" ? ("until-found" as unknown as boolean) : undefined}
          >
            <div className="tab-stack">
              <section className="control-strip" aria-label="Routing Controls">
                {(() => {
                  const yieldedNodes = (snapshot?.nodes ?? []).filter(
                    (n) =>
                      n.yield_on_gaming &&
                      n.busy_reason &&
                      (n.busy_reason.endsWith("_gpu_busy_app") ||
                        n.busy_reason.endsWith("_gpu_busy") ||
                        n.busy_reason.endsWith("_gpu_cooldown") ||
                        n.busy_reason === "gaming_mode")
                  );
                  const isYielding = yieldedNodes.length > 0;
                  return (
                    <div className="yield-indicator">
                      <button
                        type="button"
                        className="yield-info-btn"
                        {...({
                          interestfor: autoYieldTipId,
                          popovertarget: autoYieldTipId,
                          popovertargetaction: "show"
                        } as Record<string, string>)}
                      >
                        <Gamepad2 size={15} aria-hidden="true" />
                        <strong className="yield-info-btn__text">GPU Auto-Yield</strong>
                        {isYielding && (
                          <span className="pill pill--warn">
                            YIELDING ({yieldedNodes.map((n) => n.display_name).join(", ")})
                          </span>
                        )}
                      </button>
                      <div
                        id={autoYieldTipId}
                        {...({ popover: "hint" } as Record<string, string>)}
                        className="hint-tooltip"
                      >
                        {isYielding
                          ? "Game/3D VRAM detected or 60s cooldown active — loaded GPU models evicted from VRAM and traffic routed to standby."
                          : "Automatically detects game/3D VRAM or external GPU load, evicts loaded GPU models from VRAM, and fails over to standby nodes (with 60s cooldown hold)."}
                      </div>
                    </div>
                  );
                })()}

                <fieldset className="mode-group">
                  <legend>Routing Target</legend>
                  <label className="choice-card">
                    <input
                      type="radio"
                      name="force_node"
                      value="auto"
                      checked={control.force_node === "auto"}
                      disabled={busyAction === "control"}
                      onChange={() => updateControl({ force_node: "auto" })}
                    />
                    <span>Auto Split</span>
                  </label>
                  {(snapshot?.nodes ?? []).map((n) => (
                    <label key={n.node_id} className="choice-card">
                      <input
                        type="radio"
                        name="force_node"
                        value={n.node_id}
                        checked={control.force_node === n.node_id}
                        disabled={busyAction === "control"}
                        onChange={() => updateControl({ force_node: n.node_id })}
                      />
                      <span>{n.display_name}</span>
                    </label>
                  ))}
                </fieldset>
              </section>

              <div className="panel-head">
                <h2 className="muted" style={{ margin: 0, textTransform: "uppercase", fontSize: "0.78rem" }}>
                  Compute Nodes ({snapshot?.nodes.length ?? 0})
                </h2>
                <div className="row-actions">
                  <button
                    type="button"
                    className="btn btn--sm"
                    onClick={() => selectTab("benchmarks")}
                  >
                    <Gauge size={12} aria-hidden="true" /> Run Benchmark
                  </button>
                  <button
                    type="button"
                    className="btn btn--sm btn--accent"
                    onClick={() => openSettings("nodes")}
                  >
                    <Plus size={12} aria-hidden="true" /> Add Node
                  </button>
                </div>
              </div>

              <section aria-label="Compute Nodes" className="nodes-grid">
                {(snapshot?.nodes ?? []).map((node) => (
                  <NodeCard
                    key={node.node_id}
                    node={node}
                    canRemove={(snapshot?.nodes.length ?? 0) > 1}
                    busyAction={busyAction}
                    onModelAction={triggerModelAction}
                    onRemove={removeNode}
                  />
                ))}
              </section>

              <section className="panel" aria-labelledby={aliasCaptionId}>
                <div
                  tabIndex={0}
                  role="region"
                  aria-labelledby={aliasCaptionId}
                  className="table-wrapper table-wrapper--fit"
                >
                  <table className="data-table aliases-table">
                    <caption id={aliasCaptionId}>
                      <Layers size={14} aria-hidden="true" /> Logical Model Aliases
                    </caption>
                    <colgroup>
                      <col className="col-alias" />
                      <col className="col-targets" />
                    </colgroup>
                    <thead>
                      <tr>
                        <th scope="col">Alias</th>
                        <th scope="col">Routing Targets</th>
                      </tr>
                    </thead>
                    <tbody>
                      {(snapshot?.aliases ?? []).length === 0 ? (
                        <tr>
                          <td colSpan={2} className="muted empty-cell">
                            No model aliases configured.
                          </td>
                        </tr>
                      ) : (
                        (snapshot?.aliases ?? []).map((a) => {
                        const isAuto = a.managed_by === "auto";
                        const metaTitle = isAuto
                          ? `${a.auto_score != null ? `${a.auto_score.toFixed(1)} pts · ` : ""}${a.auto_reason || "Automatically scored"}`
                          : "Manually pinned";
                        return (
                          <tr key={a.alias}>
                            <th scope="row">
                              <div className="alias-cell__top">
                                <span className="alias-name">{a.alias}</span>
                                {a.task_kind !== a.alias && (
                                  <span className="alias-kind">· {a.task_kind}</span>
                                )}
                                {isAuto ? (
                                  <span className="alias-mode alias-mode--auto" title={metaTitle}>
                                    <span className="alias-mode__dot" aria-hidden="true" />
                                    Auto
                                  </span>
                                ) : (
                                  <span className="pill" title={metaTitle}>Manual</span>
                                )}
                              </div>
                              {isAuto && (a.auto_score != null || a.auto_reason) && (
                                <div className="alias-reason" title={metaTitle}>
                                  {metaTitle}
                                </div>
                              )}
                            </th>
                            <td>
                              <div className="target-stack">
                                <div className="target-row">
                                  <span className="node-tag">{a.primary_node}</span>
                                  <code className="code-truncate alias-model" title={a.primary_model}>
                                    {truncateMiddle(a.primary_model, 64)}
                                  </code>
                                </div>
                                {a.fallback_node && a.fallback_model && (
                                  <div
                                    className="target-row target-row--fallback"
                                    title={`Fallback: ${a.fallback_node}/${a.fallback_model}`}
                                  >
                                    <span className="target-row__arrow" aria-hidden="true">↳</span>
                                    <span className="node-tag">{a.fallback_node}</span>
                                    <code className="code-truncate alias-model" title={a.fallback_model}>
                                      {truncateMiddle(a.fallback_model, 60)}
                                    </code>
                                  </div>
                                )}
                              </div>
                            </td>
                          </tr>
                        );
                      })
                      )}
                    </tbody>
                  </table>
                </div>
              </section>

              <section className="panel" aria-labelledby={traceCaptionId}>
                <div
                  tabIndex={0}
                  role="region"
                  aria-labelledby={traceCaptionId}
                  className="table-wrapper table-wrapper--fit"
                >
                  <table className="data-table traces-table">
                    <colgroup>
                      <col style={{ width: "12%" }} />
                      <col style={{ width: "28%" }} />
                      <col style={{ width: "30%" }} />
                      <col style={{ width: "10%" }} />
                      <col style={{ width: "10%" }} />
                      <col style={{ width: "10%" }} />
                    </colgroup>
                    <caption id={traceCaptionId}>
                      <Server size={14} aria-hidden="true" /> Recent Routing Traces
                    </caption>
                    <thead>
                      <tr>
                        <th scope="col">Time</th>
                        <th scope="col">Requested</th>
                        <th scope="col">Routed Target</th>
                        <th scope="col">Status</th>
                        <th scope="col">TTFT</th>
                        <th scope="col">Speed</th>
                      </tr>
                    </thead>
                    <tbody>
                      {(snapshot?.traces ?? []).length === 0 ? (
                        <tr>
                          <td colSpan={6} className="muted empty-cell">
                            No requests yet.
                          </td>
                        </tr>
                      ) : (
                        (snapshot?.traces ?? []).map((t) => {
                          const isExpanded = expandedTraceId === t.id;
                          const skipEntries = Object.entries(t.skip_reasons ?? {});
                          const isFailover = (t.attempts ?? 1) > 1 || Boolean(t.fallback_reason);
                          return (
                            <Fragment key={t.id}>
                              <tr>
                                <th scope="row">{fmtTime(t.timestamp)}</th>
                                <td>
                                  <code>{t.requested_model}</code>{" "}
                                  <span className="muted">{t.endpoint}</span>
                                </td>
                                <td>
                                  <span className="node-tag">{t.resolved_node}</span>{" "}
                                  <code>{t.resolved_model}</code>
                                  {(t.attempts ?? 1) > 1 && (
                                    <span className="pill" title={`${t.attempts} routing attempts`}>
                                      {t.attempts}x
                                    </span>
                                  )}
                                  {t.fallback_reason && (
                                    <span className="pill pill--warn">{t.fallback_reason}</span>
                                  )}
                                  {skipEntries.length > 0 && (
                                    <span
                                      className="pill"
                                      title={skipEntries
                                        .map(([nid, why]) => `${nid}: ${why}`)
                                        .join(" | ")}
                                    >
                                      skipped {skipEntries.length}
                                    </span>
                                  )}
                                  <button
                                    type="button"
                                    className="btn-ghost"
                                    aria-expanded={isExpanded}
                                    aria-label={`Explain routing decision for ${t.requested_model}`}
                                    onClick={() =>
                                      setExpandedTraceId(isExpanded ? null : t.id)
                                    }
                                    style={{ marginInlineStart: "0.4rem", padding: "0.1rem 0.4rem", fontSize: "0.72rem" }}
                                  >
                                    {isExpanded ? "Hide" : "Why"}
                                  </button>
                                </td>
                                <td>
                                  <span
                                    className={`pill ${t.status_code < 400 ? "pill--ok" : "pill--err"}`}
                                  >
                                    {t.status_code}
                                  </span>
                                </td>
                                <td>{t.ttft_ms !== null ? `${t.ttft_ms}ms` : "—"}</td>
                                <td>
                                  {t.tokens_per_sec !== null
                                    ? `${t.tokens_per_sec} t/s`
                                    : `${t.duration_ms}ms`}
                                </td>
                              </tr>
                              {isExpanded && (
                                <tr className="trace-explain-row">
                                  <td colSpan={6}>
                                    <div className="trace-explain-panel">
                                      <div>
                                        <strong>Selected:</strong>{" "}
                                        <span className="node-tag">{t.resolved_node}</span>{" "}
                                        <code>{t.resolved_model}</code>{" "}
                                        <span className="muted">
                                          (attempts: {t.attempts ?? 1}, failover:{" "}
                                          {isFailover ? "yes" : "no"}
                                          {t.fallback_reason ? ` — ${t.fallback_reason}` : ""})
                                        </span>
                                      </div>
                                      <div className="muted" style={{ fontSize: "0.78rem", marginTop: "0.25rem" }}>
                                        <span>
                                          Route latency:{" "}
                                          {t.route_latency_ms !== null && t.route_latency_ms !== undefined
                                            ? `${t.route_latency_ms}ms`
                                            : "—"}
                                        </span>
                                        {" · "}
                                        <span>
                                          Est. VRAM:{" "}
                                          {t.est_vram_mb !== null && t.est_vram_mb !== undefined
                                            ? `${t.est_vram_mb} MB`
                                            : "—"}
                                        </span>
                                        {" · "}
                                        <span>
                                          Tokens: {t.prompt_tokens ?? "—"} in / {t.completion_tokens ?? "—"} out
                                        </span>
                                      </div>
                                      {skipEntries.length > 0 && (
                                        <div style={{ marginTop: "0.3rem", fontSize: "0.78rem" }}>
                                          <strong>Rejected candidates:</strong>{" "}
                                          {skipEntries.map(([nid, why]) => (
                                            <span key={nid} className="pill" style={{ marginInlineEnd: "0.35rem" }}>
                                              {nid}: {why}
                                            </span>
                                          ))}
                                        </div>
                                      )}
                                    </div>
                                  </td>
                                </tr>
                              )}
                            </Fragment>
                          );
                        })
                      )}
                    </tbody>
                  </table>
                </div>
              </section>
            </div>
          </div>

          <div
            ref={(el) => {
              panelRefs.current.models = el;
            }}
            role="tabpanel"
            aria-labelledby={tabIds.models}
            hidden={activeTab !== "models" ? ("until-found" as unknown as boolean) : undefined}
          >
            {(activeTab === "models" || visitedTabs.models) && (
              <Suspense fallback={<div className="empty-state">Loading Models…</div>}>
                <ModelsTab
                  nodes={snapshot?.nodes ?? []}
                  aliases={snapshot?.aliases ?? []}
                  deletedAliases={snapshot?.deleted_aliases ?? []}
                  busyAction={busyAction}
                  onModelAction={triggerModelAction}
                  onStatusRefresh={fetchStatus}
                  onError={setErrorMsg}
                  onConfirm={setConfirmState}
                />
              </Suspense>
            )}
          </div>

          <div
            ref={(el) => {
              panelRefs.current.mcp = el;
            }}
            role="tabpanel"
            aria-labelledby={tabIds.mcp}
            hidden={activeTab !== "mcp" ? ("until-found" as unknown as boolean) : undefined}
          >
            {(activeTab === "mcp" || visitedTabs.mcp) && (
              <Suspense fallback={<div className="empty-state">Loading MCP Servers…</div>}>
                <McpTab
                  nodes={snapshot?.nodes ?? []}
                  initialSearch={pendingMcpSearch}
                  onError={setErrorMsg}
                  onConfirm={setConfirmState}
                />
              </Suspense>
            )}
          </div>

          <div
            ref={(el) => {
              panelRefs.current.skills = el;
            }}
            role="tabpanel"
            aria-labelledby={tabIds.skills}
            hidden={activeTab !== "skills" ? ("until-found" as unknown as boolean) : undefined}
          >
            {(activeTab === "skills" || visitedTabs.skills) && (
              <Suspense fallback={<div className="empty-state">Loading Skills…</div>}>
                <SkillsTab
                  initialSearch={pendingSkillSearch}
                  onError={setErrorMsg}
                  onConfirm={setConfirmState}
                />
              </Suspense>
            )}
          </div>

          <div
            ref={(el) => {
              panelRefs.current.schedules = el;
            }}
            role="tabpanel"
            aria-labelledby={tabIds.schedules}
            hidden={activeTab !== "schedules" ? ("until-found" as unknown as boolean) : undefined}
          >
            {(activeTab === "schedules" || visitedTabs.schedules) && (
              <Suspense fallback={<div className="empty-state">Loading Schedules…</div>}>
                <SchedulesTab
                  nodes={snapshot?.nodes ?? []}
                  aliases={snapshot?.aliases ?? []}
                  onError={setErrorMsg}
                  onOpenConversation={(convId) => {
                    selectTab("chat");
                    window.dispatchEvent(
                      new CustomEvent("splitch:open-conversation", { detail: { id: convId } })
                    );
                  }}
                />
              </Suspense>
            )}
          </div>

          <div
            ref={(el) => {
              panelRefs.current.benchmarks = el;
            }}
            role="tabpanel"
            aria-labelledby={tabIds.benchmarks}
            hidden={activeTab !== "benchmarks" ? ("until-found" as unknown as boolean) : undefined}
          >
            {(activeTab === "benchmarks" || visitedTabs.benchmarks) && (
              <Suspense fallback={<div className="empty-state">Loading Benchmarks…</div>}>
                <BenchmarksTab
                  snapshot={snapshot}
                  onStatusRefresh={fetchStatus}
                  onError={setErrorMsg}
                />
              </Suspense>
            )}
          </div>
        </div>
      </div>
        </main>
      </div>

      <ScrollToTopButton hidden={activeTab === "chat"} />

      <Suspense fallback={null}>
        <SettingsDialog
          dialogRef={settingsDialogRef}
          activeTab={settingsTab}
          onTabChange={setSettingsTab}
          snapshot={snapshot}
          onStatusRefresh={fetchStatus}
          onError={setErrorMsg}
        />
      </Suspense>

      <dialog
        ref={authDialogRef}
        aria-labelledby={authTitleId}
        {...({ closedby: "none" } as Record<string, string>)}
      >
        <h2 id={authTitleId}>
          <Lock size={16} aria-hidden="true" /> Unlock Splitch
        </h2>
        {loginError && (
          <div role="alert" className="banner banner--error">
            {loginError}
          </div>
        )}
        <form className="modal-form" onSubmit={submitLogin}>
          <label>
            API Key
            <input
              type="password"
              required
              autoFocus
              autoComplete="current-password"
              value={loginKey}
              onChange={(e) => setLoginKey(e.target.value)}
              placeholder="Enter SPLITCH_API_KEY…"
            />
          </label>
          <div className="modal-actions">
            <button type="submit" className="btn btn--accent">
              Unlock Session
            </button>
          </div>
        </form>
      </dialog>

      <ConfirmDialog pending={confirmState} onClose={() => setConfirmState(null)} />
      <KeyboardShortcutsDialog open={shortcutsOpen} onClose={() => setShortcutsOpen(false)} />
    </div>
  );
}

function NodeCard({
  node,
  canRemove,
  busyAction,
  onModelAction,
  onRemove
}: {
  node: NodeStatus;
  canRemove: boolean;
  busyAction: string | null;
  onModelAction: (nodeId: string, model: string, action: "load" | "unload") => void;
  onRemove: (nodeId: string, displayName: string) => void;
}) {
  const t = node.telemetry;
  const vramPct =
    t && t.vram_total_mb > 0
      ? Math.min(100, Math.round((t.vram_used_mb / t.vram_total_mb) * 100))
      : 0;
  const ramPct =
    t && t.ram_total_mb > 0
      ? Math.min(100, Math.round((t.ram_used_mb / t.ram_total_mb) * 100))
      : 0;
  const diskUsedGb = t ? Math.max(0, t.storage_total_gb - t.storage_free_gb) : 0;
  const diskPct =
    t && t.storage_total_gb > 0
      ? Math.min(100, Math.round((diskUsedGb / t.storage_total_gb) * 100))
      : 0;

  return (
    <article className={`node-card ${node.online ? "" : "node-card--offline"}`}>
      <header className="node-card__header">
        <div>
          <h2>{node.display_name}</h2>
          <p className="muted">
            {t?.gpu_name ?? (node.role === "gpu" ? "GPU Node" : node.role === "unified" ? "Unified Memory" : "CPU Node")}{" "}
            • {node.online ? `${node.latency_ms}ms` : "unreachable"}
          </p>
        </div>
        <div className="node-card__badges">
          {t?.gpus && t.gpus.length > 1 && (
            <span className="pill pill--accent">
              {t.gpus.length} GPUs{t.recommended_backend ? ` · ${t.recommended_backend}` : ""}
            </span>
          )}
          {t?.engine && t.engine !== "unknown" && <span className="pill">{t.engine}</span>}
          {t?.media_healthy && t.media_engine && t.media_engine !== "none" && (
            <span className="pill pill--accent">{t.media_engine}</span>
          )}
          {node.yield_on_gaming && <span className="pill">YIELD</span>}
          <span
            className={`pill ${
              node.online && t?.engine_healthy && !node.busy_reason
                ? "pill--ok"
                : node.online
                  ? "pill--warn"
                  : "pill--err"
            }`}
          >
            {!node.online
              ? "OFFLINE"
              : !node.busy_reason
                ? "READY"
                : node.busy_reason.endsWith("_engine_down")
                  ? "ENGINE OFFLINE"
                  : node.busy_reason.endsWith("_gpu_busy_app") ||
                      node.busy_reason.endsWith("_gpu_busy") ||
                      node.busy_reason === "gaming_mode"
                    ? "GPU YIELDED"
                    : node.busy_reason.endsWith("_gpu_cooldown")
                      ? "COOLDOWN"
                      : node.busy_reason.endsWith("_vram_low")
                        ? "LOW VRAM"
                        : node.busy_reason.endsWith("_circuit_open")
                          ? "CIRCUIT OPEN"
                          : node.busy_reason.endsWith("_storage_unmounted")
                          ? "UNMOUNTED"
                          : node.busy_reason.startsWith("forced_")
                            ? "STANDBY"
                            : node.busy_reason.replace(`${node.node_id}_`, "").toUpperCase()}
          </span>
          {node.in_flight > 0 && <span className="pill">{node.in_flight} ACTIVE</span>}
          {canRemove && (
            <button
              type="button"
              className="btn btn--sm btn--ghost btn--danger"
              aria-label={`Remove ${node.display_name}`}
              disabled={busyAction === `rm:${node.node_id}`}
              onClick={() => onRemove(node.node_id, node.display_name)}
            >
              <Trash2 size={12} aria-hidden="true" />
            </button>
          )}
        </div>
      </header>

      <div className="node-card__body">
        {t?.engine_error && (
          <div className="node-engine-error" role="alert" data-testid={`node-engine-error-${node.node_id}`}>
            {t.engine_error}
          </div>
        )}
        <div className="metrics-grid">
          <div className="meter">
            <span className="meter__label">
              <Cpu size={13} aria-hidden="true" />
              <span>
                {node.role === "gpu"
                  ? "VRAM"
                  : node.role === "unified"
                    ? "Unified GPU"
                    : "Accelerator"}
              </span>
            </span>
            <progress
              max={100}
              value={vramPct}
              aria-label={`${node.display_name} GPU memory usage`}
            />
            <strong className="meter__val">
              {t && t.vram_total_mb > 0
                ? `${(t.vram_used_mb / 1024).toFixed(1)} / ${(t.vram_total_mb / 1024).toFixed(1)} GB`
                : t && t.ram_total_mb > 0
                  ? `${(t.ram_used_mb / 1024).toFixed(1)} / ${(t.ram_total_mb / 1024).toFixed(1)} GB`
                  : "—"}
            </strong>
            <small className="muted meter__sub">
              {t && node.role === "gpu"
                ? `Util ${t.gpu_util_percent}% • ${t.gpu_temp_c !== null ? `${t.gpu_temp_c.toFixed(0)}°C` : "—"} • Non-LLM ${fmtGb(t.non_llm_vram_mb)}${(node.reserved_vram_mb ?? 0) > 0 ? ` • Reserved ${fmtGb(node.reserved_vram_mb ?? 0)}` : ""}`
                : node.role === "unified"
                  ? `Unified memory pool${(node.reserved_vram_mb ?? 0) > 0 ? ` • Reserved ${fmtGb(node.reserved_vram_mb ?? 0)}` : ""}`
                  : t
                    ? `CPU-only host • ${t.ram_available_mb > 0 ? `${fmtGb(t.ram_available_mb)} free` : "RAM"}`
                    : "—"}
            </small>
          </div>

          <div className="meter">
            <span className="meter__label">
              <Activity size={13} aria-hidden="true" />
              <span>RAM</span>
            </span>
            <progress
              max={100}
              value={ramPct}
              aria-label={`${node.display_name} System RAM usage`}
            />
            <strong className="meter__val">
              {t
                ? `${(t.ram_used_mb / 1024).toFixed(1)} / ${(t.ram_total_mb / 1024).toFixed(1)} GB`
                : "—"}
            </strong>
            <small className="muted meter__sub">{t ? `CPU ${t.cpu_percent}%` : "—"}</small>
          </div>

          <div className="meter">
            <span className="meter__label">
              <HardDrive size={13} aria-hidden="true" />
              <span>Storage</span>
            </span>
            <progress
              max={100}
              value={diskPct}
              aria-label={`${node.display_name} Model storage usage`}
            />
            <strong className="meter__val">
              {t && t.storage_mounted
                ? `${t.storage_free_gb.toFixed(0)} GB free`
                : "UNMOUNTED"}
            </strong>
            <small className="muted meter__sub" title={t?.storage_path || ""}>
              {t?.storage_path || "—"}
            </small>
          </div>
        </div>

        {t?.gpus && t.gpus.length > 1 && (
          <div className="gpu-sublist" aria-label={`${node.display_name} GPU devices`}>
            {t.gpus.map((g) => {
              const gPct =
                g.vram_total_mb > 0
                  ? Math.min(100, Math.round((g.vram_used_mb / g.vram_total_mb) * 100))
                  : 0;
              const watchedList = node.yield_gpu_indices ?? [];
              const isWatched = watchedList.length === 0 || watchedList.includes(g.index);
              return (
                <div key={`${g.index}-${g.bus_id ?? g.name}`} className="gpu-subrow">
                  <span className="gpu-subrow__id">
                    <span className="pill">GPU {g.index}</span>
                    <span className="gpu-subrow__name" title={g.name}>
                      {g.name
                        .replace(/\bGeForce\s+/i, "")
                        .replace(/\s+\d+-Core Processor$/i, " iGPU")}
                    </span>
                  </span>
                  <progress
                    max={100}
                    value={gPct}
                    aria-label={`GPU ${g.index} ${g.name} VRAM usage`}
                  />
                  <strong className="meter__val">
                    {g.vram_total_mb > 0
                      ? `${(g.vram_used_mb / 1024).toFixed(1)} / ${(g.vram_total_mb / 1024).toFixed(1)} GB`
                      : "—"}
                  </strong>
                  <small className="muted meter__sub">
                    {`${g.util_percent}% • ${g.temp_c !== null ? `${g.temp_c.toFixed(0)}°C` : "—"}`}
                    {g.non_llm_vram_mb > 0 ? ` • Ext ${fmtGb(g.non_llm_vram_mb)}` : ""}
                    {node.yield_on_gaming && watchedList.length > 0 && !isWatched ? " • Unwatched" : ""}
                  </small>
                </div>
              );
            })}
          </div>
        )}

        <div className="models-list">
          <h3>Engine Models</h3>
          {!t || !t.engine_healthy ? (
            <p className="muted">Offline ({node.engine_url})</p>
          ) : t.models.length === 0 && (t.strata_models?.length ?? 0) === 0 && (t.mlx_models?.length ?? 0) === 0 ? (
            <p className="muted">No models.</p>
          ) : (
            <ul>
              {[...t.models, ...(t.strata_models ?? []), ...(t.mlx_models ?? [])].map((m) => {
                const isLoaded = m.status === "loaded";
                const action = isLoaded ? "unload" : "load";
                const key = `${node.node_id}:${m.id}:${action}`;
                return (
                  <li key={m.id} className="model-row">
                    <div className="model-row__meta">
                      <span className="alias-model" title={m.id}>
                        {truncateMiddle(m.id, 38)}
                      </span>
                      <span className={`model-status ${isLoaded ? "model-status--loaded" : "model-status--idle"}`}>
                        <span className="model-status__dot" aria-hidden="true" />
                        {m.status}
                      </span>
                      {(m.capabilities ?? []).slice(0, 3).map((cap) => (
                        <span
                          key={cap}
                          className={`cap-tag ${cap === "vision" ? "cap-tag--accent" : cap === "uncen" ? "cap-tag--warn" : ""}`}
                        >
                          {cap}
                        </span>
                      ))}
                    </div>
                    {(t.engine === "llama-server" || t.engine === "ollama" || t.engine === "mlx-lm") && (
                      <button
                        type="button"
                        className="btn btn--sm"
                        disabled={busyAction === key}
                        onClick={() => onModelAction(node.node_id, m.id, action)}
                      >
                        <Power size={12} aria-hidden="true" />
                        {isLoaded ? "Unload" : "Load"}
                      </button>
                    )}
                  </li>
                );
              })}
            </ul>
          )}
        </div>
      </div>

      <footer className="node-card__footer muted">
        <span>Agent: {node.agent_url}</span>
        <span>Engine: {node.engine_url}</span>
      </footer>
    </article>
  );
}
