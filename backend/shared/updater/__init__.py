"""
Splitch Environment Doctor & Self-Updater.

Re-exports the complete public and internal updater/doctor API for backward compatibility
across CLI, router, agent, desktop, doctor_registry, and test callers.
"""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys

import httpx

from .bundle import (
    _HEX_SHA_RE,
    _MAX_BUNDLE_ZIP_BYTES,
    _SAFE_BUNDLE_TAG_RE,
    _has_other_venv_python_procs,
    _is_benign_uv_lock_error,
    _perform_bundle_update,
    parse_sha256sums,
    verify_sha256_file,
    write_windows_update_helper,
)
from .doctor import fix_doctor_issues, run_doctor
from .env import (
    _find_git_bin,
    _find_node_bin,
    _meta_path,
    _parse_major,
    _rebuild_dashboard_bundle,
    _run,
    _should_include_desktop_extra,
    _uv_sync_cmd,
    read_install_meta,
    resolve_app_dir,
    write_install_meta,
)
from .git_ops import (
    _dirty_entries,
    _only_benign_drift,
    _resolve_update_remote,
    _restore_benign_drift,
    check_update,
    perform_update,
)
from .models import (
    DEFAULT_REPO_URL,
    LEGACY_PLACEHOLDER_REPO_URLS,
    CheckStatus,
    DoctorCheck,
    DoctorReport,
    UpdateResult,
    UpdateStatus,
)
from .probes import (
    _check_engine_services,
    _detect_accelerator,
    _detect_gpu_summary,
    _extract_slot_save_path_from_args,
    _probe_local_engines,
    _probe_local_media_engines,
    _read_active_llama_exec_args,
)
from .rollback import _rollback_git, perform_rollback
from .services import (
    _WIN_ALLOWED_TASKS,
    _build_win_task_restart_script,
    _restart_active_services,
    _restart_detached_agent,
    _restart_detached_process,
    _restart_win_scheduled_tasks,
    _touch_tray_restart_stamp,
    reconcile_os_services,
)

__all__ = [
    "DEFAULT_REPO_URL",
    "LEGACY_PLACEHOLDER_REPO_URLS",
    "_HEX_SHA_RE",
    "_MAX_BUNDLE_ZIP_BYTES",
    "_SAFE_BUNDLE_TAG_RE",
    "_WIN_ALLOWED_TASKS",
    "CheckStatus",
    "DoctorCheck",
    "DoctorReport",
    "UpdateResult",
    "UpdateStatus",
    "_build_win_task_restart_script",
    "_check_engine_services",
    "_detect_accelerator",
    "_detect_gpu_summary",
    "_dirty_entries",
    "_extract_slot_save_path_from_args",
    "_find_git_bin",
    "_find_node_bin",
    "_has_other_venv_python_procs",
    "_is_benign_uv_lock_error",
    "_meta_path",
    "_only_benign_drift",
    "_parse_major",
    "_perform_bundle_update",
    "_probe_local_engines",
    "_probe_local_media_engines",
    "_read_active_llama_exec_args",
    "_rebuild_dashboard_bundle",
    "_resolve_update_remote",
    "_restart_active_services",
    "_restart_detached_agent",
    "_restart_detached_process",
    "_restart_win_scheduled_tasks",
    "_restore_benign_drift",
    "_rollback_git",
    "_run",
    "_should_include_desktop_extra",
    "_touch_tray_restart_stamp",
    "_uv_sync_cmd",
    "check_update",
    "fix_doctor_issues",
    "httpx",
    "os",
    "parse_sha256sums",
    "perform_rollback",
    "perform_update",
    "platform",
    "read_install_meta",
    "reconcile_os_services",
    "resolve_app_dir",
    "run_doctor",
    "shutil",
    "subprocess",
    "sys",
    "verify_sha256_file",
    "write_install_meta",
    "write_windows_update_helper",
]
