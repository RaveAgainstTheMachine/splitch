import { useEffect, useId, useMemo, useRef, useState } from "react";
import { useDialogLightDismiss } from "../utils/dialog";
import { parseModelDisplayMeta, pathBasename, truncateMiddle } from "../utils/paths";
import {
  ChevronDown,
  ChevronRight,
  HardDrive,
  Loader2,
  Play,
  Plus,
  RefreshCw,
  RotateCcw,
  Settings,
  Square,
  Tag,
  Trash2
} from "lucide-react";
import type { ConfirmState } from "./ConfirmDialog";
import { AliasEditorDialog, AssignAliasesDialog } from "./models/AliasDialogs";
import { DownloadsDock } from "./models/DownloadsDock";
import { HfCatalogPane } from "./models/HfCatalogPane";
import {
  SORT_LABELS,
  nodeBudgetGb,
  nodeStrataBudgetGb,
  runWithViewTransition,
  type EngineModel,
  type SortKey
} from "./models/modelFormatters";
import type {
  AliasConfig,
  DownloadJob,
  HfGgufFile,
  HfRepoDetails,
  HfRepoResult,
  NodeModelInventory,
  NodeStatus
} from "../types";

export function ModelsTab({
  nodes,
  aliases,
  deletedAliases = [],
  busyAction,
  onModelAction,
  onStatusRefresh,
  onError,
  onConfirm
}: {
  nodes: NodeStatus[];
  aliases: AliasConfig[];
  deletedAliases?: string[];
  busyAction: string | null;
  onModelAction: (nodeId: string, model: string, action: "load" | "unload") => Promise<void>;
  onStatusRefresh: () => Promise<void>;
  onError: (msg: string | null) => void;
  onConfirm: (state: ConfirmState) => void;
}) {
  const sortedAliases = useMemo(
    () => [...aliases].sort((a, b) => a.alias.localeCompare(b.alias)),
    [aliases]
  );
  const [inventory, setInventory] = useState<NodeModelInventory[]>([]);
  const [inventoryLoading, setInventoryLoading] = useState(true);
  const fetchingInventoryRef = useRef(false);
  const [query, setQuery] = useState("Qwen3-Coder");
  const [searchFormat, setSearchFormat] = useState<"gguf" | "mlx" | "strata">("gguf");
  const [sortBy, setSortBy] = useState<SortKey>("downloads");
  const [sortDesc, setSortDesc] = useState(true);
  const [sortStatusText, setSortStatusText] = useState("");
  const [repos, setRepos] = useState<HfRepoResult[]>([]);
  const [selectedRepo, setSelectedRepo] = useState<string | null>(null);
  const [repoDetailsMap, setRepoDetailsMap] = useState<Record<string, HfRepoDetails>>({});
  const [descExpanded, setDescExpanded] = useState(false);
  const [targetNode, setTargetNode] = useState<string>("");
  const [targetGpu, setTargetGpu] = useState<string>("all");
  const [onlyFitting, setOnlyFitting] = useState<boolean>(false);
  const [fitFilter, setFitFilter] = useState<string>("all");
  const [searching, setSearching] = useState(false);
  const [loadingFiles, setLoadingFiles] = useState(false);
  const [startingPulls, setStartingPulls] = useState<Record<string, boolean>>({});
  const [downloadsOpen, setDownloadsOpen] = useState(true);
  const [manageMode, setManageMode] = useState(false);
  const [aliasManageMode, setAliasManageMode] = useState(false);
  const [nodeFilter, setNodeFilter] = useState<string>("all");
  const [recomputingAliases, setRecomputingAliases] = useState(false);
  const [aliasNotice, setAliasNotice] = useState<string | null>(null);
  const [expandedShards, setExpandedShards] = useState<Record<string, boolean>>({});
  const [selectedModels, setSelectedModels] = useState<Record<string, boolean>>({});
  const [dismissedDownloads, setDismissedDownloads] = useState<Record<string, boolean>>({});
  const [downloadNotice, setDownloadNotice] = useState("");
  const prevActiveIdsRef = useRef<Set<string>>(new Set());
  const [assignTarget, setAssignTarget] = useState<{ nodeId: string; modelId: string } | null>(null);
  const [assignSelected, setAssignSelected] = useState<Record<string, boolean>>({});
  const [assignSaving, setAssignSaving] = useState(false);

  const listRef = useRef<HTMLDivElement>(null);
  const aliasDialogRef = useRef<HTMLDialogElement>(null);
  const assignDialogRef = useRef<HTMLDialogElement>(null);
  useDialogLightDismiss(aliasDialogRef);
  useDialogLightDismiss(assignDialogRef);
  const aliasDialogTitleId = useId();
  const assignDialogTitleId = useId();
  const invCaptionId = useId();
  const aliasCaptionId = useId();
  const fitSwitchId = useId();

  useEffect(() => {
    if (typeof HTMLInputElement !== "undefined" && !("switch" in HTMLInputElement.prototype)) {
      void import("input-switch-polyfill");
    }
  }, []);

  const [editAlias, setEditAlias] = useState<AliasConfig>({
    alias: "",
    task_kind: "code",
    primary_node: "",
    primary_model: "",
    fallback_node: null,
    fallback_model: null
  });

  useEffect(() => {
    if (!targetNode && nodes.length > 0) {
      const firstOnline = nodes.find((n) => n.online) ?? nodes[0];
      setTargetNode(firstOnline.node_id);
    }
  }, [nodes, targetNode]);

  const selectedNodeObj = useMemo(
    () => nodes.find((n) => n.node_id === targetNode),
    [nodes, targetNode]
  );
  const selectedNodeGpus = useMemo(
    () => selectedNodeObj?.telemetry?.gpus ?? [],
    [selectedNodeObj]
  );

  useEffect(() => {
    if (
      targetGpu !== "all" &&
      !selectedNodeGpus.some((g) => String(g.index) === targetGpu)
    ) {
      setTargetGpu("all");
    }
  }, [selectedNodeGpus, targetGpu]);

  const [selectedStrataPath, setSelectedStrataPath] = useState("");
  const selectedBudgetGb = useMemo(
    () =>
      searchFormat === "strata"
        ? nodeStrataBudgetGb(selectedNodeObj)
        : nodeBudgetGb(selectedNodeObj, targetGpu),
    [searchFormat, selectedNodeObj, targetGpu]
  );

  const selectedTargetLabel = useMemo(() => {
    if (!selectedNodeObj) return "selected node";
    if (targetGpu !== "all") {
      const g = selectedNodeGpus.find((gpu) => String(gpu.index) === targetGpu);
      if (g) return `${selectedNodeObj.display_name} · GPU ${g.index}`;
    }
    return selectedNodeObj.display_name;
  }, [selectedNodeObj, selectedNodeGpus, targetGpu]);

  const fetchInventory = async (forceRefresh = false) => {
    if (fetchingInventoryRef.current && !forceRefresh) return;
    fetchingInventoryRef.current = true;
    try {
      const url = forceRefresh ? "/api/models/inventory?refresh=1" : "/api/models/inventory";
      const res = await fetch(url);
      if (res.ok) setInventory(await res.json());
    } catch {
      // ignore transient poll errors
    } finally {
      fetchingInventoryRef.current = false;
      setInventoryLoading(false);
    }
  };

  const hasActiveDownloads = useMemo(
    () => inventory.some((inv) => inv.downloads.some((d) => d.status === "downloading")),
    [inventory]
  );

  useEffect(() => {
    void fetchInventory();
    const timer = window.setInterval(() => void fetchInventory(), 15000);
    return () => window.clearInterval(timer);
  }, []);

  useEffect(() => {
    if (!hasActiveDownloads) return;
    let cancelled = false;
    const pollDownloads = async () => {
      try {
        const res = await fetch("/api/models/downloads");
        if (!res.ok || cancelled) return;
        const jobs = (await res.json()) as DownloadJob[];
        setInventory((prev) =>
          prev.map((inv) => ({
            ...inv,
            downloads: jobs.filter((j) => j.node_id === inv.node_id)
          }))
        );
      } catch {
        // ignore transient poll errors
      }
    };
    const timer = window.setInterval(() => void pollDownloads(), 600);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [hasActiveDownloads]);

  useEffect(() => {
    const currentActive = new Set<string>();
    const newlyCompleted: DownloadJob[] = [];
    for (const inv of inventory) {
      for (const d of inv.downloads) {
        if (d.status === "downloading") {
          currentActive.add(d.id);
        } else if (d.status === "completed" && prevActiveIdsRef.current.has(d.id)) {
          newlyCompleted.push(d);
        }
      }
    }
    prevActiveIdsRef.current = currentActive;
    if (newlyCompleted.length > 0) {
      const last = newlyCompleted[newlyCompleted.length - 1];
      setDownloadNotice(`Download complete: ${last.filename} on ${last.node_id}`);
      void onStatusRefresh();
    }
  }, [inventory, onStatusRefresh]);

  const executeHfSearch = async (
    q: string,
    sortKey: SortKey,
    desc: boolean,
    fmt: "gguf" | "mlx" | "strata" = searchFormat
  ) => {
    const trimmed = q.trim();
    if (fmt !== "strata" && trimmed.length < 2) return;
    setSearching(true);
    try {
      const serverSort = sortKey === "gguf_count" ? "downloads" : sortKey;
      const dir = desc ? -1 : 1;
      const res = await fetch(
        `/api/models/search?q=${encodeURIComponent(trimmed)}&sort=${encodeURIComponent(serverSort)}&direction=${dir}&limit=18&format=${encodeURIComponent(fmt)}`
      );
      if (!res.ok) throw new Error(`Search failed: HTTP ${res.status}`);
      const items: HfRepoResult[] = await res.json();
      runWithViewTransition(listRef.current, () => setRepos(items));
      setSortStatusText(
        `Sorted by ${SORT_LABELS[sortKey]}, ${desc ? "descending" : "ascending"}, ${items.length} repositories`
      );
      onError(null);
    } catch (err) {
      onError(err instanceof Error ? err.message : "HF search failed");
    } finally {
      setSearching(false);
    }
  };

  const searchHf = async (e: React.FormEvent) => {
    e.preventDefault();
    setSelectedRepo(null);
    await executeHfSearch(query, sortBy, sortDesc);
  };

  const handleSortChange = (nextSort: SortKey) => {
    setSortBy(nextSort);
    if (repos.length === 0) return;
    if (nextSort === "gguf_count") {
      runWithViewTransition(listRef.current, () => setSortBy(nextSort));
      setSortStatusText(
        `Sorted by ${SORT_LABELS[nextSort]}, ${sortDesc ? "descending" : "ascending"}, ${repos.length} repositories`
      );
    } else {
      void executeHfSearch(query, nextSort, sortDesc);
    }
  };

  const handleDirectionToggle = () => {
    const nextDesc = !sortDesc;
    setSortDesc(nextDesc);
    if (repos.length === 0) return;
    if (sortBy === "gguf_count") {
      runWithViewTransition(listRef.current, () => setSortDesc(nextDesc));
      setSortStatusText(
        `Sorted by ${SORT_LABELS[sortBy]}, ${nextDesc ? "descending" : "ascending"}, ${repos.length} repositories`
      );
    } else {
      void executeHfSearch(query, sortBy, nextDesc);
    }
  };

  const repoMinSizeGb = (repo: HfRepoResult): number | null => {
    const cached = repoDetailsMap[repo.repo_id];
    if (cached && cached.files.length > 0) {
      const weights = cached.files.filter(
        (f) => !/mmproj|imatrix/i.test(f.filename) && f.size_gb > 0
      );
      const list = weights.length > 0 ? weights : cached.files;
      const smallest = Math.min(...list.map((f) => f.size_gb));
      if (Number.isFinite(smallest)) return smallest;
    }
    return repo.est_min_gb ?? repo.est_q4_gb ?? null;
  };

  const repoFitsSelected = (repo: HfRepoResult): boolean | null => {
    if (selectedBudgetGb <= 0) return null;
    const minGb = repoMinSizeGb(repo);
    if (minGb === null) return null;
    return minGb <= selectedBudgetGb;
  };

  const sortedRepos = useMemo(() => {
    const copy = [...repos];
    const dir = sortDesc ? -1 : 1;
    copy.sort((a, b) => {
      switch (sortBy) {
        case "downloads":
          return (a.downloads - b.downloads) * dir;
        case "likes":
          return (a.likes - b.likes) * dir;
        case "trendingScore":
          return (a.trending_score - b.trending_score) * dir;
        case "lastModified":
          return ((Date.parse(a.last_modified || "") || 0) - (Date.parse(b.last_modified || "") || 0)) * dir;
        case "createdAt":
          return ((Date.parse(a.created_at || "") || 0) - (Date.parse(b.created_at || "") || 0)) * dir;
        case "gguf_count":
          return (a.gguf_count - b.gguf_count) * dir;
      }
    });
    return copy;
  }, [repos, sortBy, sortDesc]);

  const visibleRepos = useMemo(() => {
    if (!onlyFitting || selectedBudgetGb <= 0) return sortedRepos;
    return sortedRepos.filter((r) => {
      const fit = repoFitsSelected(r);
      return fit === true;
    });
  }, [sortedRepos, onlyFitting, selectedBudgetGb, repoDetailsMap]);

  const inspectRepo = async (repoId: string) => {
    if (selectedRepo === repoId) {
      setSelectedRepo(null);
      return;
    }
    setSelectedRepo(repoId);
    setDescExpanded(false);
    setFitFilter(onlyFitting ? "selected" : "all");

    if (repoDetailsMap[repoId]) {
      return;
    }
    setLoadingFiles(true);
    try {
      const res = await fetch(
        `/api/models/details?repo_id=${encodeURIComponent(repoId)}&format=${encodeURIComponent(searchFormat)}`
      );
      if (!res.ok) throw new Error(`Model details lookup failed: HTTP ${res.status}`);
      const details: HfRepoDetails = await res.json();
      setRepoDetailsMap((prev) => ({ ...prev, [repoId]: details }));
      onError(null);
    } catch (err) {
      onError(err instanceof Error ? err.message : "Failed to load model details");
    } finally {
      setLoadingFiles(false);
    }
  };

  const handleOnlyFittingToggle = (checked: boolean) => {
    setOnlyFitting(checked);
    setFitFilter(checked ? "selected" : "all");
  };

  const pullGguf = async (
    repoId: string,
    filename: string,
    nodeId: string,
    format: "gguf" | "mlx" = "gguf",
    shardFiles?: string[],
    mmprojFilename?: string | null
  ) => {
    const pullKey = `${nodeId}:${filename}`;
    setStartingPulls((prev) => ({ ...prev, [pullKey]: true }));
    setDownloadsOpen(true);
    try {
      const res = await fetch("/api/models/pull", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          node_id: nodeId,
          repo_id: repoId,
          filename,
          format,
          ...(shardFiles && shardFiles.length > 1 ? { shard_files: shardFiles } : {}),
          ...(mmprojFilename ? { mmproj_filename: mmprojFilename } : {})
        })
      });
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        throw new Error(body.detail || `HTTP ${res.status}`);
      }
      const job: DownloadJob = await res.json();
      setDismissedDownloads((prev) => {
        if (!prev[job.id]) return prev;
        const next = { ...prev };
        delete next[job.id];
        return next;
      });
      setInventory((prev) => {
        const hasNode = prev.some((inv) => inv.node_id === nodeId);
        if (!hasNode) {
          return [...prev, { node_id: nodeId, storage_path: "", files: [], downloads: [job] }];
        }
        return prev.map((inv) =>
          inv.node_id === nodeId
            ? {
                ...inv,
                downloads: [job, ...inv.downloads.filter((d) => d.id !== job.id)]
              }
            : inv
        );
      });
      setDownloadNotice(`Started downloading ${filename} to ${nodeNameById[nodeId] ?? nodeId}`);
      onError(null);
      void fetchInventory();
    } catch (err) {
      onError(err instanceof Error ? err.message : "Download failed");
    } finally {
      setStartingPulls((prev) => {
        const next = { ...prev };
        delete next[pullKey];
        return next;
      });
    }
  };

  const deleteGguf = (nodeId: string, filename: string) => {
    onConfirm({
      title: "Delete model?",
      message: `Permanently delete "${filename}" from disk on node "${nodeId}"? This cannot be undone.`,
      confirmLabel: "Delete File",
      danger: true,
      onConfirm: async () => {
        try {
          const res = await fetch(
            `/api/models/${encodeURIComponent(nodeId)}/${encodeURIComponent(filename)}`,
            { method: "DELETE" }
          );
          if (!res.ok) {
            const body = await res.json().catch(() => ({}));
            throw new Error(body.detail || `HTTP ${res.status}`);
          }
          setSelectedModels((prev) => {
            const next = { ...prev };
            delete next[`${nodeId}\0${filename}`];
            return next;
          });
          await fetchInventory();
        } catch (err) {
          onError(err instanceof Error ? err.message : "Delete failed");
        }
      }
    });
  };

  const filteredInventory = useMemo(
    () =>
      nodeFilter === "all"
        ? inventory
        : inventory.filter((inv) => inv.node_id === nodeFilter),
    [inventory, nodeFilter]
  );

  const runnableInventory = useMemo(
    () =>
      filteredInventory.map((inv) => ({
        ...inv,
        files: inv.files.filter((f) => !f.is_component)
      })),
    [filteredInventory]
  );

  const componentEntries = useMemo(
    () =>
      filteredInventory.flatMap((inv) =>
        inv.files
          .filter((f) => f.is_component)
          .map((f) => ({ nodeId: inv.node_id, storagePath: inv.storage_path, file: f }))
      ),
    [filteredInventory]
  );

  const managedInventoryEntries = useMemo(
    () =>
      runnableInventory.flatMap((inv) =>
        inv.files
          .filter((f) => f.managed)
          .map((f) => ({
            key: `${inv.node_id}\0${f.filename}`,
            nodeId: inv.node_id,
            filename: f.filename,
            sizeGb: f.size_gb
          }))
      ),
    [runnableInventory]
  );

  const selectedEntries = useMemo(
    () => managedInventoryEntries.filter((e) => selectedModels[e.key]),
    [managedInventoryEntries, selectedModels]
  );

  const selectedTotalGb = useMemo(
    () => Math.round(selectedEntries.reduce((acc, e) => acc + e.sizeGb, 0) * 100) / 100,
    [selectedEntries]
  );

  const allManagedSelected =
    managedInventoryEntries.length > 0 &&
    selectedEntries.length === managedInventoryEntries.length;

  const toggleSelectAllManaged = () => {
    if (allManagedSelected) {
      setSelectedModels({});
    } else {
      const next: Record<string, boolean> = {};
      for (const e of managedInventoryEntries) {
        next[e.key] = true;
      }
      setSelectedModels(next);
    }
  };

  const bulkDeleteSelected = () => {
    if (selectedEntries.length === 0) return;
    const count = selectedEntries.length;
    onConfirm({
      title: `Delete ${count} selected model${count === 1 ? "" : "s"}?`,
      message: `Permanently delete ${count} managed model${count === 1 ? "" : "s"} (${selectedTotalGb} GB) from disk? This cannot be undone.`,
      confirmLabel: `Delete ${count}`,
      danger: true,
      onConfirm: async () => {
        try {
          const byNode = new Map<string, string[]>();
          for (const e of selectedEntries) {
            const list = byNode.get(e.nodeId) ?? [];
            list.push(e.filename);
            byNode.set(e.nodeId, list);
          }
          const errs: string[] = [];
          for (const [nodeId, filenames] of byNode.entries()) {
            const res = await fetch(
              `/api/models/${encodeURIComponent(nodeId)}/bulk-delete`,
              {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ filenames })
              }
            );
            if (!res.ok) {
              const body = await res.json().catch(() => ({}));
              errs.push(`${nodeId}: ${body.detail || `HTTP ${res.status}`}`);
            } else {
              const body = (await res.json().catch(() => ({}))) as {
                errors?: Record<string, string>;
              };
              if (body.errors && Object.keys(body.errors).length > 0) {
                for (const [fn, msg] of Object.entries(body.errors)) {
                  errs.push(`${nodeId}/${fn}: ${msg}`);
                }
              }
            }
          }
          setSelectedModels({});
          await fetchInventory();
          if (errs.length > 0) {
            onError(errs.join("; "));
          }
        } catch (err) {
          onError(err instanceof Error ? err.message : "Bulk delete failed");
        }
      }
    });
  };

  const openAssignAliasesDialog = (nodeId: string, modelId: string) => {
    const isEmbed = /embed|bge-|bge_|nomic|e5-|gte-|mxbai|minilm/i.test(modelId);
    const matching = aliases.filter(
      (a) => a.primary_node === nodeId || a.fallback_node === nodeId
    );
    const initial: Record<string, boolean> = {};
    for (const a of matching) {
      const sameRole = isEmbed ? a.task_kind === "embed" : a.task_kind !== "embed";
      const alreadyBound =
        (a.primary_node === nodeId && a.primary_model === modelId) ||
        (a.fallback_node === nodeId && a.fallback_model === modelId);
      initial[a.alias] = sameRole && !alreadyBound;
    }
    setAssignTarget({ nodeId, modelId });
    setAssignSelected(initial);
    assignDialogRef.current?.showModal();
  };

  const applyAssignAliases = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!assignTarget) return;
    const chosen = aliases.filter((a) => assignSelected[a.alias]);
    if (chosen.length === 0) {
      assignDialogRef.current?.close();
      return;
    }
    setAssignSaving(true);
    try {
      for (const a of chosen) {
        const updated: AliasConfig = {
          ...a,
          primary_model: a.primary_node === assignTarget.nodeId ? assignTarget.modelId : a.primary_model,
          fallback_model:
            a.fallback_node === assignTarget.nodeId ? assignTarget.modelId : a.fallback_model
        };
        const res = await fetch(`/api/aliases/${encodeURIComponent(a.alias)}`, {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(updated)
        });
        if (!res.ok) {
          const body = await res.json().catch(() => ({}));
          throw new Error(body.detail || `HTTP ${res.status}`);
        }
      }
      assignDialogRef.current?.close();
      setAssignTarget(null);
      setDownloadNotice(
        `Updated ${chosen.length} alias${chosen.length > 1 ? "es" : ""} to ${assignTarget.modelId}`
      );
      await onStatusRefresh();
      onError(null);
    } catch (err) {
      onError(err instanceof Error ? err.message : "Failed to update aliases");
    } finally {
      setAssignSaving(false);
    }
  };

  const openAliasDialog = (existing?: AliasConfig) => {
    setEditAlias(
      existing ?? {
        alias: "",
        task_kind: "code",
        primary_node: nodes[0]?.node_id ?? "",
        primary_model: "",
        fallback_node: nodes[1]?.node_id ?? null,
        fallback_model: null
      }
    );
    aliasDialogRef.current?.showModal();
  };

  const saveAlias = async (e: React.FormEvent) => {
    e.preventDefault();
    try {
      const res = await fetch(`/api/aliases/${encodeURIComponent(editAlias.alias)}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(editAlias)
      });
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        throw new Error(body.detail || `HTTP ${res.status}`);
      }
      aliasDialogRef.current?.close();
      await onStatusRefresh();
      onError(null);
    } catch (err) {
      onError(err instanceof Error ? err.message : "Alias save failed");
    }
  };

  const deleteAlias = (name: string) => {
    onConfirm({
      title: `Delete alias "${name}"?`,
      message: `Requests targeting "${name}" will no longer resolve through this routing rule.`,
      confirmLabel: "Delete Alias",
      danger: true,
      onConfirm: async () => {
        try {
          const res = await fetch(`/api/aliases/${encodeURIComponent(name)}`, { method: "DELETE" });
          if (!res.ok) throw new Error(`HTTP ${res.status}`);
          await onStatusRefresh();
        } catch (err) {
          onError(err instanceof Error ? err.message : "Alias delete failed");
        }
      }
    });
  };

  const recomputeAutoAliases = async () => {
    setRecomputingAliases(true);
    try {
      const res = await fetch("/api/aliases/recompute", { method: "POST" });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = (await res.json().catch(() => ({}))) as { updated?: string[] };
      await onStatusRefresh();
      const manualCount = aliases.filter((a) => a.managed_by !== "auto").length;
      const updatedList = data.updated ?? [];
      if (manualCount > 0) {
        setAliasNotice(
          `Auto aliases recomputed (${updatedList.length} updated). ${manualCount} manual alias${manualCount === 1 ? "" : "es"} preserved — click Reset on any row to switch to Auto.`
        );
      } else {
        setAliasNotice(`Auto aliases recomputed (${updatedList.length} updated).`);
      }
      onError(null);
    } catch (err) {
      onError(err instanceof Error ? err.message : "Failed to recompute auto aliases");
    } finally {
      setRecomputingAliases(false);
    }
  };

  const restoreDefaultAliases = async () => {
    setRecomputingAliases(true);
    try {
      const res = await fetch("/api/aliases/restore-defaults", { method: "POST" });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = (await res.json().catch(() => ({}))) as { restored?: string[] };
      await onStatusRefresh();
      const restoredCount = data.restored?.length ?? 0;
      setAliasNotice(
        `Restored ${restoredCount} deleted default alias${restoredCount === 1 ? "" : "es"}.`
      );
      onError(null);
    } catch (err) {
      onError(err instanceof Error ? err.message : "Failed to restore default aliases");
    } finally {
      setRecomputingAliases(false);
    }
  };

  const resetAliasToAuto = async (name: string) => {
    try {
      const res = await fetch(`/api/aliases/${encodeURIComponent(name)}/reset`, {
        method: "POST"
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      await onStatusRefresh();
      onError(null);
    } catch (err) {
      onError(err instanceof Error ? err.message : "Failed to reset alias to auto");
    }
  };

  const allDownloads = useMemo(
    () =>
      inventory
        .flatMap((inv) => inv.downloads)
        .sort((a, b) => {
          const rank = (s: DownloadJob["status"]) =>
            s === "downloading" ? 0 : s === "failed" ? 1 : 2;
          return rank(a.status) - rank(b.status);
        }),
    [inventory]
  );
  const visibleDownloads = useMemo(
    () =>
      allDownloads.filter((d) => d.status === "downloading" || !dismissedDownloads[d.id]),
    [allDownloads, dismissedDownloads]
  );
  const activeDownloads = useMemo(
    () => visibleDownloads.filter((d) => d.status === "downloading"),
    [visibleDownloads]
  );
  const finishedDownloadCount = visibleDownloads.length - activeDownloads.length;
  const clearFinishedDownloads = () => {
    setDismissedDownloads((prev) => {
      const next = { ...prev };
      for (const d of visibleDownloads) {
        if (d.status !== "downloading") {
          next[d.id] = true;
        }
      }
      return next;
    });
  };

  const nodeNameById = useMemo(
    () => Object.fromEntries(nodes.map((n) => [n.node_id, n.display_name])),
    [nodes]
  );

  const nodeById = useMemo(
    () => Object.fromEntries(nodes.map((n) => [n.node_id, n])),
    [nodes]
  );

  const onDiskByNode = useMemo(() => {
    const map: Record<string, Set<string>> = {};
    for (const inv of inventory) {
      map[inv.node_id] = new Set(inv.files.map((f) => f.filename.toLowerCase()));
    }
    return map;
  }, [inventory]);

  const findEngineModel = (nodeId: string, filename: string): EngineModel | null => {
    const node = nodeById[nodeId];
    const models = [
      ...(node?.telemetry?.models ?? []),
      ...(node?.telemetry?.strata_models ?? []),
      ...(node?.telemetry?.mlx_models ?? [])
    ];
    if (models.length === 0) return null;
    const base = pathBasename(filename);
    const stem = base.replace(/\.gguf$/i, "").toLowerCase();
    const baseLower = base.toLowerCase();
    const fullLower = filename.toLowerCase();
    return (
      models.find((m) => {
        const id = m.id.toLowerCase();
        return (
          id === fullLower ||
          id === stem ||
          id === baseLower ||
          id.endsWith(`/${stem}`) ||
          id.endsWith(`\\${stem}`)
        );
      }) ?? null
    );
  };

  const filterGgufList = (files: HfGgufFile[]): HfGgufFile[] => {
    if (fitFilter === "all") return files;
    if (fitFilter === "selected") {
      if (selectedBudgetGb <= 0) return files;
      return files.filter((f) => f.size_gb <= selectedBudgetGb);
    }
    return files.filter((f) => f.fits_nodes.includes(fitFilter));
  };

  return (
    <div className="tab-stack">
      <section className="panel" aria-labelledby={invCaptionId}>
        <div className="panel-head">
          <div style={{ display: "flex", alignItems: "center", gap: "0.65rem", flexWrap: "wrap" }}>
            <h2 id={invCaptionId}>
              <HardDrive size={14} aria-hidden="true" /> Node Models
            </h2>
            {inventory.length > 1 && (
              <div className="row-actions" role="group" aria-label="Filter models by node">
                <button
                  type="button"
                  className={`btn btn--sm ${nodeFilter === "all" ? "btn--accent" : ""}`}
                  onClick={() => setNodeFilter("all")}
                >
                  All Nodes ({inventory.reduce((sum, inv) => sum + inv.files.filter((f) => !f.is_component).length, 0)})
                </button>
                {inventory.map((inv) => (
                  <button
                    key={inv.node_id}
                    type="button"
                    className={`btn btn--sm ${nodeFilter === inv.node_id ? "btn--accent" : ""}`}
                    onClick={() => setNodeFilter(inv.node_id)}
                  >
                    {inv.node_id} ({inv.files.filter((f) => !f.is_component).length})
                  </button>
                ))}
              </div>
            )}
          </div>
          <div className="row-actions">
            <button
              type="button"
              className={`btn btn--sm ${manageMode ? "btn--accent" : ""}`}
              aria-pressed={manageMode}
              title={manageMode ? "Exit model management mode" : "Manage models (select, delete, pin aliases)"}
              onClick={() => {
                setManageMode((prev) => {
                  if (prev) setSelectedModels({});
                  return !prev;
                });
              }}
            >
              <Settings size={12} aria-hidden="true" /> {manageMode ? "Done" : "Manage"}
            </button>
            <button
              type="button"
              className="btn btn--sm"
              onClick={() => {
                void fetchInventory(true);
                void onStatusRefresh();
              }}
            >
              <RefreshCw size={12} aria-hidden="true" /> Refresh
            </button>
          </div>
        </div>

        {manageMode && selectedEntries.length > 0 && (
          <div
            className="bulk-action-bar"
            role="region"
            aria-label="Selected models actions"
            style={{
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              gap: "0.75rem",
              padding: "0.45rem 0.75rem",
              marginBottom: "0.5rem",
              border: "1px solid var(--border)",
              borderRadius: "8px",
              background: "var(--surface-2)"
            }}
          >
            <span style={{ fontSize: "0.82rem" }}>
              <strong>{selectedEntries.length}</strong> selected ·{" "}
              <span className="muted">{selectedTotalGb} GB</span>
            </span>
            <div className="row-actions">
              <button
                type="button"
                className="btn btn--sm btn--danger"
                onClick={bulkDeleteSelected}
              >
                <Trash2 size={12} aria-hidden="true" /> Delete Selected ({selectedEntries.length})
              </button>
              <button
                type="button"
                className="btn btn--sm"
                onClick={() => setSelectedModels({})}
              >
                Clear
              </button>
            </div>
          </div>
        )}

        <div tabIndex={0} role="region" aria-labelledby={invCaptionId} className="table-wrapper table-wrapper--fit">
          <table className={`data-table inventory-table ${manageMode ? "inventory-table--manage" : ""}`}>
            <colgroup>
              {manageMode && <col className="col-inv-check" />}
              <col className="col-inv-node" />
              <col className="col-inv-model" />
              <col className="col-inv-size" />
              <col className="col-inv-status" />
              {manageMode && <col className="col-inv-loc" />}
              <col className="col-inv-action" />
            </colgroup>
            <thead>
              <tr>
                {manageMode && (
                  <th scope="col">
                    <input
                      type="checkbox"
                      aria-label="Select all managed models"
                      checked={allManagedSelected}
                      disabled={managedInventoryEntries.length === 0}
                      onChange={toggleSelectAllManaged}
                    />
                  </th>
                )}
                <th scope="col">Node</th>
                <th scope="col">Model</th>
                <th scope="col">Size</th>
                <th scope="col">Status</th>
                {manageMode && <th scope="col">Location</th>}
                <th scope="col">Action</th>
              </tr>
            </thead>
            <tbody>
              {runnableInventory.flatMap((inv) =>
                inv.files.map((f) => {
                  const engineModel = findEngineModel(inv.node_id, f.filename);
                  const isLoaded = engineModel?.status === "loaded";
                  const isLoading =
                    engineModel?.status === "loading" ||
                    (engineModel != null &&
                      busyAction === `${inv.node_id}:${engineModel.id}:load`);
                  const isUnloading =
                    engineModel != null &&
                    busyAction === `${inv.node_id}:${engineModel.id}:unload`;
                  const loName = f.filename.toLowerCase();
                  const invNode = nodeById[inv.node_id];
                  const nodeEngine = invNode?.telemetry?.engine;
                  const engineLabelMap: Record<string, string> = {
                    ollama: "Ollama",
                    "mlx-lm": "MLX",
                    strata: "Strata",
                    openai: "OpenAI-Compatible",
                    "llama-server": invNode?.telemetry?.strata_installed
                      ? "llama.cpp / Strata"
                      : "llama.cpp"
                  };
                  const engineTag =
                    f.format === "mlx"
                      ? "MLX"
                      : loName.endsWith(".strata")
                        ? "Strata"
                        : (nodeEngine && engineLabelMap[nodeEngine]) || "llama.cpp";
                  const caps =
                    f.capabilities && f.capabilities.length > 0
                      ? f.capabilities
                      : (engineModel?.capabilities ?? []);
                  const selKey = `${inv.node_id}\0${f.filename}`;

                  return (
                    <tr key={`${inv.node_id}:${f.path}`}>
                      {manageMode && (
                        <td>
                          {f.managed ? (
                            <input
                              type="checkbox"
                              aria-label={`Select ${f.filename} on ${inv.node_id}`}
                              checked={Boolean(selectedModels[selKey])}
                              onChange={(e) =>
                                setSelectedModels((prev) => ({
                                  ...prev,
                                  [selKey]: e.target.checked
                                }))
                              }
                            />
                          ) : (
                            <span className="muted" title="Read-only HF cache">—</span>
                          )}
                        </td>
                      )}
                      <th scope="row">
                        <span className="node-tag">{inv.node_id}</span>
                      </th>
                      <td>
                        {(() => {
                          const parsed = parseModelDisplayMeta(f.filename);
                          return (
                            <div className="model-cell">
                              <div className="model-cell__head">
                                <span
                                  className="model-cell__title"
                                  title={`${f.filename}${f.managed ? ` — ${inv.storage_path}` : f.source_label ? ` — ${f.source_label}` : ""}`}
                                >
                                  {truncateMiddle(parsed.title, 48)}
                                </span>
                                {parsed.quant && (
                                  <span className="model-cell__quant">{parsed.quant}</span>
                                )}
                              </div>
                              <div className="model-cell__sub">
                                <span className="model-cell__engine">{engineTag}</span>
                                {caps.slice(0, 4).map((cap) => (
                                  <span
                                    key={cap}
                                    className={`cap-tag ${
                                      cap === "vision"
                                        ? "cap-tag--accent"
                                        : cap === "uncen"
                                          ? "cap-tag--warn"
                                          : cap === "image-gen" || cap === "video-gen"
                                            ? "cap-tag--ok"
                                            : ""
                                    }`}
                                  >
                                    {cap}
                                  </span>
                                ))}
                                {!manageMode && !f.managed && (
                                  <span className="model-cell__source">
                                    · {f.source_label || "External"}
                                  </span>
                                )}
                              </div>
                            </div>
                          );
                        })()}
                        {(f.shard_count ?? 1) > 1 && (() => {
                          const shardKey = `${inv.node_id}:${f.filename}`;
                          const shardsOpen = Boolean(expandedShards[shardKey]);
                          const shardList =
                            f.shards && f.shards.length > 0
                              ? f.shards
                              : (f.shard_files ?? []).map((sf) => ({ filename: sf, size_gb: 0 }));
                          return (
                            <>
                              <button
                                type="button"
                                className={`shard-toggle ${f.incomplete_shards ? "shard-toggle--warn" : ""}`}
                                aria-expanded={shardsOpen}
                                title={
                                  f.incomplete_shards
                                    ? `Missing shards: ${f.shards_present ?? 0}/${f.shard_count} present`
                                    : "Show shard filenames and sizes"
                                }
                                onClick={() =>
                                  setExpandedShards((prev) => ({
                                    ...prev,
                                    [shardKey]: !prev[shardKey]
                                  }))
                                }
                              >
                                {shardsOpen ? (
                                  <ChevronDown size={11} aria-hidden="true" />
                                ) : (
                                  <ChevronRight size={11} aria-hidden="true" />
                                )}
                                {f.incomplete_shards
                                  ? `Incomplete (${f.shards_present ?? 0}/${f.shard_count})`
                                  : `${f.shard_count} shards`}
                              </button>
                              {shardsOpen && shardList.length > 0 && (
                                <div className="shard-list">
                                  {shardList.map((sh) => (
                                    <div key={sh.filename} className="shard-list__row">
                                      <code className="code-truncate" title={sh.filename}>
                                        {truncateMiddle(sh.filename, 48)}
                                      </code>
                                      {sh.size_gb > 0 && (
                                        <span className="shard-list__size">
                                          {sh.size_gb.toFixed(2)} GB
                                        </span>
                                      )}
                                    </div>
                                  ))}
                                  <div className="shard-list__total">
                                    <span>
                                      {f.shards_present ?? shardList.length}/{f.shard_count} shards
                                    </span>
                                    <strong>{f.size_gb.toFixed(2)} GB total</strong>
                                  </div>
                                </div>
                              )}
                            </>
                          );
                        })()}
                      </td>
                      <td className="model-cell__size">{f.size_gb} GB</td>
                      <td>
                        {engineModel ? (
                          <div className="model-status-stack">
                            <span
                              className={`model-status ${
                                isLoaded
                                  ? "model-status--loaded"
                                  : isLoading
                                    ? engineModel.loading_stalled
                                      ? "model-status--stalled"
                                      : "model-status--loading"
                                    : "model-status--idle"
                              }`}
                              title={
                                engineModel.loading_stalled
                                  ? "Model has been stuck loading past the watchdog timeout"
                                  : undefined
                              }
                            >
                              <span className="model-status__dot" aria-hidden="true" />
                              {isLoading
                                ? engineModel.loading_stalled
                                  ? "Stalled"
                                  : engineModel.loading_since_ts
                                    ? `Loading ${Math.max(1, Math.round(Date.now() / 1000 - engineModel.loading_since_ts))}s`
                                    : "Loading…"
                                : isLoaded
                                  ? "Loaded"
                                  : "Unloaded"}
                            </span>
                            {isLoaded && engineModel.last_load_ms != null && (
                              <span className="model-load-badge">
                                {(engineModel.last_load_ms / 1000).toFixed(1)}s
                                {engineModel.last_load_kind ? ` ${engineModel.last_load_kind}` : ""}
                              </span>
                            )}
                          </div>
                        ) : (
                          <span
                            className="model-status model-status--idle"
                            title={
                              f.is_component
                                ? "Sidecar/component file used by a parent model"
                                : "File is on disk"
                            }
                          >
                            <span className="model-status__dot" aria-hidden="true" />
                            {f.is_component ? "Component" : "On disk"}
                          </span>
                        )}
                      </td>
                      {manageMode && (
                        <td className="muted model-cell__loc" title={f.managed ? inv.storage_path : f.source_label || "External (read-only)"}>
                          {f.managed
                            ? inv.storage_path
                            : f.source_label || "External (read-only)"}
                        </td>
                      )}
                      <td>
                        <div className="row-actions">
                          {engineModel && !f.is_component && (
                            <>
                              <button
                                type="button"
                                className={`btn btn--sm ${isLoaded || isLoading ? "" : "btn--accent"}`}
                                disabled={
                                  Boolean(
                                    engineModel != null &&
                                      (busyAction === `${inv.node_id}:${engineModel.id}:load` ||
                                        busyAction === `${inv.node_id}:${engineModel.id}:unload`)
                                  ) || Boolean(f.incomplete_shards)
                                }
                                title={
                                  f.incomplete_shards
                                    ? "Cannot load incomplete sharded GGUF — delete and re-pull"
                                    : isLoading
                                      ? "Engine reported status: loading — click to cancel/unload"
                                      : undefined
                                }
                                onClick={() =>
                                  void onModelAction(
                                    inv.node_id,
                                    engineModel.id,
                                    isLoaded || isLoading ? "unload" : "load"
                                  )
                                }
                              >
                                {(busyAction === `${inv.node_id}:${engineModel.id}:load` ||
                                  isUnloading) ? (
                                  <>
                                    <Loader2 size={12} className="spin" aria-hidden="true" />{" "}
                                    {isUnloading ? "Unloading…" : "Loading…"}
                                  </>
                                ) : isLoading ? (
                                  <>
                                    <Square size={11} aria-hidden="true" /> Cancel
                                  </>
                                ) : isLoaded ? (
                                  <>
                                    <Square size={11} aria-hidden="true" /> Unload
                                  </>
                                ) : (
                                  <>
                                    <Play size={11} aria-hidden="true" /> Load
                                  </>
                                )}
                              </button>
                              {manageMode && (
                                <button
                                  type="button"
                                  className="btn btn--sm"
                                  title="Update aliases pointing to this node"
                                  onClick={() => openAssignAliasesDialog(inv.node_id, engineModel.id)}
                                >
                                  <Tag size={11} aria-hidden="true" /> Aliases
                                </button>
                              )}
                            </>
                          )}
                          {manageMode && f.managed ? (
                            <button
                              type="button"
                              className="btn btn--sm btn--danger"
                              onClick={() => deleteGguf(inv.node_id, f.filename)}
                            >
                              <Trash2 size={12} aria-hidden="true" /> Delete
                            </button>
                          ) : (
                            !engineModel && (
                              <span
                                className="muted"
                                title={
                                  f.managed
                                    ? "Inference engine is offline or indexing this model"
                                    : undefined
                                }
                              >
                                {f.managed ? "engine offline" : "external"}
                              </span>
                            )
                          )}
                        </div>
                      </td>
                    </tr>
                  );
                })
              )}
              {runnableInventory.every((inv) => inv.files.length === 0) && (
                <tr>
                  <td colSpan={manageMode ? 7 : 5} className="muted empty-cell">
                    {inventoryLoading ? "Loading models…" : "No models on disk."}
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>

        {componentEntries.length > 0 && (
          <details className="components-disclosure" open={manageMode || undefined}>
            <summary className="components-disclosure__summary">
              <span>Model Components &amp; Projectors ({componentEntries.length})</span>
              <span className="muted">
                Sidecar vision projectors (mmproj), text encoders, and VAEs auto-paired by engines
              </span>
            </summary>
            <div className="table-wrapper table-wrapper--fit">
              <table className="data-table components-table">
                <thead>
                  <tr>
                    <th scope="col">Node</th>
                    <th scope="col">Component</th>
                    <th scope="col">Size</th>
                    <th scope="col">{manageMode ? "Action" : "Source"}</th>
                  </tr>
                </thead>
                <tbody>
                  {componentEntries.map(({ nodeId, storagePath, file: cf }) => (
                    <tr key={`${nodeId}:${cf.path}`}>
                      <th scope="row">
                        <span className="node-tag">{nodeId}</span>
                      </th>
                      <td>
                        <code className="code-truncate" title={cf.filename}>
                          {truncateMiddle(cf.filename, 56)}
                        </code>
                      </td>
                      <td className="model-cell__size">{cf.size_gb} GB</td>
                      <td className="muted">
                        {manageMode && cf.managed ? (
                          <button
                            type="button"
                            className="btn btn--sm btn--danger"
                            onClick={() => deleteGguf(nodeId, cf.filename)}
                          >
                            <Trash2 size={12} aria-hidden="true" /> Delete
                          </button>
                        ) : cf.managed ? (
                          <span title={storagePath}>Paired sidecar</span>
                        ) : (
                          cf.source_label || "External"
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </details>
        )}
      </section>

      <HfCatalogPane
        nodes={nodes}
        inventory={inventory}
        busyAction={busyAction}
        searchFormat={searchFormat}
        onFormatChange={(nextFmt) => {
          setSearchFormat(nextFmt);
          setSelectedRepo(null);
          setRepoDetailsMap({});
          if (nextFmt === "strata" || repos.length > 0 || query.trim().length >= 2) {
            void executeHfSearch(query, sortBy, sortDesc, nextFmt);
          }
        }}
        targetNode={targetNode}
        onTargetNodeChange={(nextId) => {
          setTargetNode(nextId);
          setTargetGpu("all");
          const nextNode = nodes.find((n) => n.node_id === nextId);
          if (nextNode?.telemetry?.engine === "mlx-lm") {
            setSearchFormat("mlx");
          }
        }}
        targetGpu={targetGpu}
        onTargetGpuChange={setTargetGpu}
        selectedNodeObj={selectedNodeObj}
        selectedNodeGpus={selectedNodeGpus}
        fitSwitchId={fitSwitchId}
        onlyFitting={onlyFitting}
        selectedBudgetGb={selectedBudgetGb}
        onOnlyFittingToggle={handleOnlyFittingToggle}
        selectedStrataPath={selectedStrataPath}
        onSelectedStrataPathChange={setSelectedStrataPath}
        onAssignAliases={openAssignAliasesDialog}
        onStatusRefresh={onStatusRefresh}
        onConfirm={onConfirm}
        query={query}
        onQueryChange={setQuery}
        sortBy={sortBy}
        sortDesc={sortDesc}
        searching={searching}
        onSearchSubmit={searchHf}
        onClearResults={() => {
          setRepos([]);
          setSelectedRepo(null);
          setSortStatusText("");
        }}
        onSortChange={handleSortChange}
        onDirectionToggle={handleDirectionToggle}
        downloadNotice={downloadNotice}
        sortStatusText={sortStatusText}
        sortedRepos={sortedRepos}
        visibleRepos={visibleRepos}
        selectedTargetLabel={selectedTargetLabel}
        listRef={listRef}
        selectedRepo={selectedRepo}
        onInspectRepo={inspectRepo}
        onCollapseRepo={() => setSelectedRepo(null)}
        repoFitsSelected={repoFitsSelected}
        repoMinSizeGb={repoMinSizeGb}
        repoDetailsMap={repoDetailsMap}
        filterGgufList={filterGgufList}
        loadingFiles={loadingFiles}
        descExpanded={descExpanded}
        onToggleDescExpanded={() => setDescExpanded((v) => !v)}
        fitFilter={fitFilter}
        onFitFilterChange={setFitFilter}
        nodeNameById={nodeNameById}
        startingPulls={startingPulls}
        allDownloads={allDownloads}
        onDiskByNode={onDiskByNode}
        findEngineModel={findEngineModel}
        onOpenDownloads={() => setDownloadsOpen(true)}
        onModelAction={onModelAction}
        onPullGguf={pullGguf}
      />

      <section className="panel" aria-labelledby={aliasCaptionId}>
        <div className="panel-head">
          <h2 id={aliasCaptionId}>Aliases</h2>
          <div className="row-actions">
            <button
              type="button"
              className={`btn btn--sm ${aliasManageMode ? "btn--accent" : ""}`}
              aria-pressed={aliasManageMode}
              title={aliasManageMode ? "Done managing aliases" : "Manage aliases (edit, reset, delete)"}
              onClick={() => setAliasManageMode((prev) => !prev)}
            >
              <Settings size={12} aria-hidden="true" /> {aliasManageMode ? "Done" : "Manage"}
            </button>
            {deletedAliases.length > 0 && (
              <button
                type="button"
                className="btn btn--sm"
                disabled={recomputingAliases}
                onClick={() => void restoreDefaultAliases()}
                title={`Restore deleted default aliases: ${deletedAliases.join(", ")}`}
              >
                <RotateCcw size={12} aria-hidden="true" /> Restore Defaults ({deletedAliases.length})
              </button>
            )}
            <button
              type="button"
              className="btn btn--sm"
              disabled={recomputingAliases}
              onClick={() => void recomputeAutoAliases()}
              title="Re-score models across all online nodes and update auto-managed aliases"
            >
              <RotateCcw size={12} className={recomputingAliases ? "spin" : ""} aria-hidden="true" />{" "}
              Recompute Auto
            </button>
            <button type="button" className="btn btn--sm btn--accent" onClick={() => openAliasDialog()}>
              <Plus size={12} aria-hidden="true" /> Add Alias
            </button>
          </div>
        </div>
        {aliasNotice && (
          <p className="muted" style={{ marginTop: 0, marginBottom: "0.5rem", fontSize: "0.8rem" }}>
            {aliasNotice}
          </p>
        )}

        <div
          tabIndex={0}
          role="region"
          aria-labelledby={aliasCaptionId}
          className="table-wrapper table-wrapper--fit"
        >
          <table className={`data-table ${aliasManageMode ? "aliases-edit-table" : "aliases-table"}`}>
            <colgroup>
              <col className="col-alias" />
              <col className="col-targets" />
              {aliasManageMode && <col className="col-actions" />}
            </colgroup>
            <thead>
              <tr>
                <th scope="col">Alias</th>
                <th scope="col">Routing Targets</th>
                {aliasManageMode && <th scope="col">Actions</th>}
              </tr>
            </thead>
            <tbody>
              {sortedAliases.length === 0 ? (
                <tr>
                  <td colSpan={aliasManageMode ? 3 : 2} className="muted empty-cell">
                    No model aliases configured.
                  </td>
                </tr>
              ) : (
                sortedAliases.map((a) => {
                const isAuto = a.managed_by === "auto";
                const isCanonical = ["fast", "heavy", "coder", "vision", "reasoning", "embed"].includes(
                  a.alias
                );
                const showKind = a.task_kind !== a.alias;
                const reasonText = [
                  a.auto_score != null ? `${a.auto_score.toFixed(1)} pts` : "",
                  a.auto_reason ?? ""
                ]
                  .filter(Boolean)
                  .join(" · ");
                return (
                  <tr key={a.alias}>
                    <th scope="row">
                      <div className="alias-cell__top">
                        <span className="alias-name">{a.alias}</span>
                        {showKind && <span className="alias-kind">· {a.task_kind}</span>}
                        {isAuto ? (
                          <span className="alias-mode alias-mode--auto">
                            <span className="alias-mode__dot" aria-hidden="true" />
                            Auto
                          </span>
                        ) : (
                          <span className="pill">Manual</span>
                        )}
                      </div>
                      {isAuto && reasonText && (
                        <div className="alias-reason" title={reasonText}>
                          {reasonText}
                        </div>
                      )}
                    </th>
                    <td>
                      <div className="target-stack">
                        <div className="target-row">
                          <span className="node-tag">{a.primary_node}</span>
                          <code className="code-truncate alias-model" title={a.primary_model}>
                            {truncateMiddle(a.primary_model, aliasManageMode ? 54 : 72)}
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
                              {truncateMiddle(a.fallback_model, aliasManageMode ? 50 : 68)}
                            </code>
                          </div>
                        )}
                      </div>
                    </td>
                    {aliasManageMode && (
                      <td>
                        <div className="row-actions">
                          <button type="button" className="btn btn--sm" onClick={() => openAliasDialog(a)}>
                            Edit
                          </button>
                          {!isAuto && isCanonical && (
                            <button
                              type="button"
                              className="btn btn--sm"
                              title="Release manual pin and let Splitch auto-manage this alias"
                              onClick={() => void resetAliasToAuto(a.alias)}
                            >
                              <RotateCcw size={11} aria-hidden="true" /> Reset
                            </button>
                          )}
                          <button
                            type="button"
                            className="btn btn--sm btn--danger"
                            aria-label={`Delete alias ${a.alias}`}
                            onClick={() => deleteAlias(a.alias)}
                          >
                            <Trash2 size={12} aria-hidden="true" />
                          </button>
                        </div>
                      </td>
                    )}
                  </tr>
                );
              })
              )}
            </tbody>
          </table>
        </div>
      </section>

      <AliasEditorDialog
        dialogRef={aliasDialogRef}
        titleId={aliasDialogTitleId}
        nodes={nodes}
        aliases={aliases}
        inventory={inventory}
        editAlias={editAlias}
        setEditAlias={setEditAlias}
        onSubmit={saveAlias}
      />

      <DownloadsDock
        visibleDownloads={visibleDownloads}
        downloadsOpen={downloadsOpen}
        onToggleOpen={() => setDownloadsOpen((v) => !v)}
        activeDownloads={activeDownloads}
        finishedDownloadCount={finishedDownloadCount}
        onClearFinished={clearFinishedDownloads}
        findEngineModel={findEngineModel}
        busyAction={busyAction}
        onAssignAliases={openAssignAliasesDialog}
        onModelAction={onModelAction}
      />

      <AssignAliasesDialog
        dialogRef={assignDialogRef}
        titleId={assignDialogTitleId}
        assignTarget={assignTarget}
        aliases={aliases}
        assignSelected={assignSelected}
        setAssignSelected={setAssignSelected}
        assignSaving={assignSaving}
        onSubmit={applyAssignAliases}
      />
    </div>
  );
}
