import type { NodeStatus } from "../../types";

export type EngineModel = NonNullable<NodeStatus["telemetry"]>["models"][number];

export type SortKey =
  | "downloads"
  | "trendingScore"
  | "likes"
  | "lastModified"
  | "createdAt"
  | "gguf_count";

export const SORT_LABELS: Record<SortKey, string> = {
  downloads: "Popularity (Downloads)",
  trendingScore: "Trending",
  likes: "Most Liked",
  lastModified: "Recently Updated",
  createdAt: "Newest Released",
  gguf_count: "Most GGUF Quants"
};

export function fmtCompact(n: number): string {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}k`;
  return String(n);
}

export function fmtContextLen(ctx: number | null | undefined): string | null {
  if (!ctx || ctx <= 0) return null;
  if (ctx >= 1_048_576) return `${Math.round(ctx / 1_048_576)}M ctx`;
  if (ctx >= 1024) return `${Math.round(ctx / 1024)}K ctx`;
  return `${ctx} ctx`;
}

export function nodeBudgetGb(node: NodeStatus | undefined, gpuSelection = "all"): number {
  const t = node?.telemetry;
  if (!t) return 0;
  const gpus = t.gpus ?? [];
  if (gpuSelection !== "all" && gpus.length > 0) {
    const idx = Number(gpuSelection);
    const gpu = gpus.find((g) => g.index === idx);
    if (gpu && gpu.vram_total_mb > 0) {
      return Number(((gpu.vram_total_mb / 1024) * 0.88).toFixed(2));
    }
  }
  if (t.vram_total_mb > 0) {
    return Number(((t.vram_total_mb / 1024) * 0.88).toFixed(2));
  }
  if (t.ram_total_mb > 0) {
    return Number(((t.ram_total_mb / 1024) * 0.60).toFixed(2));
  }
  return 0;
}

export function nodeStrataBudgetGb(node: NodeStatus | undefined): number {
  const t = node?.telemetry;
  if (!t) return 0;
  const vramGb = t.vram_total_mb / 1024;
  const ramGb = t.ram_total_mb / 1024;
  const ssdFreeGb = t.storage_free_gb;
  const isUnified = node?.role === "unified" || Boolean(t.gpus?.some((g) => g.is_unified));
  if (isUnified) {
    const pool = Math.max(vramGb, ramGb) * 0.85;
    return Number((ssdFreeGb > 0 ? Math.min(pool, Math.max(0, ssdFreeGb - 4)) : pool).toFixed(2));
  }
  if (vramGb >= 16 && ramGb >= 28 && ssdFreeGb > 0) {
    return Number(Math.max(0, ssdFreeGb - 4).toFixed(2));
  }
  const memPool = vramGb + ramGb;
  return Number((ssdFreeGb > 0 ? Math.min(memPool, Math.max(0, ssdFreeGb - 4)) : memPool).toFixed(2));
}

export function fmtRelativeDate(iso: string | null): string {
  if (!iso) return "—";
  const ts = Date.parse(iso);
  if (Number.isNaN(ts)) return "—";
  const diffDays = Math.floor((Date.now() - ts) / 86_400_000);
  if (diffDays <= 0) return "today";
  if (diffDays === 1) return "1d ago";
  if (diffDays < 30) return `${diffDays}d ago`;
  const months = Math.floor(diffDays / 30);
  if (months < 12) return `${months}mo ago`;
  return new Date(ts).toLocaleDateString([], { year: "numeric", month: "short" });
}

export function splitRepoId(repoId: string): { owner: string; name: string } {
  const idx = repoId.indexOf("/");
  if (idx === -1) return { owner: "", name: repoId };
  return { owner: repoId.slice(0, idx), name: repoId.slice(idx + 1) };
}

export function splitExtension(filename: string): { stem: string; ext: string } {
  const idx = filename.lastIndexOf(".");
  if (idx <= 0) return { stem: filename, ext: "" };
  return { stem: filename.slice(0, idx), ext: filename.slice(idx) };
}

export function safeExternalHref(href: string | undefined): string | undefined {
  if (!href) return undefined;
  const trimmed = href.trim();
  if (/^https?:\/\//i.test(trimmed)) return trimmed;
  return undefined;
}

export function runWithViewTransition(
  container: HTMLElement | null,
  update: () => void
) {
  const scoped = container as (HTMLElement & { startViewTransition?: (cb: () => void) => void }) | null;
  if (scoped?.startViewTransition) {
    scoped.startViewTransition(update);
  } else if (document.startViewTransition) {
    document.startViewTransition(update);
  } else {
    update();
  }
}
