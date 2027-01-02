// Exact 1:1 mirror of backend/shared/models.py

export type NodeRole = "gpu" | "unified" | "cpu";
export type EngineKind = "llama-server" | "ollama" | "mlx-lm" | "strata" | "openai" | "unknown";
export type MediaEngineKind = "sd-server" | "comfyui" | "openai-images" | "jeveration" | "none";
export type MediaKind = "image" | "video";
export type JeverationTask =
  | "t2i"
  | "hed"
  | "depth"
  | "colorize"
  | "anime"
  | "ghibli"
  | "watercolor"
  | "dense";
export type GpuVendor = "nvidia" | "amd" | "intel" | "apple" | "other";

export type ModelKind = "llm" | "embed" | "image-gen" | "video-gen" | "audio" | "component";

export interface LoadedModel {
  id: string;
  status: "loaded" | "loading" | "unloaded";
  capabilities?: string[];
  verified_capabilities?: string[];
  capability_source?: "discovered" | "verified";
  size_bytes?: number | null;
  params_b?: number | null;
  quant?: string | null;
  model_kind?: ModelKind;
  is_component?: boolean;
  loading_since_ts?: number | null;
  loading_stalled?: boolean;
  last_load_ms?: number | null;
  last_load_kind?: "cold" | "warm" | null;
  downloaded_at?: number | null;
}

export interface GpuProcess {
  pid: number;
  name: string;
  vram_mb: number;
  is_llm: boolean;
  gpu_index?: number;
  gpu_bus_id?: string | null;
}

export interface GpuDevice {
  index: number;
  vendor: GpuVendor;
  name: string;
  bus_id: string | null;
  vram_total_mb: number;
  vram_used_mb: number;
  vram_free_mb: number;
  util_percent: number;
  temp_c: number | null;
  non_llm_vram_mb: number;
  is_unified: boolean;
  backend_hint: string;
}

export interface NodeTelemetry {
  node_id: string;
  role: NodeRole;
  platform: string;
  timestamp: number;
  online: boolean;
  version?: string;
  cpu_percent: number;
  ram_total_mb: number;
  ram_used_mb: number;
  ram_available_mb: number;
  gpu_name: string | null;
  vram_total_mb: number;
  vram_used_mb: number;
  vram_free_mb: number;
  gpu_util_percent: number;
  gpu_temp_c: number | null;
  gpu_processes: GpuProcess[];
  non_llm_vram_mb: number;
  gpus?: GpuDevice[];
  gpu_count?: number;
  gpu_vendors?: string[];
  recommended_backend?: string;
  storage_path: string;
  storage_mounted: boolean;
  storage_total_gb: number;
  storage_free_gb: number;
  engine: EngineKind;
  engine_healthy: boolean;
  engine_url: string;
  engine_error?: string;
  media_engine?: MediaEngineKind;
  media_healthy?: boolean;
  media_url?: string;
  media_models?: string[];
  context_length: number | null;
  tools_enabled: boolean;
  workspace_root: string;
  cmd_sandbox?: string;
  models: LoadedModel[];
  strata_installed?: boolean;
  strata_healthy?: boolean;
  strata_active_model?: string;
  strata_models?: LoadedModel[];
  mlx_installed?: boolean;
  mlx_healthy?: boolean;
  mlx_active_model?: string;
  mlx_models?: LoadedModel[];
  jeveration_healthy?: boolean;
  colibri_healthy?: boolean;
  kv_cache_keys?: string[];
  kv_slots_total?: number;
  engine_build?: string;
}

export interface NodeStatus {
  node_id: string;
  display_name: string;
  role: NodeRole;
  yield_on_gaming: boolean;
  yield_gpu_indices?: number[];
  agent_url: string;
  engine_url: string;
  media_url?: string;
  online: boolean;
  poll_failures?: number;
  poll_successes?: number;
  latency_ms: number;
  in_flight: number;
  yield_until_ts?: number;
  consecutive_failures?: number;
  circuit_open_until?: number;
  reserved_vram_mb?: number;
  active_model_slots?: Record<string, number>;
  busy_reason: string | null;
  telemetry: NodeTelemetry | null;
}

export interface AliasConfig {
  alias: string;
  task_kind: "chat" | "code" | "fim" | "embed" | "vision" | "image" | "video";
  primary_node: string;
  primary_model: string;
  fallback_node: string | null;
  fallback_model: string | null;
  managed_by?: "auto" | "manual";
  auto_score?: number | null;
  auto_reason?: string | null;
}

export interface ControlState {
  gaming_mode: boolean;
  force_node: string;
}

export interface UiThemeConfig {
  scheme: "system" | "dark" | "light";
  accent: string;
  surface: "default" | "oled" | "slate" | "charcoal";
  resolved_light: boolean;
  updated_at?: number;
}

export interface TraceEntry {
  id: string;
  timestamp: number;
  endpoint: string;
  requested_model: string;
  resolved_node: string;
  resolved_model: string;
  fallback_reason: string | null;
  status_code: number;
  stream: boolean;
  ttft_ms: number | null;
  duration_ms: number;
  prompt_tokens?: number;
  completion_tokens: number;
  tokens_per_sec: number | null;
  attempts?: number;
  est_vram_mb?: number | null;
  route_latency_ms?: number | null;
  skip_reasons?: Record<string, string>;
  owner?: string;
  error: string | null;
}

export interface ClusterEvent {
  id: string;
  timestamp: number;
  kind:
    | "gaming_yield"
    | "circuit_open"
    | "failover"
    | "node_offline"
    | "node_online"
    | "auto_aliases_updated"
    | "model_load";
  node_id: string;
  detail: string;
}

