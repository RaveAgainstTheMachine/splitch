import { useState } from "react";
import {
  Columns2,
  Cpu,
  Download,
  FileText,
  Folder,
  GitCompareArrows,
  LayoutGrid,
  Lock,
  Network,
  PanelLeftClose,
  PanelLeftOpen,
  PanelRightOpen,
  Radio,
  Scale,
  SlidersHorizontal,
  Zap
} from "lucide-react";
import type { InspectedArtifact } from "../ArtifactPreview";
import { RulesGuardPopover } from "./RulesGuardPopover";
import type { DraftChatConfig } from "./chatHelpers";
import type {
  ArtifactRecord,
  ConversationSummary,
  DashboardSnapshot,
  RulesAuditSnapshot,
  SwarmRunRecord
} from "../../types";

export interface ModelOption {
  value: string;
  label: string;
  capabilities?: string[];
}

export interface ChatToolbarProps {
  sidebarCollapsed: boolean;
  onToggleSidebar: () => void;
  modelSelectId: string;
  execNodeId: string;
  effectiveConfig: DraftChatConfig;
  streaming: boolean;
  modelOptions: ModelOption[];
  snapshot: DashboardSnapshot | null;
  updateConfig: (patch: Partial<DraftChatConfig>) => void;
  openWorkspaceBrowser: () => void;
  chatLayout: "single" | "split" | "tile";
  onSetChatLayoutMode: (mode: "single" | "split" | "tile") => void;
  onCompareModels: () => void;
  onOpenSecondOpinion?: () => void;
  broadcastMode: boolean;
  onToggleBroadcastMode: () => void;
  swarmRuns: SwarmRunRecord[];
  latestSwarmRun: SwarmRunRecord | null;
  swarmLayout: "single" | "split" | "tile";
  onSetSwarmLayout: (mode: "single" | "split" | "tile") => void;
  onInspectSwarmAgent: (runId: string, agentId: string) => void;
  convArtifacts: ArtifactRecord[];
  artifactPaneOpen: boolean;
  onToggleArtifactPane: () => void;
  inspectedArtifact: InspectedArtifact | null;
  lastArtifact: InspectedArtifact | null;
  onOpenArtifactInPane: (artifact: InspectedArtifact) => void;
  rulesAudit: RulesAuditSnapshot | null;
  onRefreshRulesAudit: () => void;
  toolbarMenuOpen: boolean;
  onToggleToolbarMenu: () => void;
  onCloseToolbarMenu: () => void;
  activeConv: ConversationSummary | null;
  hasMessages: boolean;
  onExportMarkdown: () => void;
}

