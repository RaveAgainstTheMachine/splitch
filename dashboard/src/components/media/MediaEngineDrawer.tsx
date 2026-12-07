import {
  Check,
  ChevronDown,
  ChevronRight,
  Download,
  ExternalLink,
  Loader2,
  Lock,
  Play,
  Search,
  Settings,
  Square
} from "lucide-react";
import type {
  DownloadJob,
  MediaBackendNode,
  MediaHfFile,
  MediaHfRepoResult,
  MediaKind,
  NodeJeverationStatus,
  NodeMediaEngineStatus
} from "../../types";
import {
  STARTER_MEDIA_BUNDLES,
  fileBasename,
  type StarterMediaBundle
} from "./mediaConstants";

export interface MediaEngineDrawerProps {
  hasAnyReadyEngine: boolean;
  healthyJevNodes: NodeJeverationStatus[];
  startingJevNodes: NodeJeverationStatus[];
  backends: MediaBackendNode[];
  setupNodeId: string;
  onSetupNodeChange: (nodeId: string) => void;
  engineStatus: NodeMediaEngineStatus | null;
  selectedStartModel: string;
  onSelectedStartModelChange: (model: string) => void;
  engineBusy: string | null;
  onInstallSd: () => void | Promise<void>;
  onStartSd: () => void | Promise<void>;
  onStopSd: () => void | Promise<void>;
  jevStatus: NodeJeverationStatus | null;
  jevBusy: string | null;
  onJeverationAction: (action: "install" | "pull-weights" | "start" | "stop") => void | Promise<void>;
  activeDownloads: DownloadJob[];
  onPullBundle: (bundle: StarterMediaBundle) => void | Promise<void>;
  hfQuery: string;
  onHfQueryChange: (q: string) => void;
  hfKind: MediaKind;
  onHfKindChange: (kind: MediaKind) => void;
  hfSearching: boolean;
  onSearchHfMedia: (qOverride?: string, kindOverride?: MediaKind) => void | Promise<void>;
  hfRepos: MediaHfRepoResult[];
  hfExpandedRepo: string | null;
  hfFilesMap: Record<string, MediaHfFile[]>;
  hfLoadingFiles: boolean;
  onToggleHfRepoFiles: (repoId: string) => void | Promise<void>;
  onPullMediaFile: (repoId: string, filename: string) => void | Promise<void>;
}