export interface TraceSummary {
  window_s: number;
  total_requests: number;
  error_count: number;
  error_rate: number;
  failover_count: number;
  failover_rate: number;
  ttft_p50_ms: number | null;
  ttft_p95_ms: number | null;
  avg_tps: number | null;
  total_completion_tokens: number;
  total_prompt_tokens: number;
  by_node: Record<string, { requests: number; errors: number; tokens: number; avg_tps: number | null }>;
  by_model: Record<string, { requests: number; errors: number; tokens: number; avg_tps: number | null }>;
  recent_events: ClusterEvent[];
}

export interface ComponentUpdateInfo {
  id: string;
  name: string;
  kind: "engine" | "runtime";
  current_version: string;
  latest_version: string;
  update_available: boolean;
  managed: boolean;
  release_url: string;
}

export interface UpdateSummary {
  update_available: boolean;
  behind_count: number;
  local_sha: string;
  remote_sha: string;
  remote_version?: string;
  checked_at: number;
  engine_update_available: boolean;
  runtime_update_available?: boolean;
  engine_backend_mismatch?: boolean;
  installed_engine_backend?: string;
  recommended_engine_backend?: string;
  latest_llama_tag: string;
  component_updates?: ComponentUpdateInfo[];
}

export interface DashboardSnapshot {
  version: string;
  uptime_s: number;
  control: ControlState;
  theme?: UiThemeConfig;
  nodes: NodeStatus[];
  aliases: AliasConfig[];
  deleted_aliases?: string[];
  traces: TraceEntry[];
  update_summary?: UpdateSummary | null;
}

export interface ModelShardInfo {
  filename: string;
  size_gb: number;
}

export interface LocalModelFile {
  filename: string;
  path: string;
  size_gb: number;
  managed: boolean;
  format?: "gguf" | "mlx";
  shard_count?: number;
  shards_present?: number;
  incomplete_shards?: boolean;
  shard_files?: string[];
  shards?: ModelShardInfo[];
  capabilities?: string[];
  verified_capabilities?: string[];
  capability_source?: "discovered" | "verified";
  model_kind?: ModelKind;
  is_component?: boolean;
  params_b?: number | null;
  quant?: string | null;
  source_label?: string | null;
}

export interface DownloadJob {
  id: string;
  node_id: string;
  repo_id: string;
  filename: string;
  status: "downloading" | "completed" | "failed";
  downloaded_bytes: number;
  total_bytes: number;
  percent: number;
  speed_bytes_per_sec?: number;
  protocol?: string;
  error: string | null;
}

export interface NodeModelInventory {
  node_id: string;
  storage_path: string;
  files: LocalModelFile[];
  downloads: DownloadJob[];
}

export interface HfRepoResult {
  repo_id: string;
  downloads: number;
  likes: number;
  trending_score: number;
  last_modified: string | null;
  created_at: string | null;
  pipeline_tag: string | null;
  license: string | null;
  param_size: string | null;
  parameters_b?: number | null;
  architecture?: string | null;
  context_length?: number | null;
  est_min_gb?: number | null;
  est_q4_gb?: number | null;
  fits_nodes?: string[];
  gguf_count: number;
  gated: boolean;
  capabilities: string[];
}

export interface HfGgufFile {
  filename: string;
  size_bytes: number;
  size_gb: number;
  quant: string;
  fits_nodes: string[];
  fits_single_gpu_nodes?: string[];
  fits_multi_gpu_nodes?: string[];
  shard_count?: number;
  shard_files?: string[];
  shards?: ModelShardInfo[];
  mmproj_filename?: string | null;
  mmproj_size_gb?: number | null;
}

export interface HfRepoDetails {
  repo_id: string;
  description: string;
  description_truncated: boolean;
  base_model: string | null;
  architecture: string | null;
  context_length: number | null;
  parameters_b: number | null;
  license: string | null;
  tags: string[];
  files: HfGgufFile[];
}

export interface SkillItem {
  id: string;
  name: string;
  description: string;
  enabled: boolean;
  content: string;
  source_url: string | null;
  updated_at: number;
  risk_level?: "none" | "medium" | "high" | "critical";
  risk_count?: number;
}

export interface SecurityFinding {
  severity: "critical" | "high" | "medium" | "low";
  category: "cve" | "mcp" | "skill" | "binary";
  target: string;
  title: string;
  detail: string;
  remediation: string;
  advisory_id?: string | null;
  advisory_url?: string | null;
}

export interface SecurityAuditReport {
  scanned_at: number;
  include_cve: boolean;
  osv_status: "ok" | "offline" | "skipped";
  packages_checked: number;
  mcp_checked: number;
  skills_checked: number;
  binaries_checked: number;
  critical_count: number;
  high_count: number;
  medium_count: number;
  low_count: number;
  findings: SecurityFinding[];
}

export interface SyncResult {
  node_id: string;
  ok: boolean;
  synced_count: number;
  paths: string[];
  error: string | null;
}

export interface McpServerConfig {
  id: string;
  name: string;
  description: string;
  transport: "stdio" | "http" | "sse";
  scope: string;
  enabled: boolean;
  command: string | null;
  args: string[];
  url: string | null;
  env: Record<string, string>;
  egress?: "local" | "external_api" | "remote_mcp";
  egress_target?: string | null;
}

export interface ScopeRule {
  skills: string[];
  mcps: string[];
}

