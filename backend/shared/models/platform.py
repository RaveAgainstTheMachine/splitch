"""Skills, MCP, auth, runtime settings, provisioning, updater, and workspace git schemas."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from .telemetry import NodeRole


class SkillItem(BaseModel):
    id: str
    name: str
    description: str
    enabled: bool = True
    content: str
    source_url: str | None = None
    updated_at: float = 0.0
    risk_level: Literal["none", "medium", "high", "critical"] = "none"
    risk_count: int = 0


class SkillUpsertRequest(BaseModel):
    id: str
    name: str
    description: str = ""
    content: str
    enabled: bool = True
    source_url: str | None = None


class SecurityFinding(BaseModel):
    severity: Literal["critical", "high", "medium", "low"]
    category: Literal["cve", "mcp", "skill", "binary"]
    target: str
    title: str
    detail: str = ""
    remediation: str = ""
    advisory_id: str | None = None
    advisory_url: str | None = None


class SecurityAuditReport(BaseModel):
    scanned_at: float
    include_cve: bool = True
    osv_status: Literal["ok", "offline", "skipped"] = "skipped"
    packages_checked: int = 0
    mcp_checked: int = 0
    skills_checked: int = 0
    binaries_checked: int = 0
    critical_count: int = 0
    high_count: int = 0
    medium_count: int = 0
    low_count: int = 0
    findings: list[SecurityFinding] = Field(default_factory=list)


class SkillImportRequest(BaseModel):
    url: str
    id: str | None = None


class SkillSyncPayload(BaseModel):
    skills: list[dict[str, str]]
    target_dirs: list[str] | None = None


class SyncResult(BaseModel):
    node_id: str
    ok: bool
    synced_count: int = 0
    paths: list[str] = Field(default_factory=list)
    error: str | None = None


# ── MCP Management Schemas ───────────────────────────────────────────────────


class McpServerConfig(BaseModel):
    id: str
    name: str
    description: str = ""
    transport: Literal["stdio", "http", "sse"] = "stdio"
    scope: str = "shared"
    enabled: bool = True
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    url: str | None = None
    env: dict[str, str] = Field(default_factory=dict)
    egress: Literal["local", "external_api", "remote_mcp"] = "local"
    egress_target: str | None = None


class ScopeRule(BaseModel):
    skills: list[str] = Field(default_factory=list)
    mcps: list[str] = Field(default_factory=list)


class ScopedExtensionsConfig(BaseModel):
    global_scope: ScopeRule = Field(default_factory=ScopeRule)
    workspaces: dict[str, ScopeRule] = Field(default_factory=dict)


class WorkspaceScopeUpdate(BaseModel):
    workspace: str
    skills: list[str] = Field(default_factory=list)
    mcps: list[str] = Field(default_factory=list)


class AuthLoginRequest(BaseModel):
    api_key: str


class AuthStatusResponse(BaseModel):
    auth_required: bool = False
    authenticated: bool = True
    key_source: Literal["env", "auto_generated", "none"] = "none"
    can_rotate: bool = False
    agent_public_key: str = ""


class RotateKeyResponse(BaseModel):
    api_key: str
    rotated_at: float
    revoked_sessions: int = 0


class RotateAgentKeysResponse(BaseModel):
    public_key: str
    rotated_at: float


class RotateTlsRequest(BaseModel):
    rotate_ca: bool = False


class RotateTlsResponse(BaseModel):
    certfile: str
    keyfile: str
    san: str = ""
    not_after: str = ""


class SignCsrRequest(BaseModel):
    csr_pem: str
    node_id: str = ""


class SignCsrResponse(BaseModel):
    ok: bool = True
    cert_pem: str
    ca_bundle_pem: str
    not_after: str = ""


class WsTicketResponse(BaseModel):
    ticket: str
    expires_in_s: int = 30


class McpTestResult(BaseModel):
    id: str
    ok: bool
    protocol_version: str | None = None
    server_name: str | None = None
    tools: list[str] = Field(default_factory=list)
    latency_ms: float = 0.0
    error: str | None = None


class ClientConfigSyncRequest(BaseModel):
    client: Literal["opencode", "zed", "hermes", "codex", "claude_code", "aider"] = "opencode"
    config: dict = Field(default_factory=dict)
    raw_text: str | None = None


class McpImportJsonRequest(BaseModel):
    raw_json: str
    default_scope: str = "shared"


class McpToolParamSpec(BaseModel):
    name: str
    type: Literal["string", "integer", "number", "boolean"] = "string"
    description: str = ""
    required: bool = True


class McpToolSpec(BaseModel):
    name: str
    description: str = ""
    parameters: list[McpToolParamSpec] = Field(default_factory=list)


class McpBuildRequest(BaseModel):
    id: str
    name: str
    description: str = ""
    scope: str = "shared"
    tools: list[McpToolSpec] = Field(default_factory=list)
    code: str | None = None


class McpScriptSyncRequest(BaseModel):
    id: str
    code: str


class McpEnvVarSpec(BaseModel):
    name: str
    description: str = ""
    is_required: bool = False
    is_secret: bool = False
    default: str | None = None


class McpRegistryResult(BaseModel):
    id: str
    registry_name: str
    description: str = ""
    source: Literal["official", "npm"] = "official"
    version: str = ""
    transport: Literal["stdio", "http", "sse"] = "stdio"
    command: str | None = None
    args: list[str] = Field(default_factory=list)
    url: str | None = None
    repo_url: str | None = None
    website_url: str | None = None
    downloads_weekly: int | None = None
    updated_at: str | None = None
    env_vars: list[McpEnvVarSpec] = Field(default_factory=list)


class SkillRegistryResult(BaseModel):
    id: str
    source: str
    skill_id: str
    name: str
    installs: int = 0


class SkillRegistryInstallRequest(BaseModel):
    source: str
    skill_id: str
    name: str | None = None


# ── Agent Chat & Workspace Tool Schemas ──────────────────────────────────────


class ToolExecRequest(BaseModel):
    tool: Literal["list_dir", "read_file", "write_file", "edit_file", "grep_search", "run_command"]
    arguments: dict = Field(default_factory=dict)
    workspace_subpath: str = ""


class ToolExecResponse(BaseModel):
    ok: bool
    output: str
    diff: str | None = None
    exit_code: int | None = None
    verification: dict | None = None
    sandbox: str | None = None


class AgentMcpExecRequest(BaseModel):
    server_id: str
    command: str
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    workspace_subpath: str = ""
    action: Literal["list_tools", "call_tool"] = "call_tool"
    tool_name: str = ""
    arguments: dict = Field(default_factory=dict)


class AgentMcpExecResponse(BaseModel):
    ok: bool = True
    output: str = ""
    tools: list[dict] = Field(default_factory=list)




ApprovalPolicy = Literal["ask", "auto_edits", "turbo_safe", "full_auto"]
ThinkingDisplay = Literal["collapsed", "expanded", "hidden"]

DEFAULT_SHELL_ALLOWLIST: tuple[str, ...] = (
    "pytest",
    "ruff",
    "git status",
    "git diff",
    "git log",
    "rg",
    "ls",
    "cat",
)
DEFAULT_SHELL_DENYLIST: tuple[str, ...] = (
    "rm -rf",
    "sudo",
    "git push",
    "mkfs",
    "dd if=",
    "chmod -R 777",
)



UpdateBranch = Literal["main", "dev"]


class RuntimeSettings(BaseModel):
    non_llm_vram_threshold_mb: float = 4096.0
    min_vram_free_mb: float = 4096.0
    max_external_gpu_util_percent: float = 90.0
    yield_cooldown_s: float = 60.0
    auto_evict_on_yield: bool = True
    poll_interval_s: float = 3.0
    auto_heavy_char_threshold: int = 12000
    max_traces: int = 120
    public_url: str = ""
    searxng_url: str = ""
    web_search_provider: Literal["auto", "searxng", "brave", "tavily", "off"] = "auto"
    brave_api_key_set: bool = False
    tavily_api_key_set: bool = False
    hf_token_set: bool = False
    auth_enabled: bool = False
    agent_token_enabled: bool = False
    tls_enabled: bool = False
    hsts_enabled: bool = True
    trusted_proxies: str = "127.0.0.1,::1"
    allowed_origins: list[str] = Field(default_factory=list)
    login_max_attempts: int = 10
    login_window_s: float = 60.0
    remote_provision_enabled: bool = False
    approval_policy: ApprovalPolicy = "ask"
    shell_allowlist: list[str] = Field(default_factory=lambda: list(DEFAULT_SHELL_ALLOWLIST))
    shell_denylist: list[str] = Field(default_factory=lambda: list(DEFAULT_SHELL_DENYLIST))
    max_agent_steps: int = 8
    max_parallel_agents: int = 2
    auto_compact_threshold: float = 0.80
    thinking_display: ThinkingDisplay = "collapsed"
    completion_notifications: bool = False
    memory_auto_extract: bool = True
    memory_extract_model: str = "fast"
    memory_max_recall_tokens: int = 800
    engine_channel: Literal["tested", "latest"] = "tested"
    update_branch: UpdateBranch = "main"
    health_offline_threshold: int = 3
    health_online_threshold: int = 2
    router_host_label: str = ""
    router_platform: str = ""


class RuntimeSettingsPatch(BaseModel):
    non_llm_vram_threshold_mb: float | None = Field(default=None, ge=256.0, le=262144.0)
    min_vram_free_mb: float | None = Field(default=None, ge=0.0, le=262144.0)
    max_external_gpu_util_percent: float | None = Field(default=None, ge=10.0, le=100.0)
    yield_cooldown_s: float | None = Field(default=None, ge=0.0, le=3600.0)
    auto_evict_on_yield: bool | None = None
    poll_interval_s: float | None = Field(default=None, ge=1.0, le=60.0)
    auto_heavy_char_threshold: int | None = Field(default=None, ge=500, le=500000)
    max_traces: int | None = Field(default=None, ge=10, le=1000)
    public_url: str | None = None
    searxng_url: str | None = None
    web_search_provider: Literal["auto", "searxng", "brave", "tavily", "off"] | None = None
    hsts_enabled: bool | None = None
    trusted_proxies: str | None = None
    allowed_origins: list[str] | None = None
    login_max_attempts: int | None = Field(default=None, ge=1, le=100)
    login_window_s: float | None = Field(default=None, ge=5.0, le=3600.0)
    approval_policy: ApprovalPolicy | None = None
    shell_allowlist: list[str] | None = None
    shell_denylist: list[str] | None = None
    max_agent_steps: int | None = Field(default=None, ge=1, le=32)
    max_parallel_agents: int | None = Field(default=None, ge=1, le=6)
    auto_compact_threshold: float | None = Field(default=None, ge=0.50, le=0.95)
    thinking_display: ThinkingDisplay | None = None
    completion_notifications: bool | None = None
    memory_auto_extract: bool | None = None
    memory_extract_model: str | None = None
    memory_max_recall_tokens: int | None = Field(default=None, ge=200, le=4000)
    engine_channel: Literal["tested", "latest"] | None = None
    update_branch: UpdateBranch | None = None
    health_offline_threshold: int | None = Field(default=None, ge=1, le=20)
    health_online_threshold: int | None = Field(default=None, ge=1, le=10)


SecretKeyName = Literal["brave_api_key", "tavily_api_key", "hf_token"]


class SecretUpdateRequest(BaseModel):
    name: SecretKeyName
    value: str = Field(default="", max_length=512)


class DesktopConfigView(BaseModel):
    launch_mode: Literal["app", "browser", "firefoxpwa"] = "app"
    auto_tray: bool = True
    autostart: bool = False
    desktop_icon: bool = True


class DesktopConfigPatch(BaseModel):
    launch_mode: Literal["app", "browser", "firefoxpwa"] | None = None
    auto_tray: bool | None = None
    autostart: bool | None = None
    desktop_icon: bool | None = None



class ClientProbeRequest(BaseModel):
    protocol: Literal[
        "models",
        "openai_chat",
        "openai_responses",
        "anthropic_messages",
        "anthropic_count_tokens",
    ] = "models"
    model: str = "auto"


class ClientProbeResponse(BaseModel):
    ok: bool
    protocol: str
    endpoint: str
    status_code: int = 0
    latency_ms: float = 0.0
    resolved_model: str = ""
    snippet: str = ""
    error: str | None = None


class ClientPushRequest(BaseModel):
    client: Literal["opencode", "zed", "hermes", "codex", "claude_code", "aider"]
    node_id: str
    model: str = "heavy"
    router_url: str = ""


class JoinTokenCreateRequest(BaseModel):
    ttl_seconds: int = Field(default=900, ge=60, le=3600)
    node_id: str = ""
    role: NodeRole = "gpu"
    yield_on_gaming: bool = True
    engine: Literal["auto", "llama.cpp", "ollama", "mlx-lm", "strata", "none"] = "auto"
    backend: Literal["auto", "cuda", "rocm", "vulkan", "sycl", "metal", "cpu"] = "auto"
    with_media: bool = False
    enable_tools: bool = False
    router_url: str = ""


class JoinTokenResponse(BaseModel):
    id: str
    token: str
    expires_at: float
    ttl_seconds: int
    router_url: str
    linux_macos_cmd: str
    windows_ps_cmd: str


class JoinTokenInfo(BaseModel):
    id: str
    node_hint: str = ""
    created_at: float
    expires_at: float
    used: bool = False


class NodeSshTestRequest(BaseModel):
    ssh_target: str
    ssh_port: int = Field(default=22, ge=1, le=65535)


class NodeSshTestResponse(BaseModel):
    ok: bool
    ssh_target: str
    os_info: str = ""
    gpu_summary: str = ""
    splitch_installed: bool = False
    error: str | None = None


class NodeSshProvisionRequest(BaseModel):
    ssh_target: str
    ssh_port: int = Field(default=22, ge=1, le=65535)
    node_id: str = ""
    display_name: str = ""
    role: NodeRole = "gpu"
    yield_on_gaming: bool = True
    yield_gpu_indices: list[int] = Field(default_factory=list)
    engine: Literal["auto", "llama.cpp", "ollama", "mlx-lm", "strata", "none"] = "auto"
    backend: Literal["auto", "cuda", "rocm", "vulkan", "sycl", "metal", "cpu"] = "auto"
    with_media: bool = False
    enable_tools: bool = False
    install_service: bool = True
    router_url: str = ""
    agent_port: int = Field(default=8090, ge=1024, le=65535)
    engine_port: int = Field(default=8081, ge=1024, le=65535)


# ── Cluster Update & Rollback Schemas ────────────────────────────────────────


class AgentUpdateRequest(BaseModel):
    with_engine: bool = False
    engine_channel: Literal["tested", "latest"] | None = None
    branch: UpdateBranch | None = None
    force: bool = False


class AgentRollbackRequest(BaseModel):
    to_sha: str | None = None
    force: bool = False


class NodeUpdateRunResult(BaseModel):
    node_id: str
    display_name: str
    status: Literal["pending", "updating", "restarting", "done", "rolled_back", "failed"] = (
        "pending"
    )
    ok: bool = False
    updated: bool = False
    rolled_back: bool = False
    previous_sha: str = ""
    current_sha: str = ""
    steps: list[str] = Field(default_factory=list)
    error: str | None = None


class ClusterUpdateRequest(BaseModel):
    with_engine: bool = False
    engine_channel: Literal["tested", "latest"] | None = None
    branch: UpdateBranch | None = None
    rollback_on_failure: bool = True


class ClusterRollbackRequest(BaseModel):
    to_sha: str | None = None
    force: bool = False


class ClusterUpdateJob(BaseModel):
    id: str
    action: Literal["update", "rollback"] = "update"
    status: Literal["idle", "running", "restarting", "done", "aborted", "failed"] = "idle"
    started_at: float = 0.0
    finished_at: float | None = None
    with_engine: bool = False
    router_restarting: bool = False
    rolled_back: bool = False
    error: str | None = None
    nodes: list[NodeUpdateRunResult] = Field(default_factory=list)


# ── Workspace File Tree & Git Review Explorer Schemas ────────────────────────


class WorkspaceTreeEntry(BaseModel):
    name: str
    path: str
    is_dir: bool
    size_bytes: int = 0
    git_status: str = ""


class WorkspaceTreeListing(BaseModel):
    root: str
    subpath: str = ""
    dir_path: str = ""
    entries: list[WorkspaceTreeEntry] = Field(default_factory=list)


class WorkspaceFileContent(BaseModel):
    path: str
    content: str = ""
    language: str = "text"
    size_bytes: int = 0
    truncated: bool = False
    is_binary: bool = False


class GitFileChange(BaseModel):
    path: str
    index_status: str = " "
    worktree_status: str = " "
    staged: bool = False
    untracked: bool = False


class GitStatusResponse(BaseModel):
    is_git_repo: bool = False
    branch: str = ""
    ahead: int = 0
    behind: int = 0
    changes: list[GitFileChange] = Field(default_factory=list)
    error: str | None = None


class GitDiffResponse(BaseModel):
    path: str
    staged: bool = False
    diff: str = ""
    truncated: bool = False


class GitPathsRequest(BaseModel):
    subpath: str = ""
    paths: list[str] = Field(default_factory=list)


class GitCommitRequest(BaseModel):
    subpath: str = ""
    message: str


class GitCommitMessageRequest(BaseModel):
    subpath: str = ""
    model: str = "fast"


class GitCommitMessageResponse(BaseModel):
    message: str


class GitActionResponse(BaseModel):
    ok: bool = True
    output: str = ""
    commit_sha: str = ""
    error: str | None = None


class WorkspaceFileSearchResponse(BaseModel):
    subpath: str = ""
    query: str = ""
    files: list[str] = Field(default_factory=list)
    truncated: bool = False


class GitGraphRef(BaseModel):
    name: str
    kind: Literal["head", "branch", "remote", "tag"]
    remote: str = ""


class GitGraphCommit(BaseModel):
    hash: str
    short_hash: str
    parents: list[str] = Field(default_factory=list)
    subject: str = ""
    author: str = ""
    relative_time: str = ""
    refs: list[GitGraphRef] = Field(default_factory=list)


class GitGraphResponse(BaseModel):
    is_git_repo: bool = False
    branch: str = ""
    commits: list[GitGraphCommit] = Field(default_factory=list)
    has_more: bool = False
    error: str | None = None


class GitSyncRequest(BaseModel):
    subpath: str = ""
    action: Literal["fetch", "pull", "push"]


class GitCommitDetailResponse(BaseModel):
    hash: str
    short_hash: str
    subject: str = ""
    author: str = ""
    relative_time: str = ""
    files: list[str] = Field(default_factory=list)
    diff: str = ""
    truncated: bool = False


class GitCheckpointCreateRequest(BaseModel):
    subpath: str = ""


class GitCheckpointCreateResponse(BaseModel):
    ok: bool
    is_git_repo: bool
    head_sha: str = ""
    stash_sha: str = ""
    clean: bool = True
    existing_untracked: list[str] = Field(default_factory=list)
    created_at: float = 0.0
    message: str = ""


class GitCheckpointRestoreRequest(BaseModel):
    subpath: str = ""
    head_sha: str = ""
    stash_sha: str = ""
    touched_files: list[str] = Field(default_factory=list)
    existing_untracked: list[str] = Field(default_factory=list)
    force: bool = False


class GitCheckpointRestoreResponse(BaseModel):
    ok: bool
    restored_files: list[str] = Field(default_factory=list)
    removed_files: list[str] = Field(default_factory=list)
    backup_stash_sha: str = ""
    message: str = ""


class JoinClusterRequest(BaseModel):
    router_url: str
    join_token: str = ""
    api_key: str = ""
    node_id: str = ""
    display_name: str = ""
    role: Literal["gpu", "unified", "cpu"] = "gpu"
    advertise_host: str = ""
    purge_router_data: bool = False
    dry_run: bool = False


class JoinClusterResult(BaseModel):
    ok: bool
    router_url: str
    node_id: str = ""
    router_public_key_pinned: bool = False
    stopped_services: list[str] = Field(default_factory=list)
    archived_path: str | None = None
    handled_files: list[str] = Field(default_factory=list)
    purged: bool = False
    dry_run: bool = False
    error: str | None = None


class SystemLogResponse(BaseModel):
    target: Literal["router", "agent", "llama", "tray"]
    path: str
    exists: bool
    lines: list[str] = Field(default_factory=list)
    total_lines: int = 0
    redacted: bool = True
    source: Literal["file", "journalctl", "missing"] = "file"
    host_label: str = ""
    node_id: str | None = None
    scope: Literal["router", "node"] = "router"


class ServiceItemStatus(BaseModel):
    target: Literal["router", "agent", "llama"]
    unit: str
    platform: str
    installed: bool = False
    active: bool = False
    status_text: str = "not installed"


class SystemServicesResponse(BaseModel):
    platform: str
    manager: Literal["systemd", "launchd", "task_scheduler", "none"]
    services: list[ServiceItemStatus] = Field(default_factory=list)
    host_label: str = ""
    node_id: str | None = None
    scope: Literal["router", "node"] = "router"


class ServiceRestartResponse(BaseModel):
    ok: bool
    target: str
    message: str


class SandboxPosture(BaseModel):
    node_id: str
    host_label: str = ""
    platform: str = ""
    tools_enabled: bool = False
    workspace_root: str = ""
    sandbox_backend: Literal["bwrap", "seatbelt", "appcontainer", "none"] = "none"
    sandbox_available: bool = False
    acl_configured: bool = False
    acl_default: str = "exec"
    acl_rule_count: int = 0
    online: bool = True
    error: str | None = None


class ClusterPostureResponse(BaseModel):
    nodes: list[SandboxPosture] = Field(default_factory=list)


# ── Strata Sparse-MoE Engine Schemas ─────────────────────────────────────────


