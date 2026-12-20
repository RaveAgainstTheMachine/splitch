import { Check, ChevronDown, ChevronUp, Download, Loader2, Play, Square, Tag } from "lucide-react";
import type { DownloadJob } from "../../types";
import { pathBasename } from "../../utils/paths";
import type { EngineModel } from "./modelFormatters";

export interface DownloadsDockProps {
  visibleDownloads: DownloadJob[];
  downloadsOpen: boolean;
  onToggleOpen: () => void;
  activeDownloads: DownloadJob[];
  finishedDownloadCount: number;
  onClearFinished: () => void;
  findEngineModel: (nodeId: string, filename: string) => EngineModel | null;
  busyAction: string | null;
  onAssignAliases: (nodeId: string, modelId: string) => void;
  onModelAction: (nodeId: string, model: string, action: "load" | "unload") => Promise<void>;
}

export function DownloadsDock({
  visibleDownloads,
  downloadsOpen,
  onToggleOpen,
  activeDownloads,
  finishedDownloadCount,
  onClearFinished,
  findEngineModel,
  busyAction,
  onAssignAliases,
  onModelAction
}: DownloadsDockProps) {
  if (visibleDownloads.length === 0) return null;

  const totalSpeed = activeDownloads.reduce((sum, d) => sum + (d.speed_bytes_per_sec ?? 0), 0);
  const speedText =
    totalSpeed <= 0
      ? ""
      : totalSpeed >= 1024 * 1024
        ? ` · ${(totalSpeed / (1024 * 1024)).toFixed(1)} MB/s`
        : ` · ${Math.round(totalSpeed / 1024)} KB/s`;

  return (
    <aside
      className={`downloads-dock ${downloadsOpen ? "downloads-dock--open" : "downloads-dock--collapsed"}`}
      aria-label="Model downloads"
    >
      <div className="downloads-dock__header">
        <button
          type="button"
          className="downloads-dock__toggle"
          aria-expanded={downloadsOpen}
          onClick={onToggleOpen}
        >
          {activeDownloads.length > 0 ? (
            <Loader2 size={14} className="spin" aria-hidden="true" />
          ) : (
            <Download size={14} aria-hidden="true" />
          )}
          <span className="downloads-dock__title">
            {activeDownloads.length > 0
              ? `Downloading ${activeDownloads.length} model${activeDownloads.length > 1 ? "s" : ""}`
              : `Downloads (${visibleDownloads.length})`}
          </span>
          {activeDownloads.length > 0 && !downloadsOpen && (
            <span className="pill pill--accent">
              {Math.round(
                activeDownloads.reduce((sum, d) => sum + d.percent, 0) / activeDownloads.length
              )}
              %{speedText}
            </span>
          )}
          {downloadsOpen ? (
            <ChevronDown size={14} aria-hidden="true" />
          ) : (
            <ChevronUp size={14} aria-hidden="true" />
          )}
        </button>
        {finishedDownloadCount > 0 && downloadsOpen && (
          <button
            type="button"
            className="btn btn--sm btn--ghost"
            onClick={onClearFinished}
          >
            Clear done
          </button>
        )}
      </div>

      {downloadsOpen && (
        <div className="downloads-dock__list">
          {visibleDownloads.map((d) => {
            const isRunning = d.status === "downloading";
            const isIndeterminate = isRunning && (d.total_bytes <= 0 || d.downloaded_bytes === 0);
            const engineModel =
              d.status === "completed" ? findEngineModel(d.node_id, d.filename) : null;
            const isLoaded = engineModel?.status === "loaded";
            const isBusy =
              engineModel != null &&
              busyAction === `${d.node_id}:${engineModel.id}:${isLoaded ? "unload" : "load"}`;

            return (
              <div key={d.id} className="downloads-dock__row">
                <div className="downloads-dock__row-top">
                  <span className="downloads-dock__file" title={d.filename}>
                    <span className="node-tag">{d.node_id}</span>
                    <code>{pathBasename(d.filename)}</code>
                  </span>
                  <span className="downloads-dock__status">
                    {isRunning ? (
                      d.downloaded_bytes === 0 ? (
                        <span className="muted">
                          {d.total_bytes > 0
                            ? `Starting… (${(d.total_bytes / 1024 ** 3).toFixed(2)} GB)`
                            : "Starting…"}
                          {d.protocol && ` · ${d.protocol.toUpperCase()}`}
                        </span>
                      ) : d.total_bytes > 0 ? (
                        <>
                          <strong>{d.percent.toFixed(1)}%</strong>{" "}
                          <span className="muted">
                            ({(d.downloaded_bytes / 1024 ** 3).toFixed(2)} /{" "}
                            {(d.total_bytes / 1024 ** 3).toFixed(2)} GB)
                            {(d.speed_bytes_per_sec ?? 0) > 0 && (
                              <>
                                {" · "}
                                {(d.speed_bytes_per_sec ?? 0) >= 1024 * 1024
                                  ? `${((d.speed_bytes_per_sec ?? 0) / (1024 * 1024)).toFixed(1)} MB/s`
                                  : `${Math.round((d.speed_bytes_per_sec ?? 0) / 1024)} KB/s`}
                              </>
                            )}
                            {d.protocol && ` · ${d.protocol.toUpperCase()}`}
                          </span>
                        </>
                      ) : (
                        <span className="muted">Starting…</span>
                      )
                    ) : d.status === "completed" ? (
                      <span className="pill pill--ok">
                        <Check size={10} aria-hidden="true" /> Ready
                      </span>
                    ) : (
                      <span className="pill pill--warn">Failed</span>
                    )}
                  </span>
                </div>

                <div
                  className="downloads-dock__progress-track"
                  role="progressbar"
                  aria-valuemin={0}
                  aria-valuemax={100}
                  aria-valuenow={isIndeterminate ? undefined : Math.round(d.percent)}
                  aria-label={`Download progress for ${d.filename}`}
                >
                  <div
                    className={`downloads-dock__progress-fill ${
                      isIndeterminate ? "downloads-dock__progress-fill--indeterminate" : ""
                    }`}
                    style={
                      isIndeterminate
                        ? undefined
                        : {
                            transform: `scaleX(${Math.max(0, Math.min(1, d.percent / 100))})`
                          }
                    }
                  />
                </div>

                {d.error && <small className="text-err">{d.error}</small>}

                {d.status === "completed" && engineModel && (
                  <div className="downloads-dock__actions">
                    <button
                      type="button"
                      className="btn btn--sm"
                      onClick={() => onAssignAliases(d.node_id, engineModel.id)}
                    >
                      <Tag size={11} aria-hidden="true" /> Update Aliases…
                    </button>
                    <button
                      type="button"
                      className={`btn btn--sm ${isLoaded ? "" : "btn--accent"}`}
                      disabled={isBusy}
                      onClick={() =>
                        void onModelAction(
                          d.node_id,
                          engineModel.id,
                          isLoaded ? "unload" : "load"
                        )
                      }
                    >
                      {isBusy ? (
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
                          <Play size={11} aria-hidden="true" /> Load on {d.node_id}
                        </>
                      )}
                    </button>
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}
    </aside>
  );
}