export interface ScopedExtensionsConfig {
  global_scope: ScopeRule;
  workspaces: Record<string, ScopeRule>;
}

export interface AuthStatusResponse {
  auth_required: boolean;
  authenticated: boolean;
  key_source?: "env" | "auto_generated" | "none";
  can_rotate?: boolean;
  agent_public_key?: string;
}

export interface RotateKeyResponse {
  api_key: string;
  rotated_at: number;
  revoked_sessions: number;
}

export interface RotateAgentKeysResponse {
  public_key: string;
  rotated_at: number;
}

export interface RotateTlsResponse {
  certfile: string;
  keyfile: string;
  san: string;
  not_after: string;
}

export interface McpTestResult {
  id: string;
  ok: boolean;
  protocol_version: string | null;
  server_name: string | null;
  tools: string[];
  latency_ms: number;
  error: string | null;
}

export interface McpToolParamSpec {
  name: string;
  type: "string" | "integer" | "number" | "boolean";
  description: string;
  required: boolean;
}

export interface McpToolSpec {
  name: string;
  description: string;
  parameters: McpToolParamSpec[];
}

export interface McpEnvVarSpec {
  name: string;
  description: string;
  is_required: boolean;
  is_secret: boolean;
  default: string | null;
}

export interface McpRegistryResult {
  id: string;
  registry_name: string;
  description: string;
  source: "official" | "npm";
  version: string;
  transport: "stdio" | "http" | "sse";
  command: string | null;
  args: string[];
  url: string | null;
  repo_url: string | null;
  website_url: string | null;
  downloads_weekly: number | null;
  updated_at: string | null;
  env_vars: McpEnvVarSpec[];
}

export interface SkillRegistryResult {
  id: string;
  source: string;
  skill_id: string;
  name: string;
  installs: number;
}

// ── Agent Chat Schemas ───────────────────────────────────────────────────────

export interface ToolCallRecord {
  id: string;
  type: "function";
  function: {
    name: string;
    arguments: string;
  };
}

export type AgentMode = "plan" | "build";
export type AgentStepStatus = "pending" | "in_progress" | "done" | "skipped" | "failed";

export interface AgentStepItem {
  title: string;
  status: AgentStepStatus;
}

export type ArtifactKind = "plan" | "report" | "diagram" | "html" | "code" | "walkthrough";
export type ArtifactStatus = "draft" | "awaiting_approval" | "approved" | "superseded";

export interface ArtifactRecord {
  id: string;
  conversation_id: string;
  slug: string;
  title: string;
  kind: ArtifactKind;
  status: ArtifactStatus;
  current_version: number;
  content: string;
  summary: string;
  owner?: string;
  created_at: number;
  updated_at: number;
}

export interface ArtifactVersionRecord {
  id: string;
  artifact_id: string;
  version: number;
  content: string;
  change_note: string;
  created_at: number;
}

export interface ConversationSummary {
  id: string;
  title: string;
  model: string;
  exec_node: string;
  workspace_subpath: string;
  tools_enabled: boolean;
  web_search_enabled: boolean;
  swarm_enabled: boolean;
  vault_enabled?: boolean;
  auto_approve: boolean;
  auto_compact: boolean;
  memory_mode?: "off" | "read_only" | "read_write";
  agent_mode?: AgentMode;
  steps?: AgentStepItem[];
  pinned: boolean;
  compacted_summary: string;
  compacted_through_ts: number;
  enabled_skills: string[];
  enabled_mcps: string[];
  system_prompt: string;
  parent_conversation_id?: string;
  forked_from_message_id?: string;
  owner?: string;
  owner_id?: string;
  deleted_at: number | null;
  created_at: number;
  updated_at: number;
}

export interface ForkConversationResponse {
  ok: boolean;
  conversation: ConversationSummary;
  copied_messages: number;
  kv_forked: boolean;
  kv_node_id: string;
  kv_key: string;
}

export interface WorkspaceRecord {
  id: string;
  node_id: string;
  subpath: string;
  label: string;
  owner: string;
  created_at: number;
  updated_at: number;
}

export interface JoinClusterResult {
  ok: boolean;
  router_url: string;
  node_id: string;
  router_public_key_pinned: boolean;
  stopped_services: string[];
  archived_path: string | null;
  handled_files: string[];
  purged: boolean;
  dry_run: boolean;
  error: string | null;
}

export type MemoryKind = "core" | "fact" | "decision" | "gotcha" | "preference";
export type MemoryMode = "off" | "read_only" | "read_write";
export type MemorySource = "user" | "agent" | "auto_distill";

export interface MemoryRecord {
  id: string;
  scope: string;
  kind: MemoryKind;
  source?: MemorySource;
  content: string;
  tags: string[];
  file_refs: string[];
  source_conv_id: string;
  importance: number;
  confidence: number;
  hit_count: number;
  owner?: string;
  created_at: number;
  updated_at: number;
  last_accessed_at: number;
}

export interface MemorySearchResponse {
  query: string;
  items: MemoryRecord[];
}

export interface WorkspaceDirListing {
  root: string;
  subpath: string;
  parent: string | null;
  dirs: string[];
}

