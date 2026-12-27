import { useEffect, useState, type FormEvent, type RefObject } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { pathBasename, truncateMiddle } from "../../utils/paths";
import {
  ArrowDownWideNarrow,
  ArrowUpNarrowWide,
  BookOpen,
  Check,
  ChevronDown,
  ChevronRight,
  Clock,
  Download,
  ExternalLink,
  Flame,
  Heart,
  Loader2,
  Lock,
  Play,
  Search,
  Square,
  X
} from "lucide-react";
import type { ConfirmState } from "../ConfirmDialog";
import { StrataPane } from "../StrataPane";
import type {
  DownloadJob,
  HfGgufFile,
  HfRepoDetails,
  HfRepoResult,
  NodeModelInventory,
  NodeModelRecommendations,
  NodeStatus
} from "../../types";
import {
  SORT_LABELS,
  fmtCompact,
  fmtContextLen,
  fmtRelativeDate,
  nodeBudgetGb,
  safeExternalHref,
  splitExtension,
  splitRepoId,
  type EngineModel,
  type SortKey
} from "./modelFormatters";

export interface HfCatalogPaneProps {
  nodes: NodeStatus[];
  inventory: NodeModelInventory[];
  busyAction: string | null;
  searchFormat: "gguf" | "mlx" | "strata";
  onFormatChange: (fmt: "gguf" | "mlx" | "strata") => void;
  targetNode: string;
  onTargetNodeChange: (nodeId: string) => void;
  targetGpu: string;
  onTargetGpuChange: (gpu: string) => void;
  selectedNodeObj: NodeStatus | undefined;
  selectedNodeGpus: NonNullable<NonNullable<NodeStatus["telemetry"]>["gpus"]>;
  fitSwitchId: string;
  onlyFitting: boolean;
  selectedBudgetGb: number;
  onOnlyFittingToggle: (checked: boolean) => void;
  selectedStrataPath: string;
  onSelectedStrataPathChange: (path: string) => void;
  onAssignAliases: (nodeId: string, modelId: string) => void;
  onStatusRefresh: () => Promise<void>;
  onConfirm: (state: ConfirmState) => void;
  query: string;
  onQueryChange: (q: string) => void;
  sortBy: SortKey;
  sortDesc: boolean;
  searching: boolean;
  onSearchSubmit: (e: FormEvent) => void | Promise<void>;
  onClearResults: () => void;
  onSortChange: (sort: SortKey) => void;
  onDirectionToggle: () => void;
  downloadNotice: string;
  sortStatusText: string;
  sortedRepos: HfRepoResult[];
  visibleRepos: HfRepoResult[];
  selectedTargetLabel: string;
  listRef: RefObject<HTMLDivElement | null>;
  selectedRepo: string | null;
  onInspectRepo: (repoId: string) => void | Promise<void>;
  onCollapseRepo: () => void;
  repoFitsSelected: (repo: HfRepoResult) => boolean | null;
  repoMinSizeGb: (repo: HfRepoResult) => number | null;
  repoDetailsMap: Record<string, HfRepoDetails>;
  filterGgufList: (files: HfGgufFile[]) => HfGgufFile[];
  loadingFiles: boolean;
  descExpanded: boolean;
  onToggleDescExpanded: () => void;
  fitFilter: string;
  onFitFilterChange: (filter: string) => void;
  nodeNameById: Record<string, string>;
  startingPulls: Record<string, boolean>;
  allDownloads: DownloadJob[];
  onDiskByNode: Record<string, Set<string>>;
  findEngineModel: (nodeId: string, filename: string) => EngineModel | null;
  onOpenDownloads: () => void;
  onModelAction: (nodeId: string, model: string, action: "load" | "unload") => Promise<void>;
  onPullGguf: (
    repoId: string,
    filename: string,
    nodeId: string,
    format: "gguf" | "mlx",
    shardFiles?: string[],
    mmprojFilename?: string | null
  ) => void | Promise<void>;
}

