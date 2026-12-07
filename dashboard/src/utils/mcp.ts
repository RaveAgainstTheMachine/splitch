const EXTERNAL_PKG_TOKENS = [
  "context7",
  "server-github",
  "server-slack",
  "server-brave",
  "tavily",
  "firecrawl",
  "exa-mcp"
];

const EXTERNAL_ENV_PREFIXES = [
  "GITHUB_",
  "BRAVE_",
  "TAVILY_",
  "OPENAI_",
  "ANTHROPIC_",
  "SLACK_",
  "NOTION_",
  "LINEAR_",
  "SENTRY_",
  "SUPABASE_",
  "CLOUDFLARE_",
  "UPSTASH_",
  "EXA_",
  "FIRECRAWL_"
];

export function classifyClientMcpEgress(opts: {
  transport: "stdio" | "http" | "sse";
  command?: string | null;
  args?: string[];
  url?: string | null;
  envKeys?: string[];
}): { kind: "local" | "external_api" | "remote_mcp"; target: string | null } {
  if (opts.transport !== "stdio") {
    const rawUrl = (opts.url ?? "").trim();
    if (!rawUrl) return { kind: "remote_mcp", target: "remote HTTP/SSE endpoint" };
    try {
      const host = new URL(rawUrl).hostname.toLowerCase();
      const isLocal =
        host === "localhost" ||
        host === "127.0.0.1" ||
        host === "::1" ||
        host.startsWith("10.") ||
        host.startsWith("192.168.") ||
        host.startsWith("100.") ||
        /^172\.(1[6-9]|2\d|3[0-1])\./.test(host) ||
        host.endsWith(".local") ||
        host.endsWith(".lan") ||
        host.endsWith(".internal");
      return isLocal ? { kind: "local", target: host } : { kind: "remote_mcp", target: host };
    } catch {
      return { kind: "remote_mcp", target: rawUrl };
    }
  }
  const cmdLine = `${opts.command ?? ""} ${(opts.args ?? []).join(" ")}`.toLowerCase();
  for (const tok of EXTERNAL_PKG_TOKENS) {
    if (cmdLine.includes(tok)) return { kind: "external_api", target: tok };
  }
  for (const k of opts.envKeys ?? []) {
    const ku = k.toUpperCase();
    if (EXTERNAL_ENV_PREFIXES.some((p) => ku.startsWith(p))) {
      return { kind: "external_api", target: ku };
    }
  }
  return { kind: "local", target: null };
}