export interface ChatMessageRecord {
  id: string;
  conversation_id: string;
  role: "user" | "assistant" | "tool";
  content: string;
  reasoning: string;
  images: string[];
  tool_calls: ToolCallRecord[];
  tool_call_id: string | null;
  tool_name: string | null;
  meta: {
    node?: string;
    model?: string;
    fallback_reason?: string | null;
    ttft_ms?: number | null;
    duration_ms?: number;
    tokens_per_sec?: number | null;
    prompt_tokens?: number;
    completion_tokens?: number;
    total_tokens?: number;
    context_window?: number;
    max_rounds_reached?: boolean;
    steps_used?: number;
    max_steps?: number;
    ok?: boolean;
    diff?: string | null;
    verification?: {
      checked: boolean;
      ok: boolean;
      checker: string;
      output: string;
    } | null;
    sandbox?: string | null;
    stopped?: boolean;
    kv_cache?: {
      restored?: boolean;
      key?: string;
      kind?: string;
      slot_id?: number;
      migrated_from?: string;
      n_tokens?: number;
      elapsed_ms?: number;
    } | null;
    kv_affinity_hit?: string | null;
    media_url?: string | null;
    media_kind?: MediaKind | null;
    rules_audit?: RulesAuditSnapshot;
    turn_checkpoint?: {
      node_id?: string;
      workspace_subpath?: string;
      head_sha?: string;
      stash_sha?: string;
      existing_untracked?: string[];
      touched_files?: string[];
      created_at?: number;
      undone?: boolean;
      backup_stash_sha?: string;
    } | null;
  };
  created_at: number;
}

export interface RuleSourceInfo {
  id: string;
  label: string;
  scope: "global" | "workspace" | "session";
  tokens: number;
  sha256_short: string;
  preview: string;
}

export interface GuardrailCheckInfo {
  id: string;
  label: string;
  enforced: boolean;
  detail: string;
}

export interface RulesAuditSnapshot {
  sources: RuleSourceInfo[];
  guardrails: GuardrailCheckInfo[];
  total_rule_tokens: number;
  blocked_count: number;
  verified_edits: number;
  checked_at: number;
}

export interface AgentStatusState {
  round: number;
  maxRounds: number;
  phase: "routing" | "thinking" | "generating" | "tool" | "approval";
  node?: string;
  model?: string;
  toolName?: string;
}

export interface MediaOutputArtifact {
  label: string;
  filename: string;
  file_url: string;
  mime_type: string;
}

export interface MediaJob {
  id: string;
  kind: MediaKind;
  status: "queued" | "evicting_vram" | "running" | "completed" | "error";
  progress: number;
  stage: string;
  prompt: string;
  negative_prompt: string;
  node_id: string;
  media_engine: MediaEngineKind;
  model: string;
  width: number;
  height: number;
  steps: number;
  cfg_scale: number;
  seed: number | null;
  frames: number;
  fps: number;
  filename: string | null;
  file_url: string | null;
  mime_type: string | null;
  extra_outputs?: MediaOutputArtifact[];
  duration_ms: number | null;
  error: string | null;
  created_at: number;
  completed_at: number | null;
}

export interface NodeJeverationStatus {
  node_id: string;
  cuda_available: boolean;
  installed: boolean;
  weights_ready: boolean;
  running: boolean;
  healthy: boolean;
  port: number;
  install_in_progress: boolean;
  install_step: string;
  weights_downloading: boolean;
  error: string | null;
  vram_used_mb: number;
  active_downloads: DownloadJob[];
}

export interface MediaBackendNode {
  node_id: string;
  display_name: string;
  role: NodeRole;
  online: boolean;
  media_engine: MediaEngineKind;
  media_healthy: boolean;
  media_url: string;
  media_models: string[];
  vram_free_mb: number;
  vram_total_mb: number;
  busy_reason: string | null;
}

export interface NodeMediaEngineStatus {
  node_id: string;
  sd_installed: boolean;
  sd_binary: string;
  sd_version: string;
  sd_backend: string;
  sd_managed_running: boolean;
  sd_running_model: string;
  sd_error: string | null;
  install_in_progress: boolean;
  install_step: string;
  media_engine: MediaEngineKind;
  media_healthy: boolean;
  media_url: string;
  local_media_models: LocalModelFile[];
  active_downloads: DownloadJob[];
}

export interface MediaHfFile {
  filename: string;
  size_gb: number;
  format: "gguf" | "safetensors";
}

export interface MediaHfRepoResult {
  repo_id: string;
  downloads: number;
  likes: number;
  pipeline_tag: string;
  last_modified: string | null;
  gated: boolean;
  file_count: number;
}

export interface PendingApproval {
  approval_id: string;
  tool_call_id: string;
  name: string;
  arguments: Record<string, unknown>;
  exec_node: string;
  sandbox?: string | null;
  swarm_agent_id?: string | null;
  swarm_role?: string | null;
}

export type SwarmAgentStatus =
  | "queued"
  | "running"
  | "waiting"
  | "blocked"
  | "waiting_approval"
  | "done"
  | "error"
  | "cancelled";

export type SwarmBoardPostKind = "update" | "artifact" | "decision" | "blocker" | "handoff";
export type WorkspaceMode = "shared" | "worktree";

export interface SwarmAgentRecord {
  id: string;
  run_id: string;
  conversation_id: string;
  role: string;
  task: string;
  model: string;
  node_id: string;
  readonly: boolean;
  workspace_mode?: WorkspaceMode;
  worktree_subpath?: string;
  depends_on?: string[];
  held_locks?: string[];
  status: SwarmAgentStatus;
  round: number;
  max_rounds: number;
  phase: string;
  active_tool?: string | null;
  result: string;
  error?: string | null;
  tokens_per_sec?: number | null;
  created_at: number;
  updated_at: number;
}

export interface WorktreeFileDelta {
  path: string;
  status: string;
  additions: number;
  deletions: number;
}

