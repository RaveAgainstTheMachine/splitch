"""Cross-Model Second Opinion & Executable Verification schemas."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

ReviewMode = Literal["compare", "security_review"]
ReviewVerdict = Literal["approve", "caution", "block", "unknown"]


class ExternalReviewerConfig(BaseModel):
    label: str = Field(default="External", max_length=64)
    base_url: str = Field(min_length=8, max_length=512)
    model: str = Field(min_length=1, max_length=128)
    vault_secret_name: str = Field(default="", max_length=128)


class SecondOpinionRequest(BaseModel):
    prompt: str = Field(min_length=1, max_length=64_000)
    models: list[str] = Field(default_factory=list, max_length=6)
    mode: ReviewMode = "compare"
    external_upstreams: list[ExternalReviewerConfig] = Field(default_factory=list, max_length=3)
    shared_prefix: str = Field(default="", max_length=32_000)
    verify_command: str = Field(default="", max_length=512)
    exec_node: str = Field(default="", max_length=64)
    workspace_subpath: str = Field(default="", max_length=256)
    synthesize: bool = True
    synthesizer_model: str = Field(default="", max_length=128)
    temperature: float = Field(default=0.2, ge=0.0, le=2.0)
    max_tokens: int = Field(default=1024, ge=64, le=8192)


class ReviewerResponseItem(BaseModel):
    reviewer_id: str
    requested_model: str
    resolved_model: str
    node_id: str
    family: str
    leaves_machine: bool = False
    ok: bool = True
    verdict: ReviewVerdict = "unknown"
    content: str = ""
    error: str | None = None
    duration_ms: float = 0.0
    tokens_per_sec: float | None = None
    kv_prefix_hit: bool = False


class VerificationProbeResult(BaseModel):
    command: str
    ran: bool = False
    ok: bool = False
    exit_code: int | None = None
    sandbox: str = "unknown"
    node_id: str = ""
    stdout_excerpt: str = ""
    stderr_excerpt: str = ""
    duration_ms: float = 0.0
    detail: str = ""


class SecondOpinionResult(BaseModel):
    id: str
    timestamp: float
    mode: ReviewMode
    security_sensitive_detected: bool = False
    security_triggers: list[str] = Field(default_factory=list)
    reviewers: list[ReviewerResponseItem] = Field(default_factory=list)
    distinct_families: list[str] = Field(default_factory=list)
    same_family_warning: bool = False
    diversity_weight: float = 1.0
    consensus_verdict: ReviewVerdict = "unknown"
    overall_verdict: ReviewVerdict = "unknown"
    verification: VerificationProbeResult | None = None
    outranked_by_verification: bool = False
    disagreements: list[str] = Field(default_factory=list)
    synthesis_summary: str = ""
    has_external_reviewers: bool = False
    owner: str = "local"


class ReviewCandidateModel(BaseModel):
    model: str
    node_id: str
    family: str
    loaded: bool = False


class ReviewCandidatesResponse(BaseModel):
    candidates: list[ReviewCandidateModel] = Field(default_factory=list)
    recommended: list[str] = Field(default_factory=list)
