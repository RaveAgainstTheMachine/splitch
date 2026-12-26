"""Chat, artifacts, memory, swarm, and rules audit schemas."""

from __future__ import annotations

import time
from typing import Literal

from pydantic import BaseModel, Field


class AgentStepItem(BaseModel):
    title: str
    status: Literal["pending", "in_progress", "done", "skipped", "failed"] = "pending"


ArtifactKind = Literal["plan", "report", "diagram", "html", "code", "walkthrough"]
ArtifactStatus = Literal["draft", "awaiting_approval", "approved", "superseded"]
AgentMode = Literal["plan", "build"]


class ArtifactRecord(BaseModel):
    id: str
    conversation_id: str
    slug: str
    title: str
    kind: ArtifactKind = "report"
    status: ArtifactStatus = "draft"
    current_version: int = 1
    content: str
    summary: str = ""
    owner: str = "local"
    created_at: float
    updated_at: float


class ArtifactVersionRecord(BaseModel):
    id: str
    artifact_id: str
    version: int
    content: str
    change_note: str = ""
    created_at: float


class ArtifactUpdateRequest(BaseModel):
    title: str | None = None
    content: str | None = None
    summary: str | None = None
    change_note: str = "Manual edit"


class ArtifactApproveRequest(BaseModel):
    execute: bool = True


class ArtifactCommentRequest(BaseModel):
    comment: str
    line_range: str = ""


class ConversationSummary(BaseModel):
    id: str
    title: str
    model: str = "auto"
    exec_node: str = ""
    workspace_subpath: str = ""
    tools_enabled: bool = True
    web_search_enabled: bool = False
    swarm_enabled: bool = False
    vault_enabled: bool = False
    auto_approve: bool = False
    auto_compact: bool = True
    memory_mode: Literal["off", "read_only", "read_write"] = "read_write"
    agent_mode: AgentMode = "build"
    steps: list[AgentStepItem] = Field(default_factory=list)
    pinned: bool = False
    compacted_summary: str = ""
    compacted_through_ts: float = 0.0
    enabled_skills: list[str] = Field(default_factory=list)
    enabled_mcps: list[str] = Field(default_factory=list)
    system_prompt: str = ""
    parent_conversation_id: str = ""
    forked_from_message_id: str = ""
    owner: str = "local"
    owner_id: str = "admin"
    deleted_at: float | None = None
    created_at: float
    updated_at: float


class ForkConversationRequest(BaseModel):
    from_message_id: str = Field(min_length=1, max_length=64)
    title: str = ""
    fork_kv: bool = True
    exec_node: str | None = None
    workspace_subpath: str | None = None


class ForkConversationResponse(BaseModel):
    ok: bool = True
    conversation: ConversationSummary
    copied_messages: int = 0
    kv_forked: bool = False
    kv_node_id: str = ""
    kv_key: str = ""


class WorkspaceRecord(BaseModel):
    id: str
    node_id: str = ""
    subpath: str
    label: str = ""
    owner: str = "local"
    created_at: float
    updated_at: float


class ConversationCreate(BaseModel):
    title: str = "New Chat"
    model: str = "auto"
    exec_node: str = ""
    workspace_subpath: str = ""
    tools_enabled: bool = True
    web_search_enabled: bool = False
    swarm_enabled: bool | None = None
    vault_enabled: bool = False
    auto_approve: bool = False
    auto_compact: bool = True
    memory_mode: Literal["off", "read_only", "read_write"] = "read_write"
    agent_mode: AgentMode = "build"
    pinned: bool = False
    enabled_skills: list[str] = Field(default_factory=list)
    enabled_mcps: list[str] = Field(default_factory=list)
    system_prompt: str = ""


class WorkspaceDirListing(BaseModel):
    root: str
    subpath: str
    parent: str | None = None
    dirs: list[str] = Field(default_factory=list)


