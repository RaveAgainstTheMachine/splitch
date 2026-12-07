import { useCallback, useEffect, useId, useMemo, useRef, useState } from "react";
import { Dices, Film, Image as ImageIcon, RefreshCw, Sparkles, Upload, X } from "lucide-react";
import type { ConfirmState } from "./ConfirmDialog";
import { MediaEngineDrawer } from "./media/MediaEngineDrawer";
import { MediaGalleryPane } from "./media/MediaGalleryPane";
import {
  IMAGE_PRESETS,
  VIDEO_PRESETS,
  fileBasename,
  type StarterMediaBundle
} from "./media/mediaConstants";
import { useDialogLightDismiss } from "../utils/dialog";
import type {
  JeverationTask,
  MediaBackendNode,
  MediaHfFile,
  MediaHfRepoResult,
  MediaJob,
  MediaKind,
  NodeJeverationStatus,
  NodeMediaEngineStatus
} from "../types";

interface Props {
  onError: (msg: string | null) => void;
  onConfirm: (cfg: ConfirmState) => void;
}

export function MediaTab({ onError, onConfirm }: Props) {
  const [backends, setBackends] = useState<MediaBackendNode[]>([]);
  const [jobs, setJobs] = useState<MediaJob[]>([]);
  const [loading, setLoading] = useState(false);
  const [submitting, setSubmitting] = useState(false);

  const [setupNodeId, setSetupNodeId] = useState("");
  const [engineStatus, setEngineStatus] = useState<NodeMediaEngineStatus | null>(null);
  const [selectedStartModel, setSelectedStartModel] = useState("");
  const [engineBusy, setEngineBusy] = useState<string | null>(null);
  const [jevStatuses, setJevStatuses] = useState<NodeJeverationStatus[]>([]);
  const [jevStatus, setJevStatus] = useState<NodeJeverationStatus | null>(null);
  const [jevBusy, setJevBusy] = useState<string | null>(null);
  const [useJeveration, setUseJeveration] = useState(false);
  const [jevTask, setJevTask] = useState<JeverationTask>("t2i");
  const [jevFromPhoto, setJevFromPhoto] = useState(false);

  const [hfQuery, setHfQuery] = useState("");
  const [hfKind, setHfKind] = useState<MediaKind>("image");
  const [hfSearching, setHfSearching] = useState(false);
  const [hfRepos, setHfRepos] = useState<MediaHfRepoResult[]>([]);
  const [hfExpandedRepo, setHfExpandedRepo] = useState<string | null>(null);
  const [hfFilesMap, setHfFilesMap] = useState<Record<string, MediaHfFile[]>>({});
  const [hfLoadingFiles, setHfLoadingFiles] = useState(false);

  const [kind, setKind] = useState<MediaKind>("image");
  const [nodeId, setNodeId] = useState("auto");
  const [model, setModel] = useState("");
  const [prompt, setPrompt] = useState("");
  const [negativePrompt, setNegativePrompt] = useState("");
  const [width, setWidth] = useState(1024);
  const [height, setHeight] = useState(1024);
  const [steps, setSteps] = useState(20);
  const [cfgScale, setCfgScale] = useState(7.0);
  const [seedText, setSeedText] = useState("");
  const [frames, setFrames] = useState(16);
  const [fps, setFps] = useState(8);
  const [strength, setStrength] = useState(0.7);
  const [initImage, setInitImage] = useState<string | null>(null);
  const [evictLlmVram, setEvictLlmVram] = useState(true);
  const [workflowJson, setWorkflowJson] = useState("");

  const [galleryFilter, setGalleryFilter] = useState<"all" | MediaKind>("all");
  const [viewingJob, setViewingJob] = useState<MediaJob | null>(null);
  const viewerDialogRef = useRef<HTMLDialogElement | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  useDialogLightDismiss(viewerDialogRef);

  const viewerTitleId = useId();
  const studioHeadingId = useId();

  const refreshEngineStatus = useCallback(async (targetNode: string) => {
    if (!targetNode) return;
    try {
      const [res, jRes] = await Promise.all([
        fetch(`/api/media/nodes/${encodeURIComponent(targetNode)}/engine`),
        fetch("/api/media/jeveration/status")
      ]);
      if (res.ok) {
        const st = (await res.json()) as NodeMediaEngineStatus;
        setEngineStatus(st);
        setSelectedStartModel((prev) => {
          if (prev && st.local_media_models.some((m) => m.filename === prev)) return prev;
          if (st.sd_running_model) return st.sd_running_model;
          const preferred =
            st.local_media_models.find((m) => m.filename.endsWith(".safetensors")) ??
            st.local_media_models[0];
          return preferred ? preferred.filename : "";
        });
      }
      if (jRes.ok) {
        const list = (await jRes.json()) as NodeJeverationStatus[];
        setJevStatuses(list);
        const match = list.find((item) => item.node_id === targetNode) ?? null;
        setJevStatus(match);
      }
    } catch {
      // ignore transient poll errors
    }
  }, []);

  const refresh = useCallback(async () => {
    try {
      const [bRes, jRes, jevRes] = await Promise.all([
        fetch("/api/media/backends"),
        fetch("/api/media/jobs"),
        fetch("/api/media/jeveration/status")
      ]);
      let nextBackends: MediaBackendNode[] = [];
      if (bRes.ok) {
        const list = (await bRes.json()) as MediaBackendNode[];
        nextBackends = list;
        setBackends(list);
        setSetupNodeId((prev) => {
          if (prev && list.some((b) => b.node_id === prev && b.online)) return prev;
          const onlineGpu = list.find((b) => b.online && b.role === "gpu");
          const anyOnline = list.find((b) => b.online);
          return onlineGpu?.node_id ?? anyOnline?.node_id ?? "";
        });
      }
      if (jRes.ok) {
        setJobs((await jRes.json()) as MediaJob[]);
      }
      if (jevRes.ok) {
        const jList = (await jevRes.json()) as NodeJeverationStatus[];
        setJevStatuses(jList);
        if (nextBackends.every((b) => !b.media_healthy) && jList.some((j) => j.healthy)) {
          setUseJeveration(true);
        }
      }
    } catch (err) {
      onError(err instanceof Error ? err.message : "Failed to load media state");
    }
  }, [onError]);

  useEffect(() => {
    setLoading(true);
    void refresh().finally(() => setLoading(false));
  }, [refresh]);

  useEffect(() => {
    if (setupNodeId) {
      void refreshEngineStatus(setupNodeId);
    }
  }, [setupNodeId, refreshEngineStatus]);

  const activeJobs = useMemo(
    () =>
      jobs.filter(
        (j) => j.status === "queued" || j.status === "evicting_vram" || j.status === "running"
      ),
    [jobs]
  );

  const hasActiveEngineWork = Boolean(
    engineStatus?.install_in_progress ||
      engineStatus?.active_downloads.some((d) => d.status === "downloading") ||
      jevStatus?.install_in_progress ||
      jevStatus?.weights_downloading ||
      jevStatus?.active_downloads.some((d) => d.status === "downloading") ||
      (jevStatus?.running && !jevStatus?.healthy) ||
      jevStatuses.some((j) => j.running && !j.healthy)
  );

  useEffect(() => {
    if (activeJobs.length === 0 && !hasActiveEngineWork) return;
    const id = window.setInterval(() => {
      void refresh();
      if (setupNodeId) void refreshEngineStatus(setupNodeId);
    }, 1500);
    return () => window.clearInterval(id);
  }, [activeJobs.length, hasActiveEngineWork, refresh, refreshEngineStatus, setupNodeId]);

  const healthyBackends = useMemo(
    () => backends.filter((b) => b.online && b.media_healthy),
    [backends]
  );

  const healthyJevNodes = useMemo(
    () => jevStatuses.filter((j) => j.healthy),
    [jevStatuses]
  );

  const startingJevNodes = useMemo(
    () => jevStatuses.filter((j) => j.running && !j.healthy),
    [jevStatuses]
  );

  const hasAnyReadyEngine = healthyBackends.length > 0 || healthyJevNodes.length > 0;
  const isJeverationMode = kind === "image" && useJeveration;

  const availableModels = useMemo(() => {
    const selected =
      nodeId === "auto"
        ? healthyBackends
        : healthyBackends.filter((b) => b.node_id === nodeId);
    const out: string[] = [];
    for (const b of selected) {
      for (const m of b.media_models) {
        if (!out.includes(m)) out.push(m);
      }
    }
    return out;
  }, [healthyBackends, nodeId]);

  const handleInstallSd = async () => {
    if (!setupNodeId) return;
    setEngineBusy("install");
    onError(null);
    try {
      const res = await fetch(`/api/media/nodes/${encodeURIComponent(setupNodeId)}/install`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ backend: "auto", force: false })
      });
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        throw new Error(body.detail || `HTTP ${res.status}`);
      }
      setEngineStatus((await res.json()) as NodeMediaEngineStatus);
    } catch (err) {
      onError(err instanceof Error ? err.message : "Failed to install sd-server");
    } finally {
      setEngineBusy(null);
    }
  };

  const handlePullMediaFile = async (repoId: string, filename: string) => {
    if (!setupNodeId) return;
    setEngineBusy(`pull:${filename}`);
    onError(null);
    try {
      const res = await fetch(`/api/media/nodes/${encodeURIComponent(setupNodeId)}/pull`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ node_id: setupNodeId, repo_id: repoId, filename })
      });
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        throw new Error(body.detail || `HTTP ${res.status}`);
      }
      await refreshEngineStatus(setupNodeId);
    } catch (err) {
      onError(err instanceof Error ? err.message : "Model pull failed");
    } finally {
      setEngineBusy(null);
    }
  };

  const handlePullBundle = async (bundle: StarterMediaBundle) => {
    if (!setupNodeId) return;
    setEngineBusy(`bundle:${bundle.id}`);
    onError(null);
    try {
      const present = new Set(
        (engineStatus?.local_media_models ?? []).map((f) => f.filename.toLowerCase())
      );
      const pulling = new Set(
        (engineStatus?.active_downloads ?? [])
          .filter((d) => d.status === "downloading")
          .map((d) => fileBasename(d.filename).toLowerCase())
      );
      for (const file of bundle.files) {
        const base = fileBasename(file.filename).toLowerCase();
        if (present.has(base) || pulling.has(base)) continue;
        const res = await fetch(`/api/media/nodes/${encodeURIComponent(setupNodeId)}/pull`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            node_id: setupNodeId,
            repo_id: file.repo_id,
            filename: file.filename
          })
        });
        if (!res.ok) {
          const body = await res.json().catch(() => ({}));
          throw new Error(body.detail || `HTTP ${res.status}`);
        }
      }
      await refreshEngineStatus(setupNodeId);
    } catch (err) {
      onError(err instanceof Error ? err.message : "Bundle pull failed");
    } finally {
      setEngineBusy(null);
    }
  };

  const searchHfMedia = async (qOverride?: string, kindOverride?: MediaKind) => {
    const q = qOverride ?? hfQuery;
    const k = kindOverride ?? hfKind;
    setHfSearching(true);
    setHfExpandedRepo(null);
    onError(null);
    try {
      const res = await fetch(
        `/api/media/hf/search?q=${encodeURIComponent(q)}&kind=${encodeURIComponent(k)}&limit=14`
      );
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        throw new Error(body.detail || `HTTP ${res.status}`);
      }
      setHfRepos((await res.json()) as MediaHfRepoResult[]);
    } catch (err) {
      onError(err instanceof Error ? err.message : "Hugging Face media search failed");
    } finally {
      setHfSearching(false);
    }
  };

  const toggleHfRepoFiles = async (repoId: string) => {
    if (hfExpandedRepo === repoId) {
      setHfExpandedRepo(null);
      return;
    }
    setHfExpandedRepo(repoId);
    if (hfFilesMap[repoId]) return;
    setHfLoadingFiles(true);
    try {
      const res = await fetch(`/api/media/hf/files?repo_id=${encodeURIComponent(repoId)}`);
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        throw new Error(body.detail || `HTTP ${res.status}`);
      }
      const files = (await res.json()) as MediaHfFile[];
      setHfFilesMap((prev) => ({ ...prev, [repoId]: files }));
    } catch (err) {
      onError(err instanceof Error ? err.message : "Failed to load repo files");
    } finally {
      setHfLoadingFiles(false);
    }
  };

  const handleStartSd = async () => {
    if (!setupNodeId || !selectedStartModel) return;
    setEngineBusy("start");
    onError(null);
    try {
      const res = await fetch(`/api/media/nodes/${encodeURIComponent(setupNodeId)}/start`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ model_file: selectedStartModel, port: 8082 })
      });
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        throw new Error(body.detail || `HTTP ${res.status}`);
      }
      setEngineStatus((await res.json()) as NodeMediaEngineStatus);
      await refresh();
    } catch (err) {
      onError(err instanceof Error ? err.message : "Failed to start sd-server");
    } finally {
      setEngineBusy(null);
    }
  };

  const handleStopSd = async () => {
    if (!setupNodeId) return;
    setEngineBusy("stop");
    onError(null);
    try {
      const res = await fetch(`/api/media/nodes/${encodeURIComponent(setupNodeId)}/stop`, {
        method: "POST"
      });
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        throw new Error(body.detail || `HTTP ${res.status}`);
      }
      setEngineStatus((await res.json()) as NodeMediaEngineStatus);
      await refresh();
    } catch (err) {
      onError(err instanceof Error ? err.message : "Failed to stop sd-server");
    } finally {
      setEngineBusy(null);
    }
  };

  const handleJeverationAction = async (
    action: "install" | "pull-weights" | "start" | "stop"
  ) => {
    if (!setupNodeId) return;
    setJevBusy(action);
    onError(null);
    try {
      const res = await fetch(
        `/api/media/nodes/${encodeURIComponent(setupNodeId)}/jeveration/${action}`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({})
        }
      );
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        throw new Error(body.detail || `HTTP ${res.status}`);
      }
      setJevStatus((await res.json()) as NodeJeverationStatus);
      await refresh();
    } catch (err) {
      onError(err instanceof Error ? err.message : `Jeveration ${action} failed`);
    } finally {
      setJevBusy(null);
    }
  };

  const switchKind = (next: MediaKind) => {
    setKind(next);
    if (next === "video") {
      setWidth(768);
      setHeight(512);
      setCfgScale(6.0);
    } else {
      setWidth(1024);
      setHeight(1024);
      setCfgScale(7.0);
    }
  };

  const handleInitImageFile = (file: File | null) => {
    if (!file) return;
    if (!file.type.startsWith("image/")) {
      onError("Reference upload must be an image file (PNG, JPEG, WebP).");
      return;
    }
    const reader = new FileReader();
    reader.onload = () => {
      if (typeof reader.result === "string") {
        setInitImage(reader.result);
      }
    };
    reader.readAsDataURL(file);
  };

  const handleGenerate = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!prompt.trim()) return;
    setSubmitting(true);
    onError(null);
    try {
      const parsedSeed = seedText.trim() ? Number.parseInt(seedText.trim(), 10) : null;
      const res = await fetch("/api/media/generate", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          kind,
          prompt: prompt.trim(),
          negative_prompt: negativePrompt.trim(),
          node_id: nodeId,
          model: model.trim(),
          engine: kind === "image" && useJeveration ? "jeveration" : null,
          jeveration_task: kind === "image" && useJeveration ? jevTask : null,
          from_photo: kind === "image" && useJeveration ? jevFromPhoto : false,
          width: kind === "image" && useJeveration ? 512 : width,
          height: kind === "image" && useJeveration ? 512 : height,
          steps: kind === "image" && useJeveration ? 1 : steps,
          cfg_scale: cfgScale,
          seed: Number.isFinite(parsedSeed) ? parsedSeed : null,
          frames,
          fps,
          init_image: initImage,
          strength,
          evict_llm_vram: evictLlmVram,
          workflow_json: workflowJson.trim() || null
        })
      });
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        throw new Error(body.detail || `HTTP ${res.status}`);
      }
      await refresh();
    } catch (err) {
      onError(err instanceof Error ? err.message : "Media generation request failed");
    } finally {
      setSubmitting(false);
    }
  };

  const openViewer = (job: MediaJob) => {
    setViewingJob(job);
    window.setTimeout(() => viewerDialogRef.current?.showModal(), 0);
  };

  const reuseParams = (job: MediaJob) => {
    setKind(job.kind);
    setPrompt(job.prompt);
    setNegativePrompt(job.negative_prompt);
    setWidth(job.width);
    setHeight(job.height);
    setSteps(job.steps);
    setCfgScale(job.cfg_scale);
    setSeedText(job.seed !== null ? String(job.seed) : "");
    setFrames(job.frames);
    setFps(job.fps);
    if (job.model) setModel(job.model);
    if (job.node_id) setNodeId(job.node_id);
  };

  const requestDeleteJob = (job: MediaJob) => {
    onConfirm({
      title: `Delete generated ${job.kind}?`,
      message: `This permanently deletes "${job.filename ?? job.id}" from Splitch's local media storage.`,
      confirmLabel: "Delete",
      danger: true,
      onConfirm: async () => {
        const res = await fetch(`/api/media/jobs/${encodeURIComponent(job.id)}`, {
          method: "DELETE"
        });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        if (viewingJob?.id === job.id) {
          viewerDialogRef.current?.close();
          setViewingJob(null);
        }
        await refresh();
      }
    });
  };

  const galleryJobs = useMemo(
    () =>
      jobs.filter((j) => {
        if (j.status !== "completed" && j.status !== "error") return false;
        if (galleryFilter !== "all" && j.kind !== galleryFilter) return false;
        return true;
      }),
    [jobs, galleryFilter]
  );

  const presets = kind === "video" ? VIDEO_PRESETS : IMAGE_PRESETS;
  const activeDownloads = (engineStatus?.active_downloads ?? []).filter(
    (d) => d.status === "downloading"
  );

  return (
    <div className="tab-stack">
      <section className="panel" aria-labelledby={studioHeadingId}>
        <div className="panel-head">
          <h2 id={studioHeadingId}>
            <Sparkles size={14} aria-hidden="true" /> Media Studio
          </h2>
          <div className="row-actions">
            {healthyBackends.map((b) => (
              <span key={b.node_id} className="pill pill--ok" title={b.media_url}>
                {b.display_name}: {b.media_engine}
              </span>
            ))}
            {healthyJevNodes.map((j) => (
              <span key={`jev-${j.node_id}`} className="pill pill--ok" title={`Jeveration :${j.port}`}>
                {j.node_id.toUpperCase()}: jeveration :{j.port}
              </span>
            ))}
            {startingJevNodes.map((j) => (
              <span key={`jev-start-${j.node_id}`} className="pill pill--warn">
                {j.node_id.toUpperCase()}: jeveration loading…
              </span>
            ))}
            {!hasAnyReadyEngine && startingJevNodes.length === 0 && (
              <span className="pill pill--warn">NO ENGINE</span>
            )}
            <button
              type="button"
              className="btn btn--sm"
              disabled={loading}
              onClick={() => {
                void refresh();
                if (setupNodeId) void refreshEngineStatus(setupNodeId);
              }}
            >
              <RefreshCw size={12} aria-hidden="true" /> Refresh
            </button>
          </div>
        </div>

        <MediaEngineDrawer
          hasAnyReadyEngine={hasAnyReadyEngine}
          healthyJevNodes={healthyJevNodes}
          startingJevNodes={startingJevNodes}
          backends={backends}
          setupNodeId={setupNodeId}
          onSetupNodeChange={setSetupNodeId}
          engineStatus={engineStatus}
          selectedStartModel={selectedStartModel}
          onSelectedStartModelChange={setSelectedStartModel}
          engineBusy={engineBusy}
          onInstallSd={handleInstallSd}
          onStartSd={handleStartSd}
          onStopSd={handleStopSd}
          jevStatus={jevStatus}
          jevBusy={jevBusy}
          onJeverationAction={handleJeverationAction}
          activeDownloads={activeDownloads}
          onPullBundle={handlePullBundle}
          hfQuery={hfQuery}
          onHfQueryChange={setHfQuery}
          hfKind={hfKind}
          onHfKindChange={setHfKind}
          hfSearching={hfSearching}
          onSearchHfMedia={searchHfMedia}
          hfRepos={hfRepos}
          hfExpandedRepo={hfExpandedRepo}
          hfFilesMap={hfFilesMap}
          hfLoadingFiles={hfLoadingFiles}
          onToggleHfRepoFiles={toggleHfRepoFiles}
          onPullMediaFile={handlePullMediaFile}
        />

        <form className="media-form" onSubmit={handleGenerate}>
          <div className="media-form__top">
            <div className="dialog-modes" role="group" aria-label="Generation mode">
              <button
                type="button"
                className={`btn btn--sm ${kind === "image" ? "btn--accent" : ""}`}
                aria-pressed={kind === "image"}
                onClick={() => switchKind("image")}
              >
                <ImageIcon size={13} aria-hidden="true" /> Image
              </button>
              <button
                type="button"
                className={`btn btn--sm ${kind === "video" ? "btn--accent" : ""}`}
                aria-pressed={kind === "video"}
                onClick={() => switchKind("video")}
              >
                <Film size={13} aria-hidden="true" /> Video
              </button>
            </div>

            <div className="media-form__selectors">
              <label className="inline-field">
                <span className="muted">Node</span>
                <select value={nodeId} onChange={(e) => setNodeId(e.target.value)}>
                  <option value="auto">Auto</option>
                  {backends.map((b) => (
                    <option key={b.node_id} value={b.node_id}>
                      {b.display_name} ({b.media_healthy ? b.media_engine : "offline"})
                    </option>
                  ))}
                </select>
              </label>

              {!isJeverationMode && (
                <label className="inline-field">
                  <span className="muted">Model</span>
                  {availableModels.length > 0 ? (
                    <select value={model} onChange={(e) => setModel(e.target.value)}>
                      <option value="">Default ({availableModels[0]})</option>
                      {availableModels.map((m) => (
                        <option key={m} value={m}>
                          {m}
                        </option>
                      ))}
                    </select>
                  ) : (
                    <input
                      type="text"
                      value={model}
                      onChange={(e) => setModel(e.target.value)}
                      placeholder="Model"
                    />
                  )}
                </label>
              )}

              <label
                className="chat-check"
                title="Unload LLM from GPU VRAM before generation"
              >
                <input
                  type="checkbox"
                  checked={evictLlmVram}
                  onChange={(e) => setEvictLlmVram(e.target.checked)}
                />
                <span>Evict LLM VRAM</span>
              </label>

              {kind === "image" && (
                <label
                  className="chat-check"
                  title="Use Jeveration single-forward-pass 512x512 engine"
                >
                  <input
                    type="checkbox"
                    checked={useJeveration}
                    onChange={(e) => setUseJeveration(e.target.checked)}
                  />
                  <span>Instant 1-Pass (Jeveration)</span>
                </label>
              )}

              {kind === "image" && useJeveration && (
                <>
                  <label className="inline-field">
                    <span className="muted">Task</span>
                    <select
                      value={jevTask}
                      onChange={(e) => setJevTask(e.target.value as JeverationTask)}
                    >
                      <option value="t2i">Text → Image</option>
                      <option value="hed">Edge (HED) → Image</option>
                      <option value="depth">Depth → Image</option>
                      <option value="colorize">Colorize</option>
                      <option value="anime">Anime Style</option>
                      <option value="ghibli">Ghibli Style</option>
                      <option value="watercolor">Watercolor Style</option>
                      <option value="dense">Dense Predict (Seg + Depth + Normals)</option>
                    </select>
                  </label>
                  {(jevTask === "hed" || jevTask === "depth") && (
                    <label
                      className="chat-check"
                      title="Extract edge/depth map from uploaded photo first"
                    >
                      <input
                        type="checkbox"
                        checked={jevFromPhoto}
                        onChange={(e) => setJevFromPhoto(e.target.checked)}
                      />
                      <span>From Photo</span>
                    </label>
                  )}
                </>
              )}
            </div>
          </div>

          <div className="media-form__prompts">
            <label className="media-field">
              <span>{isJeverationMode ? "Prompt / Caption" : "Prompt"}</span>
              <textarea
                required
                rows={3}
                value={prompt}
                onChange={(e) => setPrompt(e.target.value)}
                placeholder={
                  isJeverationMode
                    ? "Describe the image or target transformation…"
                    : "Prompt…"
                }
              />
            </label>
            {!isJeverationMode && (
              <label className="media-field">
                <span>Negative Prompt</span>
                <textarea
                  rows={2}
                  value={negativePrompt}
                  onChange={(e) => setNegativePrompt(e.target.value)}
                  placeholder="Negative prompt…"
                />
              </label>
            )}
          </div>

          <div className="media-params-grid">
            {isJeverationMode ? (
              <div className="media-field">
                <span>Output</span>
                <div className="row-actions" style={{ minHeight: "2rem" }}>
                  <span className="pill pill--accent">512×512 · Single Forward Pass</span>
                </div>
              </div>
            ) : (
              <>
                <div className="media-field">
                  <span>Aspect Ratio</span>
                  <div className="dialog-modes" role="group" aria-label="Resolution presets">
                    {presets.map((p) => {
                      const active = width === p.width && height === p.height;
                      return (
                        <button
                          key={p.label}
                          type="button"
                          className={`btn btn--sm ${active ? "btn--accent" : ""}`}
                          aria-pressed={active}
                          onClick={() => {
                            setWidth(p.width);
                            setHeight(p.height);
                          }}
                        >
                          {p.label}
                        </button>
                      );
                    })}
                  </div>
                </div>

                <label className="media-field">
                  <span>Width</span>
                  <input
                    type="number"
                    min={128}
                    max={2048}
                    step={64}
                    value={width}
                    onChange={(e) => setWidth(Number(e.target.value) || 1024)}
                  />
                </label>

                <label className="media-field">
                  <span>Height</span>
                  <input
                    type="number"
                    min={128}
                    max={2048}
                    step={64}
                    value={height}
                    onChange={(e) => setHeight(Number(e.target.value) || 1024)}
                  />
                </label>

                <label className="media-field">
                  <span>Steps</span>
                  <input
                    type="number"
                    min={1}
                    max={150}
                    value={steps}
                    onChange={(e) => setSteps(Number(e.target.value) || 20)}
                  />
                </label>

                <label className="media-field">
                  <span>CFG Scale</span>
                  <input
                    type="number"
                    min={0}
                    max={30}
                    step={0.5}
                    value={cfgScale}
                    onChange={(e) => setCfgScale(Number(e.target.value))}
                  />
                </label>
              </>
            )}

            <div className="media-field">
              <span>Seed</span>
              <div className="media-seed-row">
                <input
                  type="text"
                  value={seedText}
                  onChange={(e) => setSeedText(e.target.value.replace(/[^0-9]/g, ""))}
                  placeholder="Random"
                />
                <button
                  type="button"
                  className="btn btn--sm btn--ghost"
                  aria-label="Randomize seed"
                  title="Randomize seed"
                  onClick={() => setSeedText("")}
                >
                  <Dices size={13} aria-hidden="true" />
                </button>
              </div>
            </div>

            {kind === "video" && (
              <>
                <label className="media-field">
                  <span>Frames</span>
                  <input
                    type="number"
                    min={2}
                    max={240}
                    value={frames}
                    onChange={(e) => setFrames(Number(e.target.value) || 16)}
                  />
                </label>
                <label className="media-field">
                  <span>FPS</span>
                  <input
                    type="number"
                    min={1}
                    max={60}
                    value={fps}
                    onChange={(e) => setFps(Number(e.target.value) || 8)}
                  />
                </label>
              </>
            )}
          </div>

          <div className="media-form__foot">
            <div className="row-actions">
              <input
                ref={fileInputRef}
                type="file"
                accept="image/*"
                className="visually-hidden"
                onChange={(e) => handleInitImageFile(e.target.files?.[0] ?? null)}
              />
              <button
                type="button"
                className={`btn btn--sm ${isJeverationMode && jevTask !== "t2i" && !initImage ? "btn--accent" : ""}`}
                onClick={() => fileInputRef.current?.click()}
              >
                <Upload size={12} aria-hidden="true" />{" "}
                {initImage
                  ? "Replace Ref Image"
                  : isJeverationMode && jevTask !== "t2i"
                    ? "Upload Source Photo"
                    : kind === "video"
                      ? "Img2Video Ref"
                      : "Img2Img Ref"}
              </button>
              {initImage && (
                <>
                  <img src={initImage} alt="Reference preview" className="media-ref-thumb" />
                  {!isJeverationMode && (
                    <label className="inline-field">
                      <span className="muted">Strength</span>
                      <input
                        type="number"
                        min={0.05}
                        max={1}
                        step={0.05}
                        value={strength}
                        onChange={(e) => setStrength(Number(e.target.value) || 0.7)}
                        style={{ width: "4.5rem" }}
                      />
                    </label>
                  )}
                  <button
                    type="button"
                    className="btn btn--sm btn--ghost"
                    aria-label="Clear reference image"
                    onClick={() => setInitImage(null)}
                  >
                    <X size={12} aria-hidden="true" />
                  </button>
                </>
              )}
            </div>

            <button
              type="submit"
              className="btn btn--accent"
              disabled={
                submitting ||
                !prompt.trim() ||
                (isJeverationMode && healthyJevNodes.length === 0 && startingJevNodes.length > 0)
              }
            >
              <Sparkles size={13} aria-hidden="true" />
              {submitting
                ? "Queuing…"
                : isJeverationMode && healthyJevNodes.length === 0 && startingJevNodes.length > 0
                  ? "Loading Jeveration…"
                  : kind === "video"
                    ? "Generate Video"
                    : "Generate Image"}
            </button>
          </div>

          {!isJeverationMode && (
            <details className="chat-disclosure">
              <summary>
                <span>ComfyUI Workflow JSON</span>
              </summary>
              <div className="chat-disclosure__body">
                <span className="muted" style={{ fontSize: "0.75rem" }}>
                  <code>{"{{PROMPT}}"}</code> <code>{"{{NEGATIVE_PROMPT}}"}</code>{" "}
                  <code>{"{{MODEL}}"}</code> <code>{"{{WIDTH}}"}</code> <code>{"{{HEIGHT}}"}</code>{" "}
                  <code>{"{{STEPS}}"}</code> <code>{"{{CFG}}"}</code> <code>{"{{SEED}}"}</code>{" "}
                  <code>{"{{FRAMES}}"}</code> <code>{"{{FPS}}"}</code> <code>{"{{IMAGE}}"}</code>
                </span>
                <textarea
                  rows={4}
                  value={workflowJson}
                  onChange={(e) => setWorkflowJson(e.target.value)}
                  placeholder='{"1": {"class_type": "CheckpointLoaderSimple", ...}}'
                />
              </div>
            </details>
          )}
        </form>

        {activeJobs.length > 0 && (
          <div className="downloads-box">
            <h3>Queue ({activeJobs.length})</h3>
            {activeJobs.map((j) => (
              <div key={j.id} className="download-row">
                <div className="meter__row">
                  <span>
                    <span className="node-tag">{j.node_id}</span>{" "}
                    <span className="pill">{j.kind.toUpperCase()}</span>{" "}
                    <span>{j.stage || j.status}</span>
                  </span>
                  <strong>{j.progress}%</strong>
                </div>
                <progress
                  max={100}
                  value={j.progress}
                  aria-label={`Generation progress for ${j.id}`}
                />
              </div>
            ))}
          </div>
        )}
      </section>

      <MediaGalleryPane
        galleryJobs={galleryJobs}
        galleryFilter={galleryFilter}
        onGalleryFilterChange={setGalleryFilter}
        onOpenViewer={openViewer}
        onReuseParams={reuseParams}
        onRequestDeleteJob={requestDeleteJob}
        viewerDialogRef={viewerDialogRef}
        viewerTitleId={viewerTitleId}
        viewingJob={viewingJob}
      />
    </div>
  );
}
