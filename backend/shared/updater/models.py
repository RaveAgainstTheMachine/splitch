"""Updater and environment doctor constants and Pydantic response models."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from backend.version import __version__ as VERSION

CheckStatus = Literal["ok", "warn", "error", "info"]

DEFAULT_REPO_URL = "https://github.com/RaveAgainstTheMachine/splitch.git"
LEGACY_PLACEHOLDER_REPO_URLS = frozenset(
    {
        "https://github.com/splitch-ai/splitch.git",
        "https://github.com/splitch/splitch.git",
    }
)


class DoctorCheck(BaseModel):
    name: str
    status: CheckStatus
    summary: str
    detail: str | None = None
    fix: str | None = None


class DoctorReport(BaseModel):
    version: str = VERSION
    platform: str
    arch: str
    app_dir: str
    data_root: str
    install_mode: str = "source"
    ok: bool = True
    checks: list[DoctorCheck] = Field(default_factory=list)


class UpdateStatus(BaseModel):
    version: str = VERSION
    app_dir: str
    install_mode: str = "source"
    is_git_repo: bool = False
    branch: str = ""
    local_sha: str = ""
    remote_sha: str = ""
    remote_version: str = ""
    dirty: bool = False
    behind_count: int = 0
    ahead_count: int = 0
    update_available: bool = False
    recent_remote_commits: list[str] = Field(default_factory=list)
    error: str | None = None


class UpdateResult(BaseModel):
    ok: bool = True
    updated: bool = False
    rolled_back: bool = False
    previous_sha: str = ""
    current_sha: str = ""
    commits_pulled: int = 0
    ui_rebuilt: bool = False
    restarted_services: list[str] = Field(default_factory=list)
    steps: list[str] = Field(default_factory=list)
    error: str | None = None