export interface SwarmWorktreeSummaryItem {
  agent_id: string;
  role: string;
  node_id: string;
  worktree_subpath: string;
  branch: string;
  files: WorktreeFileDelta[];
  diff: string;
  overlaps: string[];
}

export interface SwarmWorktreeSummaryResponse {
  run_id: string;
  items: SwarmWorktreeSummaryItem[];
}

export interface WorktreeActionResponse {
  ok: boolean;
  agent_id: string;
  worktree_subpath: string;
  branch: string;
  conflicts: string[];
  detail: string;
}

export interface SwarmBoardPost {
  id: string;
  run_id: string;
  author_id: string;
  author_role: string;
  kind: SwarmBoardPostKind;
  mentions: string[];
  content: string;
  created_at: number;
}

export interface SwarmRunRecord {
  id: string;
  conversation_id: string;
  status: "running" | "done" | "error" | "cancelled";
  agents: SwarmAgentRecord[];
  created_at: number;
  updated_at: number;
}

export interface SwarmWorkerMessage {
  id: string;
  agent_id: string;
  role: "user" | "assistant" | "tool";
  content: string;
  reasoning: string;
  tool_calls: ToolCallRecord[];
  tool_call_id?: string | null;
  tool_name?: string | null;
  meta: Record<string, unknown>;
  created_at: number;
}

// ── Settings, Connect Clients & Node Provisioning ────────────────────────────

export type ApprovalPolicy = "ask" | "auto_edits" | "turbo_safe" | "full_auto";
export type ThinkingDisplay = "collapsed" | "expanded" | "hidden";

export interface PromptPersona {
  id: string;
  name: string;
  prompt: string;
}

export interface ChatRulesConfig {
  global_rules: string;
  personas: PromptPersona[];
}

export interface AgentsMdPayload {
  content: string;
  exists: boolean;
  path: string;
}

export interface RuntimeSettings {
  non_llm_vram_threshold_mb: number;
  min_vram_free_mb: number;
  max_external_gpu_util_percent: number;
  yield_cooldown_s: number;
  auto_evict_on_yield: boolean;
  poll_interval_s: number;
  auto_heavy_char_threshold: number;
  max_traces: number;
  public_url: string;
  searxng_url: string;
  web_search_provider: "auto" | "searxng" | "brave" | "tavily" | "off";
  brave_api_key_set: boolean;
  tavily_api_key_set: boolean;
  hf_token_set: boolean;
  auth_enabled: boolean;
  agent_token_enabled: boolean;
  tls_enabled: boolean;
  hsts_enabled: boolean;
  trusted_proxies: string;
  allowed_origins: string[];
  login_max_attempts: number;
  login_window_s: number;
  remote_provision_enabled: boolean;
  approval_policy: ApprovalPolicy;
  shell_allowlist: string[];
  shell_denylist: string[];
  max_agent_steps: number;
  max_parallel_agents: number;
  auto_compact_threshold: number;
  thinking_display: ThinkingDisplay;
  completion_notifications: boolean;
  memory_auto_extract: boolean;
  memory_extract_model: string;
  memory_max_recall_tokens: number;
  engine_channel?: "tested" | "latest";
  update_branch?: "main" | "dev";
  health_offline_threshold?: number;
  health_online_threshold?: number;
  router_host_label?: string;
  router_platform?: string;
}

export interface DesktopConfigView {
  launch_mode: "app" | "browser" | "firefoxpwa";
  auto_tray: boolean;
  autostart: boolean;
  desktop_icon: boolean;
}

export type LlamaKvCacheType =
  | "f16"
  | "bf16"
  | "f8_e4m3"
  | "q8_0"
  | "q5_0"
  | "q5_1"
  | "q4_0"
  | "q4_1"
  | "iq4_nl";

export interface EngineRuntimeConfig {
  ctx_size: number;
  cache_type_k: LlamaKvCacheType;
  cache_type_v: LlamaKvCacheType;
  flash_attn: boolean;
  fit_mode?: boolean;
  kv_offload?: "vram" | "ram";
  mlx_kv_bits?: 0 | 4 | 8;
  mlx_quantized_kv_start?: number;
  models_max: number;
  sleep_idle_seconds: number;
  parallel: number;
  kv_paging_enabled?: boolean;
  cache_ram_mib?: number;
  slot_save_path?: string;
  apply_restart?: boolean;
  supported?: boolean;
  unit_name?: string;
  override_path?: string;
}

export type KvCacheEntryKind = "conv" | "prefix" | "branch" | "evict" | "other";

export interface KvCacheEntry {
  key: string;
  model: string;
  filename: string;
  size_bytes: number;
  n_tokens: number;
  updated_at: number;
  kind?: KvCacheEntryKind;
  prefix_hash?: string;
}

export interface NodeKvCacheStatus {
  node_id: string;
  enabled: boolean;
  engine?: string;
  engine_build?: string;
  context_length?: number;
  slots_total?: number;
  mlx_prompt_cache?: boolean;
  strata_kv_supported?: boolean;
  cache_dir: string;
  budget_bytes: number;
  total_bytes: number;
  total_files: number;
  hits: number;
  saves: number;
  restores: number;
  last_save_ms: number | null;
  last_restore_ms: number | null;
  entries: KvCacheEntry[];
}

export interface KvMigrateResponse {
  ok: boolean;
  source_node_id: string;
  target_node_id: string;
  key: string;
  target_key: string;
  model: string;
  size_bytes: number;
  n_tokens: number;
  elapsed_ms: number;
  detail: string;
}