export function HfCatalogPane({
  nodes,
  inventory,
  busyAction,
  searchFormat,
  onFormatChange,
  targetNode,
  onTargetNodeChange,
  targetGpu,
  onTargetGpuChange,
  selectedNodeObj,
  selectedNodeGpus,
  fitSwitchId,
  onlyFitting,
  selectedBudgetGb,
  onOnlyFittingToggle,
  selectedStrataPath,
  onSelectedStrataPathChange,
  onAssignAliases,
  onStatusRefresh,
  onConfirm,
  query,
  onQueryChange,
  sortBy,
  sortDesc,
  searching,
  onSearchSubmit,
  onClearResults,
  onSortChange,
  onDirectionToggle,
  downloadNotice,
  sortStatusText,
  sortedRepos,
  visibleRepos,
  selectedTargetLabel,
  listRef,
  selectedRepo,
  onInspectRepo,
  onCollapseRepo,
  repoFitsSelected,
  repoMinSizeGb,
  repoDetailsMap,
  filterGgufList,
  loadingFiles,
  descExpanded,
  onToggleDescExpanded,
  fitFilter,
  onFitFilterChange,
  nodeNameById,
  startingPulls,
  allDownloads,
  onDiskByNode,
  findEngineModel,
  onOpenDownloads,
  onModelAction,
  onPullGguf
}: HfCatalogPaneProps) {
  const [expandedShards, setExpandedShards] = useState<Record<string, boolean>>({});
  const [hwRecs, setHwRecs] = useState<NodeModelRecommendations | null>(null);
  const toggleShardList = (key: string) =>
    setExpandedShards((prev) => ({ ...prev, [key]: !prev[key] }));

  useEffect(() => {
    if (!targetNode) {
      setHwRecs(null);
      return;
    }
    let cancelled = false;
    void (async () => {
      try {
        const res = await fetch(
          `/api/models/recommendations?node_id=${encodeURIComponent(targetNode)}`
        );
        if (!res.ok) return;
        const list = (await res.json()) as NodeModelRecommendations[];
        if (!cancelled) setHwRecs(list[0] ?? null);
      } catch {
        // Non-critical recommendation panel
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [targetNode]);

  return (
    <section className="panel">
      <div className="panel-head">
        <h2>Hugging Face</h2>
        <div className="hf-target-controls">
          <label className="inline-field">
            <span className="muted">Format</span>
            <select
              aria-label="Model format"
              value={searchFormat}
              onChange={(e) => onFormatChange(e.target.value as "gguf" | "mlx" | "strata")}
            >
              <option value="gguf">GGUF (Universal Quantized)</option>
              <option value="mlx">MLX (Apple Silicon)</option>
              <option value="strata">Strata (Sparse MoE)</option>
            </select>
          </label>

          <label className="inline-field">
            <span className="muted">Node</span>
            <select value={targetNode} onChange={(e) => onTargetNodeChange(e.target.value)}>
              {nodes.map((n) => {
                const budget = nodeBudgetGb(n, "all");
                return (
                  <option key={n.node_id} value={n.node_id}>
                    {n.display_name}
                    {budget > 0 ? ` — ${budget.toFixed(1)} GB` : ""}
                    {n.online ? "" : " (offline)"}
                  </option>
                );
              })}
            </select>
          </label>

          {selectedNodeGpus.length > 1 && (
            <label className="inline-field">
              <span className="muted">GPU</span>
              <select
                aria-label="Target GPU on selected node"
                value={targetGpu}
                onChange={(e) => onTargetGpuChange(e.target.value)}
              >
                <option value="all">
                  All {selectedNodeGpus.length} GPUs ({nodeBudgetGb(selectedNodeObj, "all").toFixed(1)} GB)
                </option>
                {selectedNodeGpus.map((g) => (
                  <option key={g.index} value={String(g.index)}>
                    GPU {g.index}: {g.name} ({((g.vram_total_mb / 1024) * 0.88).toFixed(1)} GB)
                  </option>
                ))}
              </select>
            </label>
          )}

          <label className="fit-switch" htmlFor={fitSwitchId}>
            <input
              id={fitSwitchId}
              type="checkbox"
              {...({ switch: "" } as Record<string, string>)}
              checked={onlyFitting}
              disabled={selectedBudgetGb <= 0}
              onChange={(e) => onOnlyFittingToggle(e.target.checked)}
            />
            <span>
              Only show models that fit
              {selectedBudgetGb > 0 ? ` (≤ ${selectedBudgetGb.toFixed(1)} GB)` : ""}
            </span>
          </label>
        </div>
      </div>

      {searchFormat === "strata" && (
        <StrataPane
          nodes={nodes}
          targetNode={targetNode}
          selectedModelPath={selectedStrataPath}
          onAssignAlias={onAssignAliases}
          onStatusRefresh={onStatusRefresh}
          onConfirm={onConfirm}
        />
      )}

      {hwRecs && hwRecs.recommendations.length > 0 && (
        <details className="chat-disclosure" data-testid="hw-model-recommendations">
          <summary>
            <span>
              Recommended for {hwRecs.display_name} ({hwRecs.backend.toUpperCase()} ·{" "}
              {hwRecs.vram_total_gb > 0
                ? `${hwRecs.vram_total_gb} GB ${hwRecs.is_unified ? "Unified" : "VRAM"}`
                : `${hwRecs.ram_total_gb} GB RAM`}
              ) — {hwRecs.recommendations.length} picks
            </span>
          </summary>
          <div className="table-wrapper table-wrapper--fit">
            <table className="data-table">
              <thead>
                <tr>
                  <th>Role</th>
                  <th>Model</th>
                  <th>Quant</th>
                  <th>Fit</th>
                  <th>Est. Size</th>
                  <th>Action</th>
                </tr>
              </thead>
              <tbody>
                {hwRecs.recommendations.map((rec) => (
                  <tr key={`${rec.role}-${rec.hf_repo}`}>
                    <td>
                      <span className="pill">{rec.role}</span>
                    </td>
                    <td className="code-truncate" title={`${rec.name} (${rec.hf_repo})`}>
                      {rec.name}
                    </td>
                    <td>
                      <span className="pill">{rec.recommended_quant}</span>
                    </td>
                    <td>
                      <span
                        className={`pill ${
                          rec.fit_tier === "full_gpu" || rec.fit_tier === "unified_memory"
                            ? "pill--ok"
                            : "pill--warn"
                        }`}
                        title={rec.reason}
                      >
                        {rec.fit_tier.replace("_", " ")}
                      </span>
                    </td>
                    <td>{rec.est_vram_gb.toFixed(1)} GB</td>
                    <td>
                      {rec.installed ? (
                        <span className="pill pill--ok">
                          <Check size={11} aria-hidden="true" /> Installed
                        </span>
                      ) : (
                        <button
                          type="button"
                          className="btn btn--sm btn--ghost"
                          onClick={() => {
                            onQueryChange(rec.hf_repo);
                            void onInspectRepo(rec.hf_repo);
                          }}
                          title={`Inspect ${rec.hf_repo}`}
                        >
                          <Search size={11} aria-hidden="true" /> Inspect
                        </button>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </details>
      )}

      <form className="hf-controls" onSubmit={onSearchSubmit}>
        <input
          type="search"
          value={query}
          onChange={(e) => onQueryChange(e.target.value)}
          placeholder={
            searchFormat === "strata"
              ? "Filter Strata models on Hugging Face (optional)…"
              : searchFormat === "mlx"
                ? "Search MLX models on Hugging Face…"
                : "Search GGUF models…"
          }
          aria-label="Search Hugging Face models"
        />
        <select
          aria-label="Sort repositories by"
          value={sortBy}
          onChange={(e) => onSortChange(e.target.value as SortKey)}
        >
          {(Object.keys(SORT_LABELS) as SortKey[]).map((key) => (
            <option key={key} value={key}>
              Sort: {SORT_LABELS[key]}
            </option>
          ))}
        </select>
        <button
          type="button"
          className="btn"
          aria-pressed={!sortDesc}
          aria-label={`Sort order: ${sortDesc ? "descending" : "ascending"}`}
          onClick={onDirectionToggle}
        >
          {sortDesc ? (
            <>
              <ArrowDownWideNarrow size={14} aria-hidden="true" /> Desc
            </>
          ) : (
            <>
              <ArrowUpNarrowWide size={14} aria-hidden="true" /> Asc
            </>
          )}
        </button>
        <button type="submit" className="btn btn--accent" disabled={searching}>
          <Search size={14} aria-hidden="true" />
          {searching ? "Searching..." : "Search HF"}
        </button>
      </form>

      <p role="status" className="visually-hidden">
        {downloadNotice || sortStatusText}
      </p>

      {sortedRepos.length > 0 && (
        <div className="hf-results">
          <div className="hf-results__meta muted">
            <span>
              {onlyFitting && selectedBudgetGb > 0 ? (
                <>
                  Showing <strong>{visibleRepos.length}</strong> of {sortedRepos.length} repositories
                  fitting <strong>{selectedTargetLabel}</strong> (≤ {selectedBudgetGb.toFixed(1)} GB)
                </>
              ) : (
                <>{sortedRepos.length} repositories</>
              )}
            </span>
            <button
              type="button"
              className="btn btn--sm btn--ghost"
              onClick={onClearResults}
            >
              <X size={12} aria-hidden="true" /> Clear results
            </button>
          </div>

          {visibleRepos.length === 0 ? (
            <div className="hf-empty-fit">
              <p className="muted">
                None of the {sortedRepos.length} search results have a GGUF quant estimated to fit
                within {selectedBudgetGb.toFixed(1)} GB on {selectedTargetLabel}.
              </p>
              <button
                type="button"
                className="btn btn--sm"
                onClick={() => onOnlyFittingToggle(false)}
              >
                Show all {sortedRepos.length} results
              </button>
            </div>
          ) : (
            <div ref={listRef} className="hf-list">
              {visibleRepos.map((r) => {
                const { owner, name } = splitRepoId(r.repo_id);
                const isSelected = selectedRepo === r.repo_id;
                const fitState = repoFitsSelected(r);
                const minGb = repoMinSizeGb(r);
                const ctxLabel = fmtContextLen(r.context_length);
                const details = repoDetailsMap[r.repo_id];
                const allFiles = details?.files ?? [];
                const filteredGgufs = filterGgufList(allFiles);
                const isLongDesc = (details?.description.length ?? 0) > 650;

                return (
                  <article
                    key={r.repo_id}
                    className={`repo-slice ${isSelected ? "repo-slice--active" : ""}`}
                  >
                    <button
                      type="button"
                      className="repo-slice__row"
                      aria-expanded={isSelected}
                      onClick={() => void onInspectRepo(r.repo_id)}
                    >
                      <span className="repo-slice__chevron" aria-hidden="true">
                        {isSelected ? <ChevronDown size={15} /> : <ChevronRight size={15} />}
                      </span>

                      <span className="repo-slice__identity">
                        <span className="repo-slice__title-line">
                          <span className="repo-slice__owner">{owner || "huggingface"}/</span>
                          <strong className="repo-slice__name">{name}</strong>
                        </span>

                        <span className="repo-slice__badges">
                          {r.param_size && <span className="pill pill--accent">{r.param_size}</span>}
                          {minGb !== null && (
                            <span
                              className="pill"
                              title={
                                r.est_q4_gb && r.est_q4_gb !== minGb
                                  ? `Smallest quant ~${minGb.toFixed(1)} GB · Q4 ~${r.est_q4_gb.toFixed(1)} GB`
                                  : `Estimated GGUF size ~${minGb.toFixed(1)} GB`
                              }
                            >
                              ~{minGb.toFixed(1)} GB+
                            </span>
                          )}
                          {fitState === true && (
                            <span className="pill pill--ok">Fits {selectedTargetLabel}</span>
                          )}
                          {fitState === false && (
                            <span className="pill pill--warn">Too large</span>
                          )}
                          {r.gguf_count > 0 && <span className="pill">{r.gguf_count} GGUFs</span>}
                          {ctxLabel && <span className="pill">{ctxLabel}</span>}
                          {r.license && <span className="pill">{r.license}</span>}
                          {r.capabilities.slice(0, 3).map((cap) => (
                            <span key={cap} className="pill pill--ok">
                              {cap}
                            </span>
                          ))}
                          {r.gated && (
                            <span className="pill pill--warn" title="Gated repo (HF_TOKEN required)">
                              <Lock size={10} aria-hidden="true" /> gated
                            </span>
                          )}
                        </span>
                      </span>

                      <span className="repo-slice__stats">
                        <span className="stat-chip" title="Downloads">
                          <Download size={12} aria-hidden="true" /> {fmtCompact(r.downloads)}
                        </span>
                        <span className="stat-chip" title="Likes">
                          <Heart size={12} aria-hidden="true" /> {fmtCompact(r.likes)}
                        </span>
                        {r.trending_score > 0 && (
                          <span className="stat-chip stat-chip--hot" title="Trending score">
                            <Flame size={12} aria-hidden="true" /> {r.trending_score.toFixed(0)}
                          </span>
                        )}
                        <span className="stat-chip" title={r.last_modified ?? ""}>
                          <Clock size={12} aria-hidden="true" /> {fmtRelativeDate(r.last_modified)}
                        </span>
                      </span>
                    </button>

                    {isSelected && (
                      <div className="repo-slice__drawer">
                        <div className="repo-drawer__bar">
                          <div className="repo-drawer__meta">
                            <a
                              href={`https://huggingface.co/${r.repo_id}`}
                              target="_blank"
                              rel="noreferrer noopener"
                              className="btn btn--sm"
                            >
                              <ExternalLink size={12} aria-hidden="true" /> Hugging Face Card
                            </a>
                            {details?.base_model && (
                              <span className="pill">Base: {details.base_model}</span>
                            )}
                            {(details?.architecture || r.architecture) && (
                              <span className="pill">
                                Arch: {details?.architecture || r.architecture}
                              </span>
                            )}
                            {fmtContextLen(details?.context_length ?? r.context_length) && (
                              <span className="pill">
                                {fmtContextLen(details?.context_length ?? r.context_length)}
                              </span>
                            )}
                            {details?.parameters_b && (
                              <span className="pill">{details.parameters_b}B params</span>
                            )}
                          </div>
                          <button
                            type="button"
                            className="btn btn--sm btn--ghost"
                            onClick={onCollapseRepo}
                            aria-label="Collapse model details"
                          >
                            <X size={14} aria-hidden="true" />
                          </button>
                        </div>

                        {loadingFiles && !details ? (
                          <p className="muted">
                            Loading description and GGUF files from {r.repo_id}...
                          </p>
                        ) : (
                          <>
                            <div className="repo-desc">
                              <div className="repo-desc__head">
                                <span className="repo-desc__label">
                                  <BookOpen size={13} aria-hidden="true" /> Model Description
                                </span>
                                {isLongDesc && (
                                  <button
                                    type="button"
                                    className="btn btn--sm btn--ghost"
                                    onClick={onToggleDescExpanded}
                                  >
                                    {descExpanded ? "Show less" : "Show more"}
                                  </button>
                                )}
                              </div>

                              {details?.description ? (
                                <div
                                  className={`repo-desc__body ${
                                    isLongDesc && !descExpanded ? "repo-desc__body--clamped" : ""
                                  }`}
                                >
                                  <ReactMarkdown
                                    remarkPlugins={[remarkGfm]}
                                    components={{
                                      a: ({ href, children }) => {
                                        const safe = safeExternalHref(href);
                                        return safe ? (
                                          <a
                                            href={safe}
                                            target="_blank"
                                            rel="noreferrer noopener"
                                          >
                                            {children}
                                          </a>
                                        ) : (
                                          <span>{children}</span>
                                        );
                                      }
                                    }}
                                  >
                                    {details.description}
                                  </ReactMarkdown>
                                  {details.description_truncated && (
                                    <p className="repo-desc__more muted">
                                      Excerpt truncated —{" "}
                                      <a
                                        href={`https://huggingface.co/${r.repo_id}`}
                                        target="_blank"
                                        rel="noreferrer noopener"
                                      >
                                        read full model card on Hugging Face
                                      </a>
                                      .
                                    </p>
                                  )}
                                </div>
                              ) : (
                                <p className="muted repo-desc__empty">
                                  No README description available on Hugging Face for this
                                  repository.
                                </p>
                              )}
                            </div>

                            <div className="gguf-section">
                              <div className="gguf-section__head">
                                <span className="gguf-section__label">
                                  GGUF Files ({filteredGgufs.length}
                                  {filteredGgufs.length !== allFiles.length
                                    ? ` of ${allFiles.length}`
                                    : ""}
                                  )
                                </span>
                                <div
                                  className="filter-pills"
                                  role="group"
                                  aria-label="Filter GGUFs by hardware fit"
                                >
                                  <button
                                    type="button"
                                    className={`btn btn--sm ${fitFilter === "all" ? "btn--accent" : ""}`}
                                    aria-pressed={fitFilter === "all"}
                                    onClick={() => onFitFilterChange("all")}
                                  >
                                    All ({allFiles.length})
                                  </button>
                                  {selectedBudgetGb > 0 && (
                                    <button
                                      type="button"
                                      className={`btn btn--sm ${fitFilter === "selected" ? "btn--accent" : ""}`}
                                      aria-pressed={fitFilter === "selected"}
                                      onClick={() => onFitFilterChange("selected")}
                                    >
                                      Fits {selectedTargetLabel}
                                    </button>
                                  )}
                                  {nodes.map((n) => (
                                    <button
                                      key={n.node_id}
                                      type="button"
                                      className={`btn btn--sm ${fitFilter === n.node_id ? "btn--accent" : ""}`}
                                      aria-pressed={fitFilter === n.node_id}
                                      onClick={() => onFitFilterChange(n.node_id)}
                                    >
                                      {n.display_name}
                                    </button>
                                  ))}
                                </div>
                              </div>

                              {filteredGgufs.length === 0 ? (
                                <p className="muted">
                                  No .gguf files fit the current hardware filter.
                                </p>
                              ) : (
                                <ul className="gguf-list">
                                  {filteredGgufs.map((f) => {
                                    const { stem, ext } = splitExtension(f.filename);
                                    const fitsTarget =
                                      selectedBudgetGb > 0 ? f.size_gb <= selectedBudgetGb : null;
                                    const baseName = pathBasename(f.filename);
                                    const pullKey = `${targetNode}:${f.filename}`;
                                    const isStarting = Boolean(startingPulls[pullKey]);
                                    const activeJob = allDownloads.find(
                                      (d) =>
                                        d.node_id === targetNode &&
                                        (d.filename === f.filename ||
                                          pathBasename(d.filename) === baseName) &&
                                        d.status === "downloading"
                                    );
                                    const isOnDisk = Boolean(
                                      onDiskByNode[targetNode]?.has(baseName.toLowerCase())
                                    );
                                    const engineModel = isOnDisk
                                      ? findEngineModel(targetNode, baseName)
                                      : null;
                                    const isLoaded = engineModel?.status === "loaded";
                                    const actionKey = engineModel
                                      ? `${targetNode}:${engineModel.id}:${isLoaded ? "unload" : "load"}`
                                      : null;
                                    const isActionBusy = Boolean(
                                      actionKey && busyAction === actionKey
                                    );

                                    let actionBtn: React.ReactNode;
                                    if (isStarting) {
                                      actionBtn = (
                                        <button
                                          type="button"
                                          className="btn btn--sm btn--accent"
                                          disabled
                                        >
                                          <Loader2 size={12} className="spin" aria-hidden="true" />{" "}
                                          Starting…
                                        </button>
                                      );
                                    } else if (activeJob) {
                                      actionBtn = (
                                        <button
                                          type="button"
                                          className="btn btn--sm btn--downloading"
                                          onClick={onOpenDownloads}
                                          title="View active download in Downloads dock"
                                        >
                                          <Loader2 size={12} className="spin" aria-hidden="true" />{" "}
                                          {activeJob.total_bytes > 0
                                            ? `${Math.round(activeJob.percent)}%`
                                            : "Downloading…"}
                                        </button>
                                      );
                                    } else if (isOnDisk && engineModel) {
                                      actionBtn = (
                                        <button
                                          type="button"
                                          className={`btn btn--sm ${isLoaded ? "" : "btn--accent"}`}
                                          disabled={isActionBusy}
                                          onClick={() =>
                                            void onModelAction(
                                              targetNode,
                                              engineModel.id,
                                              isLoaded ? "unload" : "load"
                                            )
                                          }
                                        >
                                          {isActionBusy ? (
                                            <>
                                              <Loader2 size={12} className="spin" aria-hidden="true" />{" "}
                                              {isLoaded ? "Unloading…" : "Loading…"}
                                            </>
                                          ) : isLoaded ? (
                                            <>
                                              <Square size={11} aria-hidden="true" /> Unload
                                            </>
                                          ) : (
                                            <>
                                              <Play size={11} aria-hidden="true" /> Load → {targetNode}
                                            </>
                                          )}
                                        </button>
                                      );
                                    } else if (isOnDisk) {
                                      const localFile = (
                                        inventory.find((inv) => inv.node_id === targetNode)?.files ??
                                        []
                                      ).find(
                                        (lf) =>
                                          pathBasename(lf.filename).toLowerCase() ===
                                          baseName.toLowerCase()
                                      );
                                      if (searchFormat === "strata" && localFile) {
                                        const isStrataSelected =
                                          selectedStrataPath === localFile.path;
                                        actionBtn = (
                                          <button
                                            type="button"
                                            className={`btn btn--sm ${isStrataSelected ? "btn--accent" : ""}`}
                                            onClick={() =>
                                              onSelectedStrataPathChange(
                                                isStrataSelected ? "" : localFile.path
                                              )
                                            }
                                          >
                                            <Play size={11} aria-hidden="true" />{" "}
                                            {isStrataSelected ? "Selected for Strata" : "Use in Strata"}
                                          </button>
                                        );
                                      } else {
                                        actionBtn = (
                                          <span
                                            className="pill pill--ok"
                                            title={`Already downloaded on ${targetNode}`}
                                          >
                                            <Check size={11} aria-hidden="true" /> On {targetNode}
                                          </span>
                                        );
                                      }
                                    } else {
                                      actionBtn = (
                                        <button
                                          type="button"
                                          className="btn btn--sm btn--accent"
                                          disabled={!targetNode}
                                          onClick={() =>
                                            void onPullGguf(
                                              r.repo_id,
                                              f.filename,
                                              targetNode,
                                              f.quant === "MLX" || searchFormat === "mlx"
                                                ? "mlx"
                                                : "gguf",
                                              f.shard_files,
                                              f.mmproj_filename
                                            )
                                          }
                                        >
                                          <Download size={12} aria-hidden="true" /> Pull →{" "}
                                          {targetNode}
                                        </button>
                                      );
                                    }

                                    const shardList =
                                      f.shards && f.shards.length > 0
                                        ? f.shards
                                        : (f.shard_files ?? []).map((sf) => ({
                                            filename: sf,
                                            size_gb: 0
                                          }));
                                    const shardKey = `${r.repo_id}:${f.filename}`;
                                    const shardsOpen = Boolean(expandedShards[shardKey]);

                                    return (
                                      <li key={f.filename} className="gguf-slice">
                                        <div className="gguf-slice__main">
                                          <span className="pill gguf-slice__quant">{f.quant}</span>
                                          {(f.shard_count ?? 1) > 1 && (
                                            <button
                                              type="button"
                                              className="shard-toggle"
                                              aria-expanded={shardsOpen}
                                              title="Show shard filenames and sizes"
                                              onClick={() => toggleShardList(shardKey)}
                                            >
                                              {shardsOpen ? (
                                                <ChevronDown size={11} aria-hidden="true" />
                                              ) : (
                                                <ChevronRight size={11} aria-hidden="true" />
                                              )}
                                              {f.shard_count} shards
                                            </button>
                                          )}
                                          <code className="filename-ellipsis" title={f.filename}>
                                            <span>{stem}</span>
                                            {ext}
                                          </code>
                                          {f.mmproj_filename && (
                                            <span
                                              className="cap-tag cap-tag--accent"
                                              title={`Auto-downloads companion vision projector: ${f.mmproj_filename}`}
                                            >
                                              + mmproj
                                              {f.mmproj_size_gb ? ` (${f.mmproj_size_gb.toFixed(2)} GB)` : ""}
                                            </span>
                                          )}
                                        </div>

                                        <div className="gguf-slice__right">
                                          <span className="pill gguf-slice__size">
                                            {f.size_gb.toFixed(2)} GB
                                          </span>
                                          <div className="gguf-slice__fits">
                                            {f.fits_nodes.map((nid) => {
                                              const isMultiGpu = (
                                                f.fits_multi_gpu_nodes ?? []
                                              ).includes(nid);
                                              return (
                                                <span
                                                  key={nid}
                                                  className={`pill ${
                                                    isMultiGpu ? "pill--accent" : "pill--ok"
                                                  }`}
                                                  title={
                                                    isMultiGpu
                                                      ? "Fits across combined multi-GPU VRAM on this node"
                                                      : "Fits on single GPU / unified memory"
                                                  }
                                                >
                                                  {nodeNameById[nid] ?? nid}
                                                  {isMultiGpu ? " (Multi-GPU)" : ""}
                                                </span>
                                              );
                                            })}
                                            {fitsTarget === false && (
                                              <span className="pill pill--warn">
                                                Exceeds {selectedTargetLabel}
                                              </span>
                                            )}
                                          </div>
                                          {actionBtn}
                                        </div>
                                        {shardsOpen && shardList.length > 0 && (
                                          <div className="shard-list" style={{ flexBasis: "100%" }}>
                                            {shardList.map((sh) => (
                                              <div key={sh.filename} className="shard-list__row">
                                                <code className="code-truncate" title={sh.filename}>
                                                  {truncateMiddle(pathBasename(sh.filename), 54)}
                                                </code>
                                                {sh.size_gb > 0 && (
                                                  <span className="shard-list__size">
                                                    {sh.size_gb.toFixed(2)} GB
                                                  </span>
                                                )}
                                              </div>
                                            ))}
                                            <div className="shard-list__total">
                                              <span>{f.shard_count} shards</span>
                                              <strong>{f.size_gb.toFixed(2)} GB total</strong>
                                            </div>
                                          </div>
                                        )}
                                      </li>
                                    );
                                  })}
                                </ul>
                              )}
                            </div>
                          </>
                        )}
                      </div>
                    )}
                  </article>
                );
              })}
            </div>
          )}
        </div>
      )}
    </section>
  );
}
