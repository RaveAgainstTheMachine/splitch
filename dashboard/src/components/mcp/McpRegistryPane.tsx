import type { FormEvent } from "react";
import { Download, ExternalLink, FileJson, Hammer, Search, Settings2, Sparkles } from "lucide-react";
import type { McpRegistryResult } from "../../types";
import { classifyClientMcpEgress } from "../../utils/mcp";
import { MCP_PRESETS, type DialogMode, type McpPreset } from "./mcpPresets";

export interface McpRegistryPaneProps {
  installedIds: Set<string>;
  searchQuery: string;
  onSearchQueryChange: (q: string) => void;
  searchSource: "all" | "official" | "npm";
  onSearchSourceChange: (src: "all" | "official" | "npm") => void;
  searching: boolean;
  searchResults: McpRegistryResult[];
  onSearchSubmit: (e: FormEvent) => void | Promise<void>;
  onOpenEditor: (mode: DialogMode) => void;
  onOpenBuildMode: () => void;
  onInstallRegistryResult: (item: McpRegistryResult) => void;
  onOpenPresetDialog: (preset: McpPreset) => void;
}

export function McpRegistryPane({
  installedIds,
  searchQuery,
  onSearchQueryChange,
  searchSource,
  onSearchSourceChange,
  searching,
  searchResults,
  onSearchSubmit,
  onOpenEditor,
  onOpenBuildMode,
  onInstallRegistryResult,
  onOpenPresetDialog
}: McpRegistryPaneProps) {
  return (
    <section className="panel">
      <div className="panel-head">
        <h2>
          <Sparkles size={14} aria-hidden="true" /> MCP Catalog
        </h2>
        <div className="row-actions">
          <button type="button" className="btn btn--sm" onClick={() => onOpenEditor("json")}>
            <FileJson size={12} aria-hidden="true" /> Paste JSON
          </button>
          <button type="button" className="btn btn--sm btn--accent" onClick={onOpenBuildMode}>
            <Hammer size={12} aria-hidden="true" /> Build Python
          </button>
          <button type="button" className="btn btn--sm" onClick={() => onOpenEditor("manual")}>
            <Settings2 size={12} aria-hidden="true" /> Manual
          </button>
        </div>
      </div>

      <form className="hf-controls" onSubmit={onSearchSubmit}>
        <input
          type="search"
          value={searchQuery}
          onChange={(e) => onSearchQueryChange(e.target.value)}
          placeholder="Search MCP registry or npm…"
          aria-label="Search MCP registries"
        />
        <select
          aria-label="MCP search source"
          value={searchSource}
          onChange={(e) => onSearchSourceChange(e.target.value as "all" | "official" | "npm")}
        >
          <option value="all">All (Official + npm)</option>
          <option value="official">Official MCP Registry</option>
          <option value="npm">npm Packages</option>
        </select>
        <button type="submit" className="btn btn--accent" disabled={searching}>
          <Search size={14} aria-hidden="true" />
          {searching ? "Searching..." : "Search MCP"}
        </button>
      </form>

      {searchResults.length > 0 && (
        <div className="hf-results">
          <div className="hf-results__meta muted">
            {searchResults.length} MCP servers from{" "}
            {searchSource === "all"
              ? "Official Registry + npm"
              : searchSource === "official"
                ? "registry.modelcontextprotocol.io"
                : "npm"}
          </div>
          <div className="hf-grid">
            {searchResults.map((item) => {
              const added = installedIds.has(item.id);
              const reqEnvCount = item.env_vars.filter((v) => v.is_required).length;
              const egress = classifyClientMcpEgress({
                transport: item.transport,
                command: item.command,
                args: item.args,
                url: item.url,
                envKeys: item.env_vars.map((v) => v.name)
              });
              return (
                <article key={`${item.source}:${item.registry_name}`} className="repo-card">
                  <div className="discovery-card">
                    <div className="repo-card__top">
                      <span className="repo-card__owner">{item.registry_name}</span>
                      <span className="repo-card__top-badges">
                        <span
                          className={`pill ${egress.kind === "local" ? "pill--ok" : "pill--warn"}`}
                          title={
                            egress.kind === "local"
                              ? "Installs & executes locally via stdio"
                              : `External data egress (${egress.target})`
                          }
                        >
                          {egress.kind === "local"
                            ? "LOCAL STDIO"
                            : egress.kind === "external_api"
                              ? "EXTERNAL API"
                              : "REMOTE MCP"}
                        </span>
                        {item.version && <span className="pill">v{item.version}</span>}
                      </span>
                    </div>
                    <p className="discovery-card__desc">
                      {item.description || "No description provided."}
                    </p>
                    <div className="repo-card__tags">
                      <code className="filename-ellipsis">
                        <span>
                          {item.transport === "stdio"
                            ? `${item.command ?? ""} ${item.args.join(" ")}`.trim()
                            : (item.url ?? "")}
                        </span>
                      </code>
                      {reqEnvCount > 0 && (
                        <span className="pill pill--warn">{reqEnvCount} env req</span>
                      )}
                    </div>
                    <div className="discovery-card__foot">
                      <div className="row-actions">
                        {item.downloads_weekly !== null && (
                          <span className="stat-chip muted">
                            <Download size={11} aria-hidden="true" />{" "}
                            {item.downloads_weekly.toLocaleString()}/wk
                          </span>
                        )}
                        {(item.repo_url || item.website_url) && (
                          <a
                            href={item.repo_url || item.website_url || "#"}
                            target="_blank"
                            rel="noreferrer"
                            className="btn btn--sm btn--ghost"
                            aria-label={`Open ${item.registry_name}`}
                          >
                            <ExternalLink size={12} aria-hidden="true" />
                          </a>
                        )}
                      </div>
                      <button
                        type="button"
                        className={`btn btn--sm ${added ? "" : "btn--accent"}`}
                        onClick={() => onInstallRegistryResult(item)}
                      >
                        {added ? "Reconfigure" : "Install"}
                      </button>
                    </div>
                  </div>
                </article>
              );
            })}
          </div>
        </div>
      )}

      <div className="muted" style={{ fontSize: "0.76rem" }}>
        Presets
      </div>
      <div className="preset-grid">
        {MCP_PRESETS.map((p) => {
          const added = installedIds.has(p.id);
          const egress = classifyClientMcpEgress({
            transport: p.transport,
            command: p.command,
            args: p.args,
            url: p.url,
            envKeys: (p.fields ?? []).filter((f) => f.target === "env").map((f) => f.key)
          });
          return (
            <article key={p.id} className="preset-card">
              <button
                type="button"
                className="preset-card__btn"
                onClick={() => onOpenPresetDialog(p)}
              >
                <span className="preset-card__head">
                  <strong>{p.name}</strong>
                  <span
                    className={`pill ${
                      added ? "pill--ok" : egress.kind === "local" ? "pill--ok" : "pill--warn"
                    }`}
                  >
                    {added
                      ? "ADDED"
                      : egress.kind === "local"
                        ? "local stdio"
                        : egress.kind === "external_api"
                          ? "ext API"
                          : "remote"}
                  </span>
                </span>
                <span className="muted">{p.description}</span>
              </button>
            </article>
          );
        })}
      </div>
    </section>
  );
}