export interface StorageUsageResponse {
  storage_path: string;
  free_gb: number;
  models_gb: number;
  partial_gb: number;
  cache_gb: number;
  partial_count: number;
  cache_entries: number;
}

export interface StorageCleanResponse {
  removed_files: number;
  freed_gb: number;
}

export type ReviewMode = "compare" | "security_review";
export type ReviewVerdict = "approve" | "caution" | "block" | "unknown";

export interface ExternalReviewerConfig {
  label: string;
  base_url: string;
  model: string;
  vault_secret_name: string;
}

export interface ReviewerResponseItem {
  reviewer_id: string;
  requested_model: string;
  resolved_model: string;
  node_id: string;
  family: string;
  leaves_machine: boolean;
  ok: boolean;
  verdict: ReviewVerdict;
  content: string;
  error?: string | null;
  duration_ms: number;
  tokens_per_sec?: number | null;
  kv_prefix_hit: boolean;
}

export interface VerificationProbeResult {
  command: string;
  ran: boolean;
  ok: boolean;
  exit_code?: number | null;
  sandbox: string;
  node_id: string;
  stdout_excerpt: string;
  stderr_excerpt: string;
  duration_ms: number;
  detail: string;
}

export interface SecondOpinionResult {
  id: string;
  timestamp: number;
  mode: ReviewMode;
  security_sensitive_detected: boolean;
  security_triggers: string[];
  reviewers: ReviewerResponseItem[];
  distinct_families: string[];
  same_family_warning: boolean;
  diversity_weight: number;
  consensus_verdict: ReviewVerdict;
  overall_verdict: ReviewVerdict;
  verification?: VerificationProbeResult | null;
  outranked_by_verification: boolean;
  disagreements: string[];
  synthesis_summary: string;
  has_external_reviewers: boolean;
  owner: string;
}

export interface ReviewCandidateModel {
  model: string;
  node_id: string;
  family: string;
  loaded: boolean;
}

export interface ReviewCandidatesResponse {
  candidates: ReviewCandidateModel[];
  recommended: string[];
}

export type ModelFitTier = "full_gpu" | "unified_memory" | "partial_offload" | "cpu_only" | "too_large";

export interface ModelRecommendationItem {
  role: "fast" | "coder" | "heavy" | "vision" | "embed";
  name: string;
  family: string;
  hf_repo: string;
  params_b: number;
  recommended_quant: string;
  est_vram_gb: number;
  fit_tier: ModelFitTier;
  reason: string;
  installed: boolean;
}

export interface NodeModelRecommendations {
  node_id: string;
  display_name: string;
  backend: string;
  vram_total_gb: number;
  ram_total_gb: number;
  is_unified: boolean;
  recommendations: ModelRecommendationItem[];
}

export interface ColibriNodeStatus {
  node_id: string;
  installed: boolean;
  running: boolean;
  healthy: boolean;
  port: number;
  endpoint_url: string;
  pinned_version: string;
  detected_version?: string;
  version_verified?: boolean;
  active_model: string;
  yield_on_gaming: boolean;
  error: string;
}

export interface ClientProbeResponse {
  ok: boolean;
  protocol: string;
  endpoint: string;
  status_code: number;
  latency_ms: number;
  resolved_model: string;
  snippet: string;
  error: string | null;
}

export interface JoinTokenResponse {
  id: string;
  token: string;
  expires_at: number;
  ttl_seconds: number;
  router_url: string;
  linux_macos_cmd: string;
  windows_ps_cmd: string;
}

export interface JoinTokenInfo {
  id: string;
  node_hint: string;
  created_at: number;
  expires_at: number;
  used: boolean;
}

export interface NodeSshTestResponse {
  ok: boolean;
  ssh_target: string;
  os_info: string;
  gpu_summary: string;
  splitch_installed: boolean;
  error: string | null;
}

export interface DoctorCheckItem {
  name: string;
  status: "ok" | "warn" | "error" | "info";
  summary: string;
  detail?: string | null;
  fix?: string | null;
}

export interface DoctorReport {
  ok: boolean;
  version: string;
  platform: string;
  arch: string;
  app_dir: string;
  install_mode: string;
  data_root: string;
  checks: DoctorCheckItem[];
}

export interface EngineBinaryInfo {
  engine: string;
  path: string;
  version: string;
  build_tag: string;
  managed: boolean;
  backend: string;
}

export interface EngineStatus {
  platform: string;
  arch: string;
  recommended_backend: string;
  installed_backend?: string;
  backend_mismatch?: boolean;
  supported_backends?: string[];
  cuda_version: string | null;
  gpu_vendors?: string[];
  detected_gpus?: GpuDevice[];
  installed: EngineBinaryInfo[];
  latest_llama_tag: string | null;
  channel?: "tested" | "latest";
  update_available: boolean;
  runtime_update_available?: boolean;
  components?: ComponentUpdateInfo[];
  error: string | null;
}

export interface UpdateStatus {
  version: string;
  app_dir: string;
  install_mode: string;
  is_git_repo: boolean;
  branch: string;
  local_sha: string;
  remote_sha: string;
  remote_version?: string;
  dirty: boolean;
  behind_count: number;
  ahead_count: number;
  update_available: boolean;
  recent_remote_commits: string[];
  error: string | null;
}

export interface BenchTargetResult {
  requested_model: string;
  resolved_node: string;
  resolved_model: string;
  ok: boolean;
  ttft_ms: number | null;
  duration_ms: number;
  prompt_tokens: number;
  completion_tokens: number;
  pp_tokens_per_sec: number | null;
  tg_tokens_per_sec: number | null;
  aggregate_tokens_per_sec: number | null;
  tool_eval_passed: boolean | null;
  tool_eval_detail: string | null;
  json_eval_passed: boolean | null;
  error: string | null;
}

