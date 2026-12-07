import type { RefObject } from "react";
import { Download, Image as ImageIcon, Maximize2, RotateCcw, Trash2, X } from "lucide-react";
import type { MediaJob, MediaKind } from "../../types";
import { fmtDuration } from "./mediaConstants";

export interface MediaGalleryPaneProps {
  galleryJobs: MediaJob[];
  galleryFilter: "all" | MediaKind;
  onGalleryFilterChange: (filter: "all" | MediaKind) => void;
  onOpenViewer: (job: MediaJob) => void;
  onReuseParams: (job: MediaJob) => void;
  onRequestDeleteJob: (job: MediaJob) => void;
  viewerDialogRef: RefObject<HTMLDialogElement | null>;
  viewerTitleId: string;
  viewingJob: MediaJob | null;
}

export function MediaGalleryPane({
  galleryJobs,
  galleryFilter,
  onGalleryFilterChange,
  onOpenViewer,
  onReuseParams,
  onRequestDeleteJob,
  viewerDialogRef,
  viewerTitleId,
  viewingJob
}: MediaGalleryPaneProps) {
  return (
    <>
      <section className="panel" aria-label="Gallery">
        <div className="panel-head">
          <h2>
            <ImageIcon size={14} aria-hidden="true" /> Gallery ({galleryJobs.length})
          </h2>
          <div className="dialog-modes" role="group" aria-label="Filter gallery by media type">
            {(["all", "image", "video"] as const).map((f) => (
              <button
                key={f}
                type="button"
                className={`btn btn--sm ${galleryFilter === f ? "btn--accent" : ""}`}
                aria-pressed={galleryFilter === f}
                onClick={() => onGalleryFilterChange(f)}
              >
                {f === "all" ? "All" : f === "image" ? "Images" : "Videos"}
              </button>
            ))}
          </div>
        </div>

        {galleryJobs.length === 0 ? (
          <p className="muted">No items.</p>
        ) : (
          <div className="media-gallery-grid">
            {galleryJobs.map((j) => {
              const isVideo =
                j.kind === "video" ||
                Boolean(j.mime_type?.startsWith("video/")) ||
                Boolean(j.filename?.endsWith(".mp4") || j.filename?.endsWith(".webm"));
              return (
                <article key={j.id} className="media-card">
                  <div className="media-card__stage">
                    {j.status === "error" ? (
                      <div className="media-card__error">
                        <span className="pill pill--err">FAILED</span>
                        <p className="text-err">{j.error || "Generation failed"}</p>
                      </div>
                    ) : j.extra_outputs && j.extra_outputs.length > 0 ? (
                      <div
                        style={{
                          display: "grid",
                          gridTemplateColumns: "repeat(3, minmax(0, 1fr))",
                          gap: "0.25rem",
                          width: "100%"
                        }}
                      >
                        {j.extra_outputs.map((art) => (
                          <div key={art.filename} style={{ textAlign: "center" }}>
                            <img
                              src={art.file_url}
                              alt={`${art.label}: ${j.prompt}`}
                              width={j.width}
                              height={j.height}
                              loading="lazy"
                              className="media-card__media"
                            />
                            <span className="muted" style={{ fontSize: "0.68rem" }}>
                              {art.label}
                            </span>
                          </div>
                        ))}
                      </div>
                    ) : j.file_url ? (
                      isVideo ? (
                        <video
                          controls
                          playsInline
                          preload="metadata"
                          width={j.width}
                          height={j.height}
                          {...({ loading: "lazy" } as Record<string, string>)}
                          src={j.file_url}
                          className="media-card__media"
                        />
                      ) : (
                        <button
                          type="button"
                          className="media-card__img-btn"
                          aria-label={`View generated image: ${j.prompt.slice(0, 60)}`}
                          onClick={() => onOpenViewer(j)}
                        >
                          <img
                            src={j.file_url}
                            alt={j.prompt}
                            width={j.width}
                            height={j.height}
                            loading="lazy"
                            className="media-card__media"
                          />
                        </button>
                      )
                    ) : null}
                  </div>

                  <div className="media-card__body">
                    <div className="media-card__meta">
                      <span className="pill">{j.kind.toUpperCase()}</span>
                      <span className="pill">
                        {j.width}×{j.height}
                      </span>
                      {j.node_id && <span className="node-tag">{j.node_id}</span>}
                      {j.duration_ms !== null && (
                        <span className="muted">{fmtDuration(j.duration_ms)}</span>
                      )}
                    </div>
                    <p className="media-card__prompt" title={j.prompt}>
                      {j.prompt}
                    </p>
                    <div className="media-card__actions">
                      {j.file_url && (
                        <>
                          <button
                            type="button"
                            className="btn btn--sm btn--ghost"
                            aria-label="Inspect full resolution"
                            onClick={() => onOpenViewer(j)}
                          >
                            <Maximize2 size={12} aria-hidden="true" />
                          </button>
                          <a
                            href={j.file_url}
                            download={j.filename ?? `${j.id}.png`}
                            className="btn btn--sm btn--ghost"
                            aria-label="Download generated media"
                          >
                            <Download size={12} aria-hidden="true" />
                          </a>
                        </>
                      )}
                      <button
                        type="button"
                        className="btn btn--sm btn--ghost"
                        title="Reuse prompt & settings"
                        aria-label="Reuse prompt and settings"
                        onClick={() => onReuseParams(j)}
                      >
                        <RotateCcw size={12} aria-hidden="true" />
                      </button>
                      <button
                        type="button"
                        className="btn btn--sm btn--ghost btn--danger"
                        aria-label="Delete media item"
                        onClick={() => onRequestDeleteJob(j)}
                      >
                        <Trash2 size={12} aria-hidden="true" />
                      </button>
                    </div>
                  </div>
                </article>
              );
            })}
          </div>
        )}
      </section>

      <dialog
        ref={viewerDialogRef}
        aria-labelledby={viewerTitleId}
        className="media-viewer-dialog"
        {...({ closedby: "any" } as Record<string, string>)}
      >
        {viewingJob && (
          <>
            <div className="panel-head">
              <h2 id={viewerTitleId}>
                {viewingJob.kind === "video" ? "Video" : "Image"} —{" "}
                {viewingJob.width}×{viewingJob.height}
              </h2>
              <button
                type="button"
                className="btn btn--sm btn--ghost"
                aria-label="Close viewer"
                onClick={() => viewerDialogRef.current?.close()}
              >
                <X size={14} aria-hidden="true" />
              </button>
            </div>
            {viewingJob.file_url && (
              <div className="media-viewer__stage">
                {viewingJob.kind === "video" || viewingJob.mime_type?.startsWith("video/") ? (
                  <video
                    controls
                    playsInline
                    preload="metadata"
                    width={viewingJob.width}
                    height={viewingJob.height}
                    src={viewingJob.file_url}
                    className="media-viewer__media"
                  />
                ) : (
                  <img
                    src={viewingJob.file_url}
                    alt={viewingJob.prompt}
                    width={viewingJob.width}
                    height={viewingJob.height}
                    className="media-viewer__media"
                  />
                )}
              </div>
            )}
            <p className="muted" style={{ margin: 0 }}>
              <strong>Prompt:</strong> {viewingJob.prompt}
            </p>
            <div className="row-actions">
              <span className="pill">{viewingJob.media_engine}</span>
              {viewingJob.model && <span className="pill">{viewingJob.model}</span>}
              {viewingJob.seed !== null && <span className="pill">seed {viewingJob.seed}</span>}
              <span className="pill">{viewingJob.steps} steps</span>
              <span className="pill">CFG {viewingJob.cfg_scale}</span>
              {viewingJob.file_url && (
                <a
                  href={viewingJob.file_url}
                  download={viewingJob.filename ?? `${viewingJob.id}.png`}
                  className="btn btn--sm btn--accent"
                  style={{ marginInlineStart: "auto" }}
                >
                  <Download size={12} aria-hidden="true" /> Download
                </a>
              )}
            </div>
          </>
        )}
      </dialog>
    </>
  );
}