export function ChatToolbar({
  sidebarCollapsed,
  onToggleSidebar,
  modelSelectId,
  execNodeId,
  effectiveConfig,
  streaming,
  modelOptions,
  snapshot,
  updateConfig,
  openWorkspaceBrowser,
  chatLayout,
  onSetChatLayoutMode,
  onCompareModels,
  onOpenSecondOpinion,
  broadcastMode,
  onToggleBroadcastMode,
  swarmRuns,
  latestSwarmRun,
  swarmLayout,
  onSetSwarmLayout,
  onInspectSwarmAgent,
  convArtifacts,
  artifactPaneOpen,
  onToggleArtifactPane,
  inspectedArtifact,
  lastArtifact,
  onOpenArtifactInPane,
  rulesAudit,
  onRefreshRulesAudit,
  toolbarMenuOpen,
  onToggleToolbarMenu,
  onCloseToolbarMenu,
  activeConv,
  hasMessages,
  onExportMarkdown
}: ChatToolbarProps) {
  const [layoutMenuOpen, setLayoutMenuOpen] = useState(false);
  const controlsActive = effectiveConfig.swarm_enabled || effectiveConfig.auto_approve;

  return (
    <header className="chat-toolbar">
      <div className="chat-toolbar__group">
        <button
          type="button"
          className="btn btn--sm btn--ghost chat-sidebar-toggle"
          onClick={onToggleSidebar}
          aria-label={sidebarCollapsed ? "Expand chat sidebar" : "Collapse chat sidebar"}
          title={sidebarCollapsed ? "Expand sidebar" : "Collapse sidebar"}
        >
          {sidebarCollapsed ? (
            <PanelLeftOpen size={15} aria-hidden="true" />
          ) : (
            <PanelLeftClose size={15} aria-hidden="true" />
          )}
        </button>

        <label htmlFor={modelSelectId} className="toolbar-pill">
          <Zap size={12} aria-hidden="true" className="toolbar-pill__icon" />
          <span className="visually-hidden">Model</span>
          <select
            id={modelSelectId}
            value={effectiveConfig.model}
            disabled={streaming}
            onChange={(e) => updateConfig({ model: e.target.value })}
          >
            {modelOptions.map((o) => (
              <option key={o.value} value={o.value}>
                {o.label}
              </option>
            ))}
          </select>
        </label>
        {(modelOptions.find((o) => o.value === effectiveConfig.model)?.capabilities ?? []).length > 0 && (
          <span className="repo-slice__badges" aria-label="Selected model capabilities">
            {(modelOptions.find((o) => o.value === effectiveConfig.model)?.capabilities ?? [])
              .slice(0, 3)
              .map((cap) => (
                <span
                  key={cap}
                  className={`cap-tag ${cap === "vision" ? "cap-tag--accent" : cap === "uncen" ? "cap-tag--warn" : ""}`}
                >
                  {cap}
                </span>
              ))}
          </span>
        )}

        {(() => {
          const boundNode = effectiveConfig.exec_node.trim();
          const boundSub = effectiveConfig.workspace_subpath.trim();
          const isLocked = Boolean(activeConv && hasMessages && (boundNode || boundSub));
          const boundNodeObj = boundNode
            ? (snapshot?.nodes ?? []).find((n) => n.node_id === boundNode)
            : undefined;
          const wsOffline = Boolean(boundNodeObj && !boundNodeObj.online);
          const wsEngineDown = Boolean(
            boundNodeObj &&
              boundNodeObj.online &&
              boundNodeObj.telemetry &&
              !boundNodeObj.telemetry.engine_healthy &&
              !boundNodeObj.telemetry.strata_healthy &&
              !boundNodeObj.telemetry.mlx_healthy
          );

          if (isLocked) {
            const label = boundNode
              ? `${boundNodeObj?.display_name || boundNode}:${boundSub || "."}`
              : boundSub || ".";
            return (
              <span
                className={`toolbar-pill ${wsOffline ? "toolbar-pill--warn" : ""}`}
                title={
                  wsOffline
                    ? `Bound workspace node '${boundNode}' is offline — tool execution paused (no cross-node fallback). Fork chat to switch workspace.`
                    : wsEngineDown
                      ? `Workspace '${label}' online (inference engine down — remote model nodes still usable)`
                      : `Locked workspace binding: ${label} (fork chat to switch)`
                }
                aria-label={`Locked workspace ${label}`}
              >
                <Lock size={11} aria-hidden="true" className="toolbar-pill__icon" />
                <span>
                  {label}
                  {wsOffline ? " · offline" : wsEngineDown ? " · tools only" : ""}
                </span>
              </span>
            );
          }

          return (
            <>
              <label htmlFor={execNodeId} className="toolbar-pill">
                <Cpu size={12} aria-hidden="true" className="toolbar-pill__icon" />
                <span className="visually-hidden">Tools Node</span>
                <select
                  id={execNodeId}
                  value={effectiveConfig.exec_node}
                  disabled={streaming}
                  onChange={(e) => updateConfig({ exec_node: e.target.value })}
                >
                  <option value="">Auto Node</option>
                  {(snapshot?.nodes ?? []).map((n) => {
                    const memMb = n.telemetry?.vram_total_mb || n.telemetry?.ram_total_mb || 0;
                    const memGb = memMb > 0 ? `${(memMb / 1024).toFixed(0)}GB` : "";
                    const engNote =
                      n.online &&
                      n.telemetry &&
                      !n.telemetry.engine_healthy &&
                      !n.telemetry.strata_healthy &&
                      !n.telemetry.mlx_healthy
                        ? " — tools only"
                        : "";
                    return (
                      <option key={n.node_id} value={n.node_id}>
                        {n.display_name}
                        {memGb ? ` (${memGb})` : ""}
                        {!n.online ? " — offline" : n.telemetry?.tools_enabled ? engNote : " — tools off"}
                      </option>
                    );
                  })}
                </select>
              </label>

              <button
                type="button"
                className="toolbar-pill toolbar-pill--btn"
                disabled={streaming}
                onClick={openWorkspaceBrowser}
                title={`Workspace directory: ${effectiveConfig.workspace_subpath || "."}`}
              >
                <Folder size={12} aria-hidden="true" className="toolbar-pill__icon" />
                <span>{effectiveConfig.workspace_subpath || "workspace"}</span>
              </button>
            </>
          );
        })()}
      </div>

      <div className="chat-toolbar__group chat-toolbar__toggles">
        <div className="chat-toolbar__controls-anchor">
          <button
            type="button"
            className={`btn btn--sm ${layoutMenuOpen || chatLayout !== "single" ? "btn--accent" : "btn--ghost"}`}
            aria-expanded={layoutMenuOpen}
            aria-label="Chat layout"
            title="Switch pane layout or compare 2 models"
            onClick={() => setLayoutMenuOpen((v) => !v)}
          >
            {chatLayout === "split" ? (
              <Columns2 size={13} aria-hidden="true" />
            ) : (
              <LayoutGrid size={13} aria-hidden="true" />
            )}
            <span>{chatLayout === "single" ? "Layout" : chatLayout === "split" ? "Split" : "Tile"}</span>
            {chatLayout !== "single" && <span className="toolbar-dot" aria-hidden="true" />}
          </button>

          {layoutMenuOpen && (
            <div className="chat-toolbar__popover" role="menu" aria-label="Chat layout menu">
              {(["single", "split", "tile"] as const).map((mode) => (
                <button
                  key={mode}
                  type="button"
                  role="menuitemradio"
                  aria-checked={chatLayout === mode}
                  className={`btn btn--sm chat-layout-popover__item ${chatLayout === mode ? "btn--accent" : "btn--ghost"}`}
                  onClick={() => {
                    onSetChatLayoutMode(mode);
                    setLayoutMenuOpen(false);
                  }}
                >
                  {mode === "split" ? (
                    <Columns2 size={13} aria-hidden="true" />
                  ) : (
                    <LayoutGrid size={13} aria-hidden="true" />
                  )}
                  <span>
                    {mode === "single"
                      ? "Single pane"
                      : mode === "split"
                        ? "Split (2 panes)"
                        : "Tile (up to 4 panes)"}
                  </span>
                </button>
              ))}
              {modelOptions.length >= 2 && (
                <>
                  <span className="chat-layout-popover__sep" aria-hidden="true" />
                  <button
                    type="button"
                    role="menuitem"
                    className="btn btn--sm btn--ghost chat-layout-popover__item"
                    onClick={() => {
                      onCompareModels();
                      setLayoutMenuOpen(false);
                    }}
                    title="Compare 2 models side-by-side with Broadcast"
                  >
                    <GitCompareArrows size={13} aria-hidden="true" />
                    <span>Compare 2 Models</span>
                  </button>
                </>
              )}
              {onOpenSecondOpinion && (
                <>
                  <span className="chat-layout-popover__sep" aria-hidden="true" />
                  <button
                    type="button"
                    role="menuitem"
                    data-action="second-opinion"
                    className="btn btn--sm btn--ghost chat-layout-popover__item"
                    onClick={() => {
                      onOpenSecondOpinion();
                      setLayoutMenuOpen(false);
                    }}
                    title="Cross-Model Second Opinion (N-Family Compare & Security Review)"
                  >
                    <Scale size={13} aria-hidden="true" />
                    <span>Second Opinion (N-Family)</span>
                  </button>
                </>
              )}
            </div>
          )}
        </div>

        {chatLayout !== "single" && (
          <button
            type="button"
            className={`btn btn--sm ${broadcastMode ? "btn--accent" : "btn--ghost"}`}
            onClick={onToggleBroadcastMode}
            aria-pressed={broadcastMode}
            title="Broadcast prompt to all open chat panes simultaneously"
          >
            <Radio size={12} aria-hidden="true" />
            Broadcast
          </button>
        )}

        {swarmRuns.length > 0 && (
          <button
            type="button"
            className="btn btn--sm btn--ghost"
            onClick={() => {
              const lastRun = swarmRuns[swarmRuns.length - 1];
              const firstAgent = lastRun?.agents[0];
              if (lastRun) {
                onInspectSwarmAgent(lastRun.id, firstAgent?.id ?? "");
              }
            }}
            title="Open Swarm Inspector"
            aria-label="Open Swarm Inspector"
          >
            <Network size={13} aria-hidden="true" />
          </button>
        )}

        {latestSwarmRun && (
          <div className="swarm-layout-group" role="group" aria-label="Swarm layout">
            {(["single", "split", "tile"] as const).map((mode) => (
              <button
                key={mode}
                type="button"
                className={`btn btn--sm ${swarmLayout === mode ? "btn--accent" : "btn--ghost"}`}
                onClick={() => onSetSwarmLayout(mode)}
                aria-pressed={swarmLayout === mode}
                title={
                  mode === "single"
                    ? "Coordinator thread only"
                    : mode === "split"
                      ? "Side-by-side Coordinator + Swarm workers"
                      : "Full-width Swarm Tile Grid"
                }
              >
                {mode === "tile" && <LayoutGrid size={12} aria-hidden="true" />}
                {mode === "single" ? "Single" : mode === "split" ? "Split" : "Tile"}
              </button>
            ))}
          </div>
        )}

        {convArtifacts.length > 0 && (
          <button
            type="button"
            className={`btn btn--sm ${artifactPaneOpen ? "btn--accent" : "btn--ghost"}`}
            onClick={onToggleArtifactPane}
            title="Toggle Persistent Artifacts Pane"
            aria-label="Toggle Artifacts Pane"
            aria-pressed={artifactPaneOpen}
          >
            <FileText size={13} aria-hidden="true" /> Artifacts ({convArtifacts.length})
          </button>
        )}

        {!inspectedArtifact && lastArtifact && (
          <button
            type="button"
            className="btn btn--sm btn--ghost"
            onClick={() => onOpenArtifactInPane(lastArtifact)}
            title={`Open ${lastArtifact.label} in split pane`}
            aria-label="Open artifact split pane"
          >
            <PanelRightOpen size={14} aria-hidden="true" />
          </button>
        )}

        <RulesGuardPopover audit={rulesAudit} onRefresh={onRefreshRulesAudit} />

        <div className="chat-toolbar__controls-anchor">
          <button
            type="button"
            className={`btn btn--sm ${toolbarMenuOpen ? "btn--accent" : "btn--ghost"}`}
            aria-expanded={toolbarMenuOpen}
            aria-label="Chat controls"
            title="Tools, Swarm, Auto-Approve & Export"
            onClick={onToggleToolbarMenu}
          >
            <SlidersHorizontal size={13} aria-hidden="true" />
            <span>Controls</span>
            {controlsActive && <span className="toolbar-dot" aria-hidden="true" />}
          </button>

          {toolbarMenuOpen && (
            <div className="chat-toolbar__popover" role="menu" aria-label="Chat controls menu">
              <label className="toolbar-switch">
                <span>Tools</span>
                <input
                  type="checkbox"
                  {...({ switch: "" } as Record<string, string>)}
                  checked={effectiveConfig.tools_enabled}
                  disabled={streaming}
                  onChange={(e) => updateConfig({ tools_enabled: e.target.checked })}
                />
              </label>

              <label
                className="toolbar-switch"
                title="Enable multi-agent swarm delegation across cluster nodes"
              >
                <span>Swarm</span>
                <input
                  type="checkbox"
                  {...({ switch: "" } as Record<string, string>)}
                  checked={effectiveConfig.swarm_enabled}
                  disabled={streaming}
                  onChange={(e) => updateConfig({ swarm_enabled: e.target.checked })}
                />
              </label>

              <label
                className="toolbar-switch"
                title="Opt in to Obsidian-compatible Markdown Vault tools for this chat"
              >
                <span>Vault</span>
                <input
                  type="checkbox"
                  {...({ switch: "" } as Record<string, string>)}
                  checked={Boolean(effectiveConfig.vault_enabled)}
                  disabled={streaming}
                  onChange={(e) => updateConfig({ vault_enabled: e.target.checked })}
                />
              </label>

              <label
                className="toolbar-switch"
                title="Skip approval prompts for write_file & run_command"
              >
                <span>Auto-Approve</span>
                <input
                  type="checkbox"
                  {...({ switch: "" } as Record<string, string>)}
                  checked={effectiveConfig.auto_approve}
                  disabled={streaming}
                  onChange={(e) => updateConfig({ auto_approve: e.target.checked })}
                />
              </label>

              {activeConv && hasMessages && (
                <button
                  type="button"
                  className="btn btn--sm btn--ghost"
                  style={{ justifyContent: "flex-start" }}
                  onClick={() => {
                    onExportMarkdown();
                    onCloseToolbarMenu();
                  }}
                >
                  <Download size={13} aria-hidden="true" />
                  Export Markdown
                </button>
              )}
            </div>
          )}
        </div>
      </div>
    </header>
  );
}