export interface BenchReport {
  id: string;
  timestamp: number;
  router_url: string;
  concurrency: number;
  max_tokens: number;
  results: BenchTargetResult[];
}

export type NodeUpdateStepStatus =
  | "pending"
  | "updating"
  | "restarting"
  | "done"
  | "rolled_back"
  | "failed";

export interface NodeUpdateRunResult {
  node_id: string;
  display_name: string;
  status: NodeUpdateStepStatus;
  ok: boolean;
  updated: boolean;
  rolled_back: boolean;
  previous_sha: string;
  current_sha: string;
  steps: string[];
  error: string | null;
}

export interface ClusterUpdateJob {
  id: string;
  action: "update" | "rollback";
  status: "idle" | "running" | "restarting" | "done" | "aborted" | "failed";
  started_at: number;
  finished_at: number | null;
  with_engine: boolean;
  router_restarting: boolean;
  rolled_back: boolean;
  error: string | null;
  nodes: NodeUpdateRunResult[];
}

export interface WorkspaceTreeEntry {
  name: string;
  path: string;
  is_dir: boolean;
  size_bytes: number;
  git_status: string;
}

export interface WorkspaceTreeListing {
  root: string;
  subpath: string;
  dir_path: string;
  entries: WorkspaceTreeEntry[];
}

export interface WorkspaceFileContent {
  path: string;
  content: string;
  language: string;
  size_bytes: number;
  truncated: boolean;
  is_binary: boolean;
}

export interface GitFileChange {
  path: string;
  index_status: string;
  worktree_status: string;
  staged: boolean;
  untracked: boolean;
}

export interface GitStatusResponse {
  is_git_repo: boolean;
  branch: string;
  ahead: number;
  behind: number;
  changes: GitFileChange[];
  error: string | null;
}

export interface GitDiffResponse {
  path: string;
  staged: boolean;
  diff: string;
  truncated: boolean;
}

export interface GitActionResponse {
  ok: boolean;
  output: string;
  commit_sha: string;
  error: string | null;
}

export type ChatMentionKind = "file" | "artifact" | "worker" | "git_diff" | "git_status";

export interface ChatMentionRef {
  kind: ChatMentionKind;
  value: string;
  label?: string;
}

export interface WorkspaceFileSearchResponse {
  subpath: string;
  query: string;
  files: string[];
  truncated: boolean;
}

export interface GitGraphRef {
  name: string;
  kind: "head" | "branch" | "remote" | "tag";
  remote: string;
}

export interface GitGraphCommit {
  hash: string;
  short_hash: string;
  parents: string[];
  subject: string;
  author: string;
  relative_time: string;
  refs: GitGraphRef[];
}

export interface GitGraphResponse {
  is_git_repo: boolean;
  branch: string;
  commits: GitGraphCommit[];
  has_more: boolean;
  error: string | null;
}

export interface GitCommitDetailResponse {
  hash: string;
  short_hash: string;
  subject: string;
  author: string;
  relative_time: string;
  files: string[];
  diff: string;
  truncated: boolean;
}

export type StrataFitTier = "optimal" | "low_ram" | "tight" | "insufficient";

export interface StrataModelSpec {
  family: string;
  model: string;
  label: string;
  provider: string;
  download_gb: number;
  experts_ram_gb: number;
  min_vram_gb: number;
  ssd_shard_gb: number;
  supports_vision: boolean;
  supports_dflash2: boolean;
  notes: string;
}

export interface StrataFitAssessment {
  node_id: string;
  tier: StrataFitTier;
  reason: string;
  vram_gb: number;
  ram_gb: number;
  ssd_free_gb: number;
  is_unified: boolean;
}

export interface StrataCatalogEntry {
  spec: StrataModelSpec;
  fits: Record<string, StrataFitAssessment>;
}

export interface StrataInstalledModel {
  id: string;
  family: string;
  config_path: string;
  component_status: string;
  is_active: boolean;
}

export interface StrataJobState {
  job_id: string;
  action: "idle" | "install" | "launch" | "plan" | "stop" | "calibrate";
  status: "idle" | "running" | "completed" | "failed";
  step: string;
  log_tail: string[];
  plan_json: Record<string, unknown> | null;
  error: string | null;
  started_at: number;
  finished_at: number | null;
}

export interface NodeStrataStatus {
  node_id: string;
  installed: boolean;
  version: string;
  latest_version?: string;
  update_available?: boolean;
  binary_path: string;
  running: boolean;
  healthy: boolean;
  port: number;
  active_model: string;
  models: LoadedModel[];
  installed_models: StrataInstalledModel[];
  presets: string[];
  job: StrataJobState;
  error: string | null;
}

export type ScheduleTriggerKind = "once" | "interval" | "cron";
export type ScheduleMisfirePolicy = "skip" | "run_once";
export type ScheduleRunStatus =
  | "queued"
  | "running"
  | "deferred_gaming"
  | "skipped_overlap"
  | "succeeded"
  | "failed"
  | "timed_out"
  | "cancelled";

export interface ScheduledTaskCreate {
  name: string;
  prompt: string;
  model_or_alias?: string;
  trigger_kind: ScheduleTriggerKind;
  trigger_spec: string;
  timezone?: string;
  enabled?: boolean;
  max_runs?: number | null;
  timeout_s?: number;
  misfire_policy?: ScheduleMisfirePolicy;
  defer_during_gaming?: boolean;
  idle_gpu_only?: boolean;
  exec_node?: string;
  workspace_subpath?: string;
  vault_enabled?: boolean;
  notify_on_complete?: boolean;
  notify_on_failure?: boolean;
}