export function MediaEngineDrawer({
  hasAnyReadyEngine,
  healthyJevNodes,
  startingJevNodes,
  backends,
  setupNodeId,
  onSetupNodeChange,
  engineStatus,
  selectedStartModel,
  onSelectedStartModelChange,
  engineBusy,
  onInstallSd,
  onStartSd,
  onStopSd,
  jevStatus,
  jevBusy,
  onJeverationAction,
  activeDownloads,
  onPullBundle,
  hfQuery,
  onHfQueryChange,
  hfKind,
  onHfKindChange,
  hfSearching,
  onSearchHfMedia,
  hfRepos,
  hfExpandedRepo,
  hfFilesMap,
  hfLoadingFiles,
  onToggleHfRepoFiles,
  onPullMediaFile
}: MediaEngineDrawerProps) {
  return (
    <details
      className="chat-disclosure media-engine-manager"
      open={!hasAnyReadyEngine && startingJevNodes.length === 0}
    >
      <summary>
        <Settings size={13} aria-hidden="true" />
        <span>Engines &amp; Models</span>
        {healthyJevNodes.length > 0 ? (
          <span className="pill pill--ok">
            JEVERATION :{healthyJevNodes[0].port}
          </span>
        ) : startingJevNodes.length > 0 ? (
          <span className="pill pill--warn">LOADING PIPELINE…</span>
        ) : engineStatus?.media_healthy ? (
          <span className="pill pill--ok">
            {engineStatus.media_engine.toUpperCase()}
          </span>
        ) : engineStatus?.install_in_progress ? (
          <span className="pill pill--warn">INSTALLING…</span>
        ) : engineStatus?.sd_installed ? (
          <span className="pill pill--accent">STOPPED</span>
        ) : (
          <span className="pill">NOT INSTALLED</span>
        )}
      </summary>

      <div className="chat-disclosure__body">
        <div className="media-engine-row">
          <label className="inline-field">
            <span className="muted">Node</span>
            <select
              value={setupNodeId}
              onChange={(e) => onSetupNodeChange(e.target.value)}
            >
              {backends
                .filter((b) => b.online)
                .map((b) => (
                  <option key={b.node_id} value={b.node_id}>
                    {b.display_name} ({b.role.toUpperCase()})
                  </option>
                ))}
            </select>
          </label>

          {!engineStatus?.sd_installed ? (
            <button
              type="button"
              className="btn btn--sm btn--accent"
              disabled={
                !setupNodeId ||
                engineBusy === "install" ||
                Boolean(engineStatus?.install_in_progress)
              }
              onClick={() => void onInstallSd()}
            >
              <Download size={12} aria-hidden="true" />
              {engineStatus?.install_in_progress ? "Installing…" : "Install sd-server"}
            </button>
          ) : (
            <span className="pill pill--ok" title={engineStatus.sd_binary}>
              sd.cpp {engineStatus.sd_version || "installed"}
              {engineStatus.sd_backend ? ` (${engineStatus.sd_backend})` : ""}
            </span>
          )}

          {engineStatus?.sd_installed && (
            <>
              <label className="inline-field">
                <span className="muted">Model</span>
                <select
                  value={selectedStartModel}
                  onChange={(e) => onSelectedStartModelChange(e.target.value)}
                  disabled={engineStatus.local_media_models.length === 0}
                >
                  {engineStatus.local_media_models.length === 0 ? (
                    <option value="">No local checkpoints</option>
                  ) : (
                    engineStatus.local_media_models.map((m) => (
                      <option key={m.filename} value={m.filename}>
                        {m.filename} ({m.size_gb} GB)
                      </option>
                    ))
                  )}
                </select>
              </label>

              {engineStatus.sd_managed_running ? (
                <button
                  type="button"
                  className="btn btn--sm btn--danger"
                  disabled={engineBusy === "stop"}
                  onClick={() => void onStopSd()}
                >
                  <Square size={12} aria-hidden="true" /> Stop
                </button>
              ) : (
                <button
                  type="button"
                  className="btn btn--sm btn--accent"
                  disabled={!selectedStartModel || engineBusy === "start"}
                  onClick={() => void onStartSd()}
                >
                  <Play size={12} aria-hidden="true" />
                  {engineBusy === "start" ? "Starting…" : "Start"}
                </button>
              )}
            </>
          )}
        </div>

        {engineStatus?.install_in_progress && (
          <div className="download-row">
            <div className="meter__row">
              <span className="muted">{engineStatus.install_step}</span>
            </div>
            <progress aria-label="Installing stable-diffusion.cpp" />
          </div>
        )}

        {engineStatus?.sd_error && (
          <div role="alert" className="banner banner--error">
            {engineStatus.sd_error}
          </div>
        )}

        {jevStatus && (
          <div className="media-starter-card" style={{ marginTop: "0.5rem" }}>
            <div>
              <div className="row-actions" style={{ gap: "0.35rem", flexWrap: "wrap" }}>
                <span className="pill pill--accent">1-PASS</span>
                <strong>Jeveration (System One 512×512)</strong>
                <span className={`pill ${jevStatus.cuda_available ? "pill--ok" : "pill--warn"}`}>
                  {jevStatus.cuda_available ? "CUDA" : "No CUDA"}
                </span>
                <span className={`pill ${jevStatus.installed ? "pill--ok" : ""}`}>
                  {jevStatus.installed ? "Venv Ready" : "Not Installed"}
                </span>
                <span className={`pill ${jevStatus.weights_ready ? "pill--ok" : ""}`}>
                  {jevStatus.weights_ready ? "Weights Ready" : "6.5 GB Weights"}
                </span>
                {jevStatus.healthy ? (
                  <span className="pill pill--ok">Running :{jevStatus.port}</span>
                ) : jevStatus.running ? (
                  <span className="pill pill--warn">Loading pipeline…</span>
                ) : null}
              </div>
              <div className="muted" style={{ fontSize: "0.73rem", marginTop: "0.2rem" }}>
                Single-pass T2I, I2I (hed, depth, colorize, anime, ghibli, watercolor), &amp;
                Dense Predict (seg + depth + normals)
                {jevStatus.install_in_progress && jevStatus.install_step
                  ? ` · ${jevStatus.install_step}`
                  : ""}
                {jevStatus.running && !jevStatus.healthy
                  ? " · Loading model weights into VRAM…"
                  : ""}
                {jevStatus.error ? ` · ${jevStatus.error}` : ""}
              </div>
              {(jevStatus.install_in_progress || (jevStatus.running && !jevStatus.healthy)) && (
                <div className="download-row" style={{ marginTop: "0.35rem" }}>
                  <progress
                    aria-label={
                      jevStatus.install_in_progress
                        ? "Installing Jeveration"
                        : "Loading Jeveration pipeline"
                    }
                  />
                </div>
              )}
              {jevStatus.active_downloads.length > 0 && (
                <div className="downloads-box" style={{ marginTop: "0.35rem" }}>
                  {jevStatus.active_downloads.map((d) => (
                    <div key={d.id} className="download-row">
                      <div className="meter__row">
                        <code>{d.filename}</code>
                        <strong>
                          {d.percent}% ({(d.downloaded_bytes / 1024 ** 3).toFixed(2)} GB)
                          {(d.speed_bytes_per_sec ?? 0) > 0 &&
                            ` · ${((d.speed_bytes_per_sec ?? 0) / (1024 * 1024)).toFixed(1)} MB/s`}
                        </strong>
                      </div>
                      <progress max={100} value={d.percent} aria-label={`Downloading ${d.filename}`} />
                    </div>
                  ))}
                </div>
              )}
            </div>
            <div className="row-actions" style={{ gap: "0.35rem", flexShrink: 0 }}>
              {!jevStatus.installed && (
                <button
                  type="button"
                  className="btn btn--sm"
                  disabled={
                    !jevStatus.cuda_available ||
                    jevStatus.install_in_progress ||
                    jevBusy === "install"
                  }
                  onClick={() => void onJeverationAction("install")}
                >
                  {jevStatus.install_in_progress || jevBusy === "install"
                    ? "Installing…"
                    : "Install Engine"}
                </button>
              )}
              {!jevStatus.weights_ready && (
                <button
                  type="button"
                  className="btn btn--sm"
                  disabled={jevStatus.weights_downloading || jevBusy === "pull-weights"}
                  onClick={() => void onJeverationAction("pull-weights")}
                >
                  <Download size={12} aria-hidden="true" />{" "}
                  {jevStatus.weights_downloading ? "Pulling…" : "Pull Weights"}
                </button>
              )}
              {jevStatus.installed &&
                jevStatus.weights_ready &&
                (jevStatus.running ? (
                  <button
                    type="button"
                    className="btn btn--sm btn--danger"
                    disabled={jevBusy === "stop"}
                    onClick={() => void onJeverationAction("stop")}
                  >
                    <Square size={12} aria-hidden="true" /> Stop
                  </button>
                ) : (
                  <button
                    type="button"
                    className="btn btn--sm btn--accent"
                    disabled={jevBusy === "start"}
                    onClick={() => void onJeverationAction("start")}
                  >
                    <Play size={12} aria-hidden="true" />{" "}
                    {jevBusy === "start" ? "Starting…" : "Start"}
                  </button>
                ))}
            </div>
          </div>
        )}

        <div className="media-starter-row">
          <span className="muted" style={{ fontSize: "0.76rem" }}>
            Starter Bundles (Image &amp; Video — auto-wires VAE &amp; encoders)
          </span>
          <div className="media-starter-grid">
            {STARTER_MEDIA_BUNDLES.map((b) => {
              const localSet = new Set(
                (engineStatus?.local_media_models ?? []).map((f) => f.filename.toLowerCase())
              );
              const presentCount = b.files.filter((f) =>
                localSet.has(fileBasename(f.filename).toLowerCase())
              ).length;
              const allPresent = presentCount === b.files.length;
              const pulling = b.files.some((f) =>
                activeDownloads.some(
                  (d) =>
                    fileBasename(d.filename).toLowerCase() ===
                    fileBasename(f.filename).toLowerCase()
                )
              );
              return (
                <div key={b.id} className="media-starter-card">
                  <div>
                    <div className="row-actions" style={{ gap: "0.35rem" }}>
                      <span className={`pill ${b.kind === "video" ? "pill--accent" : ""}`}>
                        {b.kind.toUpperCase()}
                      </span>
                      <strong>{b.label}</strong>
                    </div>
                    <div className="muted" style={{ fontSize: "0.73rem" }}>
                      {b.hint}
                      {b.files.length > 1 && !allPresent
                        ? ` · ${presentCount}/${b.files.length} files`
                        : ""}
                    </div>
                  </div>
                  {allPresent ? (
                    <span className="pill pill--ok">
                      <Check size={11} aria-hidden="true" /> READY
                    </span>
                  ) : (
                    <button
                      type="button"
                      className="btn btn--sm"
                      disabled={!setupNodeId || pulling || engineBusy === `bundle:${b.id}`}
                      onClick={() => void onPullBundle(b)}
                    >
                      {pulling || engineBusy === `bundle:${b.id}` ? (
                        <>
                          <Loader2 size={12} className="spin" aria-hidden="true" /> Pulling…
                        </>
                      ) : (
                        <>
                          <Download size={12} aria-hidden="true" /> Pull
                          {b.files.length > 1 ? " Bundle" : ""}
                        </>
                      )}
                    </button>
                  )}
                </div>
              );
            })}
          </div>
        </div>

        <div className="media-hf-browser">
          <div className="media-hf-browser__head">
            <span className="muted" style={{ fontSize: "0.76rem" }}>
              Browse Hugging Face Image &amp; Video Models (.gguf / .safetensors)
            </span>
            <div className="row-actions" style={{ gap: "0.3rem" }}>
              {(
                [
                  { label: "Z-Image", q: "Z-Image-Turbo", k: "image" },
                  { label: "FLUX", q: "FLUX.1 gguf", k: "image" },
                  { label: "SDXL", q: "sdxl", k: "image" },
                  { label: "Wan 2.1", q: "Wan2.1 gguf", k: "video" },
                  { label: "LTX-Video", q: "LTX-Video", k: "video" }
                ] as const
              ).map((chip) => (
                <button
                  key={chip.label}
                  type="button"
                  className="btn btn--sm btn--ghost"
                  onClick={() => {
                    onHfQueryChange(chip.q);
                    onHfKindChange(chip.k);
                    void onSearchHfMedia(chip.q, chip.k);
                  }}
                >
                  {chip.label}
                </button>
              ))}
            </div>
          </div>

          <div className="media-hf-browser__bar">
            <div className="dialog-modes" role="group" aria-label="Hugging Face media kind">
              <button
                type="button"
                className={`btn btn--sm ${hfKind === "image" ? "btn--accent" : ""}`}
                aria-pressed={hfKind === "image"}
                onClick={() => onHfKindChange("image")}
              >
                Image
              </button>
              <button
                type="button"
                className={`btn btn--sm ${hfKind === "video" ? "btn--accent" : ""}`}
                aria-pressed={hfKind === "video"}
                onClick={() => onHfKindChange("video")}
              >
                Video
              </button>
            </div>
            <input
              type="search"
              value={hfQuery}
              onChange={(e) => onHfQueryChange(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter") {
                  e.preventDefault();
                  void onSearchHfMedia();
                }
              }}
              placeholder={
                hfKind === "video"
                  ? "Search Wan 2.1, LTX-Video, HunyuanVideo…"
                  : "Search FLUX, Z-Image, SDXL, Pony, Illustrious…"
              }
              aria-label="Search Hugging Face media models"
            />
            <button
              type="button"
              className="btn btn--sm btn--accent"
              disabled={hfSearching}
              onClick={() => void onSearchHfMedia()}
            >
              {hfSearching ? (
                <Loader2 size={12} className="spin" aria-hidden="true" />
              ) : (
                <Search size={12} aria-hidden="true" />
              )}{" "}
              {hfSearching ? "Searching…" : "Search HF"}
            </button>
          </div>

          {hfRepos.length > 0 && (
            <div className="media-hf-results">
              {hfRepos.map((repo) => {
                const expanded = hfExpandedRepo === repo.repo_id;
                const files = hfFilesMap[repo.repo_id] ?? [];
                return (
                  <div key={repo.repo_id} className="media-hf-repo">
                    <button
                      type="button"
                      className="media-hf-repo__row"
                      aria-expanded={expanded}
                      onClick={() => void onToggleHfRepoFiles(repo.repo_id)}
                    >
                      <span className="row-actions" style={{ gap: "0.35rem", minWidth: 0 }}>
                        {expanded ? (
                          <ChevronDown size={13} aria-hidden="true" />
                        ) : (
                          <ChevronRight size={13} aria-hidden="true" />
                        )}
                        <code style={{ overflow: "hidden", textOverflow: "ellipsis" }}>
                          {repo.repo_id}
                        </code>
                        {repo.gated && (
                          <span className="pill pill--warn" title="Gated repo (HF_TOKEN required)">
                            <Lock size={10} aria-hidden="true" /> gated
                          </span>
                        )}
                      </span>
                      <span className="muted" style={{ fontSize: "0.73rem", whiteSpace: "nowrap" }}>
                        {repo.file_count} files · {repo.downloads.toLocaleString()} dl
                      </span>
                    </button>

                    {expanded && (
                      <div className="media-hf-repo__files">
                        <div className="row-actions" style={{ justifyContent: "space-between" }}>
                          <span className="muted" style={{ fontSize: "0.72rem" }}>
                            Select a .gguf or .safetensors file to pull to {setupNodeId || "node"}
                          </span>
                          <a
                            href={`https://huggingface.co/${repo.repo_id}`}
                            target="_blank"
                            rel="noreferrer noopener"
                            className="btn btn--sm btn--ghost"
                          >
                            <ExternalLink size={11} aria-hidden="true" /> HF Card
                          </a>
                        </div>
                        {hfLoadingFiles && files.length === 0 ? (
                          <span className="muted" style={{ fontSize: "0.75rem" }}>
                            Loading files…
                          </span>
                        ) : (
                          files.slice(0, 20).map((f) => {
                            const base = fileBasename(f.filename);
                            const onDisk = Boolean(
                              engineStatus?.local_media_models.some(
                                (m) => m.filename.toLowerCase() === base.toLowerCase()
                              )
                            );
                            const job = activeDownloads.find(
                              (d) => fileBasename(d.filename).toLowerCase() === base.toLowerCase()
                            );
                            return (
                              <div key={f.filename} className="media-hf-file-row">
                                <span className="media-hf-file-row__name" title={f.filename}>
                                  <span className="pill">{f.format.toUpperCase()}</span>
                                  <code>{f.filename}</code>
                                </span>
                                <span className="row-actions" style={{ flexShrink: 0 }}>
                                  {f.size_gb > 0 && (
                                    <span className="muted" style={{ fontSize: "0.73rem" }}>
                                      {f.size_gb.toFixed(2)} GB
                                    </span>
                                  )}
                                  {onDisk ? (
                                    <span className="pill pill--ok">
                                      <Check size={10} aria-hidden="true" /> On disk
                                    </span>
                                  ) : job ? (
                                    <span className="pill pill--accent">
                                      <Loader2 size={10} className="spin" aria-hidden="true" />{" "}
                                      {Math.round(job.percent)}%
                                    </span>
                                  ) : (
                                    <button
                                      type="button"
                                      className="btn btn--sm btn--accent"
                                      disabled={!setupNodeId || engineBusy === `pull:${f.filename}`}
                                      onClick={() =>
                                        void onPullMediaFile(repo.repo_id, f.filename)
                                      }
                                    >
                                      <Download size={11} aria-hidden="true" /> Pull →{" "}
                                      {setupNodeId}
                                    </button>
                                  )}
                                </span>
                              </div>
                            );
                          })
                        )}
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          )}
        </div>

        {activeDownloads.length > 0 && (
          <div className="downloads-box">
            {activeDownloads.map((d) => (
              <div key={d.id} className="download-row">
                <div className="meter__row">
                  <span>
                    <span className="node-tag">{d.node_id}</span> <code>{d.filename}</code>
                  </span>
                  <strong>
                    {d.percent}% ({(d.downloaded_bytes / 1024 ** 3).toFixed(2)} GB)
                    {(d.speed_bytes_per_sec ?? 0) > 0 &&
                      ((d.speed_bytes_per_sec ?? 0) >= 1024 * 1024
                        ? ` · ${((d.speed_bytes_per_sec ?? 0) / (1024 * 1024)).toFixed(1)} MB/s`
                        : ` · ${Math.round((d.speed_bytes_per_sec ?? 0) / 1024)} KB/s`)}
                    {d.protocol ? ` · ${d.protocol.toUpperCase()}` : ""}
                  </strong>
                </div>
                <progress
                  max={100}
                  value={d.percent}
                  aria-label={`Download progress for ${d.filename}`}
                />
              </div>
            ))}
          </div>
        )}
      </div>
    </details>
  );
}