class ConversationUpdate(BaseModel):
    title: str | None = None
    model: str | None = None
    exec_node: str | None = None
    workspace_subpath: str | None = None
    tools_enabled: bool | None = None
    web_search_enabled: bool | None = None
    swarm_enabled: bool | None = None
    vault_enabled: bool | None = None
    auto_approve: bool | None = None
    auto_compact: bool | None = None
    memory_mode: Literal["off", "read_only", "read_write"] | None = None
    agent_mode: AgentMode | None = None
    steps: list[AgentStepItem] | None = None
    pinned: bool | None = None
    enabled_skills: list[str] | None = None
    enabled_mcps: list[str] | None = None
    system_prompt: str | None = None


class CompactResponse(BaseModel):
    ok: bool = True
    compacted: bool = False
    compacted_messages: int = 0
    kept_messages: int = 0
    summary: str = ""
    compacted_through_ts: float = 0.0
    estimated_tokens_before: int = 0
    estimated_tokens_after: int = 0
    boundary_kind: Literal["kv_snapshot", "turn_count"] = "turn_count"
    kv_invalidated: bool = False
    detail: str | None = None


MemoryKind = Literal["core", "fact", "decision", "gotcha", "preference"]
MemoryMode = Literal["off", "read_only", "read_write"]
MemorySource = Literal["user", "agent", "auto_distill"]


class MemoryRecord(BaseModel):
    id: str
    scope: str = "global"
    kind: MemoryKind = "fact"
    source: MemorySource = "user"
    content: str
    tags: list[str] = Field(default_factory=list)
    file_refs: list[str] = Field(default_factory=list)
    source_conv_id: str = ""
    importance: float = 0.5
    confidence: float = 1.0
    hit_count: int = 0
    owner: str = "local"
    created_at: float
    updated_at: float
    last_accessed_at: float


class MemoryCreateRequest(BaseModel):
    scope: str = "global"
    kind: MemoryKind = "fact"
    source: MemorySource = "user"
    content: str
    tags: list[str] = Field(default_factory=list)
    file_refs: list[str] = Field(default_factory=list)
    importance: float = 0.5
    confidence: float = 1.0


class MemoryUpdateRequest(BaseModel):
    scope: str | None = None
    kind: MemoryKind | None = None
    content: str | None = None
    tags: list[str] | None = None
    file_refs: list[str] | None = None
    importance: float | None = None


class MemorySearchResponse(BaseModel):
    query: str = ""
    items: list[MemoryRecord] = Field(default_factory=list)


class ConversationBulkRequest(BaseModel):
    ids: list[str] = Field(default_factory=list, min_length=1, max_length=500)


class ConversationBulkResponse(BaseModel):
    ok: bool = True
    affected_count: int = 0
    ids: list[str] = Field(default_factory=list)


class ChatMessageRecord(BaseModel):
    id: str
    conversation_id: str
    role: Literal["user", "assistant", "tool"]
    content: str = ""
    reasoning: str = ""
    images: list[str] = Field(default_factory=list)
    tool_calls: list[dict] = Field(default_factory=list)
    tool_call_id: str | None = None
    tool_name: str | None = None
    meta: dict = Field(default_factory=dict)
    created_at: float


class ChatMentionRef(BaseModel):
    kind: Literal["file", "artifact", "worker", "git_diff", "git_status"]
    value: str
    label: str = ""


class ChatSendRequest(BaseModel):
    content: str
    images: list[str] = Field(default_factory=list)
    mentions: list[ChatMentionRef] = Field(default_factory=list)
    invoke_skills: list[str] = Field(default_factory=list)
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    top_p: float | None = Field(default=None, ge=0.0, le=1.0)
    top_k: int | None = Field(default=None, ge=0, le=500)
    min_p: float | None = Field(default=None, ge=0.0, le=1.0)
    repeat_penalty: float | None = Field(default=None, ge=0.5, le=2.5)
    max_tokens: int | None = Field(default=None, ge=1, le=262144)
    seed: int | None = None
    stop: list[str] | None = None
    reasoning_effort: Literal["off", "low", "medium", "high", "xhigh"] | None = None
    enable_thinking: bool | None = None


class ApprovalDecision(BaseModel):
    approved: bool