export interface ScheduledTaskRecord {
  id: string;
  name: string;
  prompt: string;
  model_or_alias: string;
  trigger_kind: ScheduleTriggerKind;
  trigger_spec: string;
  timezone: string;
  enabled: boolean;
  next_run_at: number | null;
  last_run_at: number | null;
  run_count: number;
  max_runs: number | null;
  timeout_s: number;
  misfire_policy: ScheduleMisfirePolicy;
  defer_during_gaming: boolean;
  idle_gpu_only: boolean;
  exec_node: string;
  workspace_subpath: string;
  capability_scope: "read_only";
  vault_enabled: boolean;
  notify_on_complete: boolean;
  notify_on_failure: boolean;
  owner: string;
  created_at: number;
  updated_at: number;
}

export interface ScheduledTaskRunRecord {
  id: string;
  task_id: string;
  conversation_id: string;
  status: ScheduleRunStatus;
  started_at: number;
  finished_at: number | null;
  duration_ms: number | null;
  node_id: string;
  model: string;
  error: string | null;
  summary: string;
}

export type SystemLogTarget = "router" | "agent" | "llama" | "tray";
export type SystemServiceTarget = "router" | "agent" | "llama";

export interface SystemLogResponse {
  target: SystemLogTarget;
  path: string;
  exists: boolean;
  lines: string[];
  total_lines: number;
  redacted: boolean;
  source: "file" | "journalctl" | "missing";
  host_label?: string;
  node_id?: string | null;
  scope?: "router" | "node";
}

export interface ServiceItemStatus {
  target: SystemServiceTarget;
  unit: string;
  platform: string;
  installed: boolean;
  active: boolean;
  status_text: string;
}

export interface SystemServicesResponse {
  platform: string;
  manager: "systemd" | "launchd" | "task_scheduler" | "none";
  services: ServiceItemStatus[];
  host_label?: string;
  node_id?: string | null;
  scope?: "router" | "node";
}

export interface ServiceRestartResponse {
  ok: boolean;
  target: string;
  message: string;
}

export interface SandboxPosture {
  node_id: string;
  host_label: string;
  platform: string;
  tools_enabled: boolean;
  workspace_root: string;
  sandbox_backend: "bwrap" | "seatbelt" | "appcontainer" | "none";
  sandbox_available: boolean;
  acl_configured: boolean;
  acl_default: string;
  acl_rule_count: number;
  online: boolean;
  error?: string | null;
}

export interface ClusterPostureResponse {
  nodes: SandboxPosture[];
}

export interface KvRecipeSpec {
  label: string;
  cache_type_k: LlamaKvCacheType;
  cache_type_v: LlamaKvCacheType;
  kv_offload: "vram" | "ram";
  mlx_kv_bits: 0 | 4 | 8;
}

export interface KvBenchRequest {
  node_id: string;
  models: string[];
  preset: "ceiling" | "compression-shootout" | "multi-model";
  contexts: number[];
  kv_recipes: KvRecipeSpec[];
  cold_disk: boolean;
  allow_engine_reconfigure: boolean;
  keep_snapshots: boolean;
  needles_per_rung: number;
}

export interface KvNeedleCheck {
  depth_pct: number;
  expected: string;
  matched: boolean;
}

export interface KvVramSample {
  t_ms: number;
  vram_used_mb: number;
  gpu_util_pct: number;
  phase: string;
}

export type KvBenchRungStatus =
  | "ok"
  | "oom"
  | "spill"
  | "truncated"
  | "recall_collapse"
  | "skipped_ctx_limit"
  | "error";

export interface KvBenchRungResult {
  node_id: string;
  engine: string;
  model: string;
  recipe_label: string;
  target_ctx: number;
  exact_prompt_tokens: number;
  status: KvBenchRungStatus;
  cold_ttft_ms: number | null;
  pp_tok_s: number | null;
  tg_tok_s: number | null;
  kv_supported: boolean;
  kv_save_ms: number | null;
  kv_restore_ms: number | null;
  warm_ttft_ms: number | null;
  total_resume_ms: number | null;
  speedup_x: number | null;
  kv_blob_bytes: number;
  nvme_read_mb_s: number | null;
  cold_disk_applied: boolean;
  vram_peak_mb: number;
  vram_floor_mb: number;
  vram_evicted_confirmed: boolean;
  needles: KvNeedleCheck[];
  needles_passed: number;
  needles_total: number;
  negative_ctrl_passed: boolean | null;
  error: string | null;
}

export interface KvBenchProfileSummary {
  node_id: string;
  engine: string;
  model: string;
  recipe_label: string;
  max_fit_ctx: number;
  spill_ctx: number | null;
  oom_ctx: number | null;
  kv_mb_per_1k_tokens: number;
  break_even_ctx: number | null;
  pp_tok_s: number;
  tg_tok_s: number;
  peak_vram_mb: number;
  recall_pct: number;
  updated_at: number;
}

export interface KvBenchReport {
  id: string;
  timestamp: number;
  node_id: string;
  preset: string;
  run_nonce: string;
  splitch_version: string;
  engine_build: string;
  gpu_name: string;
  rungs: KvBenchRungResult[];
  profiles: KvBenchProfileSummary[];
  recommended_recipe: string;
  timeline: Array<Record<string, unknown>>;
}
