export type DialogMode = "preset" | "json" | "build" | "manual";

export interface McpPreset {
  id: string;
  name: string;
  description: string;
  transport: "stdio" | "http" | "sse";
  scope: string;
  command?: string;
  args: string[];
  url?: string;
  fields?: Array<{
    key: string;
    label: string;
    placeholder: string;
    target: "arg" | "env" | "url";
    argPrefix?: string;
    required?: boolean;
  }>;
}

export const MCP_PRESETS: McpPreset[] = [
  {
    id: "graphify",
    name: "Graphify AST Graph",
    description: "Local tree-sitter AST graph",
    transport: "stdio",
    scope: "shared",
    command: "sh",
    args: [
      "-c",
      'W="${GRAPHIFY_WORKSPACE:-${1:-.}}"; G="$W/graphify-out/graph.json"; [ -f "$G" ] || uvx --from "graphifyy[mcp]" graphify update "$W" >&2; exec uvx --from "graphifyy[mcp]" python -m graphify.serve "$G"',
      "--"
    ],
    fields: [
      {
        key: "workspace",
        label: "Repository Path",
        placeholder: "/path/to/repo",
        target: "arg",
        required: false
      }
    ]
  },
  {
    id: "fetch",
    name: "Web Fetch",
    description: "Fetch web pages & convert HTML to markdown",
    transport: "stdio",
    scope: "shared",
    command: "uvx",
    args: ["mcp-server-fetch"]
  },
  {
    id: "filesystem",
    name: "Filesystem",
    description: "Read/write files scoped to a directory",
    transport: "stdio",
    scope: "shared",
    command: "npx",
    args: ["-y", "@modelcontextprotocol/server-filesystem"],
    fields: [
      {
        key: "dir",
        label: "Allowed Directory Path",
        placeholder: "/path/to/workspace",
        target: "arg",
        required: true
      }
    ]
  },
  {
    id: "git",
    name: "Git Repo",
    description: "Inspect status, diffs, logs & branches",
    transport: "stdio",
    scope: "shared",
    command: "uvx",
    args: ["mcp-server-git"],
    fields: [
      {
        key: "repo",
        label: "Repository Path",
        placeholder: "/path/to/git/repo",
        target: "arg",
        argPrefix: "--repository",
        required: true
      }
    ]
  },
  {
    id: "github",
    name: "GitHub",
    description: "Issues, PRs, code search & repo ops",
    transport: "stdio",
    scope: "shared",
    command: "npx",
    args: ["-y", "@modelcontextprotocol/server-github"],
    fields: [
      {
        key: "GITHUB_PERSONAL_ACCESS_TOKEN",
        label: "GitHub Personal Access Token",
        placeholder: "ghp_...",
        target: "env",
        required: true
      }
    ]
  },
  {
    id: "context7",
    name: "Context7 Docs",
    description: "Up-to-date library & framework docs",
    transport: "stdio",
    scope: "shared",
    command: "npx",
    args: ["-y", "@upstash/context7-mcp@latest"]
  },
  {
    id: "playwright",
    name: "Playwright Browser",
    description: "Headless/live browser automation & inspection",
    transport: "stdio",
    scope: "shared",
    command: "npx",
    args: ["-y", "@playwright/mcp@latest"]
  },
  {
    id: "memory",
    name: "Memory Graph",
    description: "Persistent entity/relation memory across chats",
    transport: "stdio",
    scope: "shared",
    command: "npx",
    args: ["-y", "@modelcontextprotocol/server-memory"]
  },
  {
    id: "sqlite",
    name: "SQLite DB",
    description: "Query & inspect a local SQLite database",
    transport: "stdio",
    scope: "shared",
    command: "uvx",
    args: ["mcp-server-sqlite"],
    fields: [
      {
        key: "db",
        label: "SQLite File Path",
        placeholder: "/path/to/database.db",
        target: "arg",
        argPrefix: "--db-path",
        required: true
      }
    ]
  },
  {
    id: "remote-http",
    name: "Remote HTTP MCP",
    description: "Connect to any Streamable HTTP / LAN MCP endpoint",
    transport: "http",
    scope: "shared",
    args: [],
    fields: [
      {
        key: "url",
        label: "MCP Endpoint URL",
        placeholder: "http://localhost:8900/mcp",
        target: "url",
        required: true
      }
    ]
  }
];