SwarmAgentStatus = Literal[
    "queued", "running", "waiting", "blocked", "waiting_approval", "done", "error", "cancelled"
]
SwarmBoardPostKind = Literal["update", "artifact", "decision", "blocker", "handoff"]
WorkspaceMode = Literal["shared", "worktree"]


class SwarmAgentRecord(BaseModel):
    id: str
    run_id: str
    conversation_id: str
    role: str
    task: str
    model: str = "auto"
    node_id: str = ""
    readonly: bool = True
    workspace_mode: WorkspaceMode = "shared"
    worktree_subpath: str = ""
    depends_on: list[str] = Field(default_factory=list)
    held_locks: list[str] = Field(default_factory=list)
    status: SwarmAgentStatus = "queued"
    round: int = 0
    max_rounds: int = 8
    phase: str = "queued"
    active_tool: str | None = None
    result: str = ""
    error: str | None = None
    tokens_per_sec: float | None = None
    created_at: float
    updated_at: float


class WorktreeCreateRequest(BaseModel):
    subpath: str = ""
    agent_id: str
    run_id: str = ""


class WorktreeMergeRequest(BaseModel):
    subpath: str = ""
    agent_id: str
    strategy: Literal["ff", "squash"] = "squash"


class WorktreeFileDelta(BaseModel):
    path: str
    status: str = "M"
    additions: int = 0
    deletions: int = 0


class WorktreeDiffResponse(BaseModel):
    ok: bool = True
    agent_id: str = ""
    worktree_subpath: str = ""
    branch: str = ""
    files: list[WorktreeFileDelta] = Field(default_factory=list)
    diff: str = ""
    detail: str = ""


class WorktreeActionResponse(BaseModel):
    ok: bool = True
    agent_id: str = ""
    worktree_subpath: str = ""
    branch: str = ""
    conflicts: list[str] = Field(default_factory=list)
    detail: str = ""


class SwarmWorktreeSummaryItem(BaseModel):
    agent_id: str
    role: str
    node_id: str = ""
    worktree_subpath: str = ""
    branch: str = ""
    files: list[WorktreeFileDelta] = Field(default_factory=list)
    diff: str = ""
    overlaps: list[str] = Field(default_factory=list)


class SwarmWorktreeSummaryResponse(BaseModel):
    run_id: str
    items: list[SwarmWorktreeSummaryItem] = Field(default_factory=list)


class SwarmBoardPost(BaseModel):
    id: str
    run_id: str
    author_id: str
    author_role: str
    kind: SwarmBoardPostKind = "update"
    mentions: list[str] = Field(default_factory=list)
    content: str
    created_at: float


class SwarmBoardPostCreate(BaseModel):
    content: str
    kind: SwarmBoardPostKind = "update"
    mentions: list[str] = Field(default_factory=list)


class SwarmAgentSteerRequest(BaseModel):
    content: str


class SwarmRunRecord(BaseModel):
    id: str
    conversation_id: str
    status: Literal["running", "done", "error", "cancelled"] = "running"
    agents: list[SwarmAgentRecord] = Field(default_factory=list)
    created_at: float
    updated_at: float


class SwarmWorkerMessage(BaseModel):
    id: str
    agent_id: str
    role: Literal["user", "assistant", "tool"]
    content: str = ""
    reasoning: str = ""
    tool_calls: list[dict] = Field(default_factory=list)
    tool_call_id: str | None = None
    tool_name: str | None = None
    meta: dict = Field(default_factory=dict)
    created_at: float


# ── Image & Video Generation (Unified Media Plane) ───────────────────────────



class PromptPersona(BaseModel):
    id: str = Field(..., min_length=1, max_length=64)
    name: str = Field(..., min_length=1, max_length=80)
    prompt: str = Field(default="", max_length=16000)


class ChatRulesConfig(BaseModel):
    global_rules: str = Field(default="", max_length=16000)
    personas: list[PromptPersona] = Field(default_factory=list)


class RuleSourceInfo(BaseModel):
    id: str
    label: str
    scope: Literal["global", "workspace", "session"]
    tokens: int = 0
    sha256_short: str = ""
    preview: str = ""


class GuardrailCheckInfo(BaseModel):
    id: str
    label: str
    enforced: bool
    detail: str = ""


class RulesAuditSnapshot(BaseModel):
    sources: list[RuleSourceInfo] = Field(default_factory=list)
    guardrails: list[GuardrailCheckInfo] = Field(default_factory=list)
    total_rule_tokens: int = 0
    blocked_count: int = 0
    verified_edits: int = 0
    checked_at: float = Field(default_factory=time.time)


class AgentsMdPayload(BaseModel):
    content: str = ""
    exists: bool = True
    path: str = "AGENTS.md"


class AgentsMdWriteRequest(BaseModel):
    subpath: str = ""
    content: str = Field(default="", max_length=256000)


ScheduleTriggerKind = Literal["once", "interval", "cron"]
ScheduleMisfirePolicy = Literal["skip", "run_once"]
ScheduleCapabilityScope = Literal["read_only"]
ScheduleRunStatus = Literal[
    "queued",
    "running",
    "deferred_gaming",
    "skipped_overlap",
    "succeeded",
    "failed",
    "timed_out",
    "cancelled",
]


class ScheduledTaskCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    prompt: str = Field(min_length=1, max_length=16000)
    model_or_alias: str = "auto"
    trigger_kind: ScheduleTriggerKind
    trigger_spec: str = Field(min_length=1, max_length=120)
    timezone: str = "UTC"
    enabled: bool = True
    max_runs: int | None = Field(default=None, ge=1)
    timeout_s: float = Field(default=180.0, ge=5.0, le=1800.0)
    misfire_policy: ScheduleMisfirePolicy = "skip"
    defer_during_gaming: bool = True
    idle_gpu_only: bool = False
    exec_node: str = ""
    workspace_subpath: str = ""
    vault_enabled: bool = False
    notify_on_complete: bool = False
    notify_on_failure: bool = True


class ScheduledTaskUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    prompt: str | None = Field(default=None, min_length=1, max_length=16000)
    model_or_alias: str | None = None
    trigger_kind: ScheduleTriggerKind | None = None
    trigger_spec: str | None = Field(default=None, min_length=1, max_length=120)
    timezone: str | None = None
    enabled: bool | None = None
    max_runs: int | None = Field(default=None, ge=1)
    timeout_s: float | None = Field(default=None, ge=5.0, le=1800.0)
    misfire_policy: ScheduleMisfirePolicy | None = None
    defer_during_gaming: bool | None = None
    idle_gpu_only: bool | None = None
    exec_node: str | None = None
    workspace_subpath: str | None = None
    vault_enabled: bool | None = None
    notify_on_complete: bool | None = None
    notify_on_failure: bool | None = None


class ScheduledTaskRecord(BaseModel):
    id: str
    name: str
    prompt: str
    model_or_alias: str = "auto"
    trigger_kind: ScheduleTriggerKind
    trigger_spec: str
    timezone: str = "UTC"
    enabled: bool = True
    next_run_at: float | None = None
    last_run_at: float | None = None
    run_count: int = 0
    max_runs: int | None = None
    timeout_s: float = 180.0
    misfire_policy: ScheduleMisfirePolicy = "skip"
    defer_during_gaming: bool = True
    idle_gpu_only: bool = False
    exec_node: str = ""
    workspace_subpath: str = ""
    capability_scope: ScheduleCapabilityScope = "read_only"
    vault_enabled: bool = False
    notify_on_complete: bool = False
    notify_on_failure: bool = True
    owner: str = "local"
    created_at: float
    updated_at: float


class ScheduledTaskRunRecord(BaseModel):
    id: str
    task_id: str
    conversation_id: str = ""
    status: ScheduleRunStatus
    started_at: float
    finished_at: float | None = None
    duration_ms: float | None = None
    node_id: str = ""
    model: str = ""
    error: str | None = None
    summary: str = ""

