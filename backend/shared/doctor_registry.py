"""
Version-Synced Doctor Repair Registry for Splitch.

Centralizes all declarative diagnose-and-repair rules covering both the latest
release and every historical installation era (`v0.44` -> `v0.72+`).

Rules are executed by `run_doctor()` and `fix_doctor_issues()` in
`backend/shared/updater.py` and verified for completeness + idempotency by
`tests/test_doctor_migrations.py`.
"""

from __future__ import annotations

import contextlib
import importlib.util
import os
import plistlib
import shlex
import shutil
import sqlite3
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from backend.shared.breadcrumb import breadcrumb_path, read_breadcrumb, write_breadcrumb
from backend.shared.engines import install_llama_service, read_engine_meta
from backend.version import __version__ as VERSION

if TYPE_CHECKING:
    from backend.shared.updater import DoctorCheck

# Must stay synchronized with MAJOR.MINOR of `backend.version.__version__`
# (enforced by `scripts/preflight.sh` step 1b, CI, and `tests/test_doctor_migrations.py`).
DOCTOR_COMPAT_VERSION: str = ".".join(VERSION.split(".")[:2])


@dataclass
class DoctorContext:
    app_dir: Path
    data_root: Path
    data_dir: Path
    meta: dict[str, Any]
    install_mode: str = "source"
    auto_apply_service_install: bool = False


@dataclass(frozen=True)
class DoctorRepairRule:
    id: str
    introduced_in: str
    check_name: str
    description: str
    detect: Callable[[DoctorContext], DoctorCheck | None]
    repair: Callable[[DoctorContext, DoctorCheck | None], list[str]]
    auto_fix: bool = True


_MANAGED_LLAMA_VALUE_FLAGS = (
    "--ctx-size",
    "-c",
    "--cache-type-k",
    "-ctk",
    "--cache-type-v",
    "-ctv",
    "--flash-attn",
    "-fa",
    "--models-max",
    "--sleep-idle-seconds",
    "--parallel",
    "-np",
    "--cache-ram",
    "-cram",
)


def _storage_root(ctx: DoctorContext) -> str:
    return (
        os.getenv("SPLITCH_STORAGE_PATH", "").strip()
        or str(ctx.meta.get("storage_path") or "").strip()
        or str(ctx.data_root / "models")
    )


def _keep_non_slot_managed_flags(exec_args: list[str]) -> list[str]:
    keep: list[str] = []
    i = 0
    while i < len(exec_args):
        tok = exec_args[i]
        if tok == "--slot-save-path":
            i += 2
            continue
        if tok.startswith("--slot-save-path="):
            i += 1
            continue
        if tok in _MANAGED_LLAMA_VALUE_FLAGS and i + 1 < len(exec_args):
            keep.extend([tok, exec_args[i + 1]])
            i += 2
            continue
        i += 1
    return keep


def _is_ephemeral_or_missing_dir(slot_path: str) -> tuple[bool, str]:
    sp = Path(slot_path).expanduser()
    tmp_roots = [Path("/tmp"), Path(tempfile.gettempdir())]
    with contextlib.suppress(OSError):
        sp_res = sp.resolve()
        for tr in tmp_roots:
            tr_res = tr.resolve()
            if sp_res == tr_res or sp_res.is_relative_to(tr_res):
                return True, "points to ephemeral /tmp path"
    if not sp.is_dir():
        return True, "directory does not exist"
    return False, ""


def _write_systemd_llama_dropin(llama_unit: str, exec_args: list[str], slot_val: str | None) -> Path:
    dropin_dir = Path.home() / ".config" / "systemd" / "user" / f"{llama_unit}.d"
    dropin_dir.mkdir(parents=True, exist_ok=True)
    dropin_file = dropin_dir / "99-splitch-runtime.conf"
    mkdir_line = ""
    if slot_val:
        mkdir_bin = shutil.which("mkdir") or "/usr/bin/mkdir"
        mkdir_line = f"ExecStartPre={shlex.quote(mkdir_bin)} -p {shlex.quote(slot_val)}\n"
    dropin_file.write_text(
        f"[Service]\n{mkdir_line}ExecStart=\nExecStart={' '.join(shlex.quote(a) for a in exec_args)}\n",
        encoding="utf-8",
    )
    return dropin_file


def _reload_llama_service(kind: str, llama_unit: str) -> list[str]:
    from backend.shared.updater import _run

    actions: list[str] = []
    if kind == "systemd" and shutil.which("systemctl"):
        _run(["systemctl", "--user", "daemon-reload"], timeout=8.0)
        _run(["systemctl", "--user", "reset-failed", llama_unit], timeout=5.0)
        rc_r, _, _ = _run(["systemctl", "--user", "restart", llama_unit], timeout=12.0)
        if rc_r == 0:
            actions.append(f"Restarted {llama_unit}")
    elif kind == "launchd" and shutil.which("launchctl"):
        uid = os.getuid()
        rc_k, _, _ = _run(["launchctl", "kickstart", "-k", f"gui/{uid}/{llama_unit}"], timeout=10.0)
        if rc_k == 0:
            actions.append(f"Restarted LaunchAgent {llama_unit}")
    return actions


# ---------------------------------------------------------------------------
# Rule 1 (v0.44.0): legacy_placeholder_repo_url
# ---------------------------------------------------------------------------


def _detect_legacy_placeholder_repo_url(ctx: DoctorContext) -> DoctorCheck | None:
    from backend.shared.updater import (
        DEFAULT_REPO_URL,
        LEGACY_PLACEHOLDER_REPO_URLS,
        DoctorCheck,
        _run,
    )

    git_bin = shutil.which("git") or shutil.which("git.exe") or "git"
    origin_url = ""
    if (ctx.app_dir / ".git").is_dir():
        rc, out, _ = _run([git_bin, "remote", "get-url", "origin"], cwd=ctx.app_dir)
        if rc == 0:
            origin_url = out.strip()
    meta_repo = str(ctx.meta.get("repo_url") or "").strip()
    if origin_url in LEGACY_PLACEHOLDER_REPO_URLS or meta_repo in LEGACY_PLACEHOLDER_REPO_URLS:
        bad_val = origin_url if origin_url in LEGACY_PLACEHOLDER_REPO_URLS else meta_repo
        return DoctorCheck(
            name="repo_origin",
            status="warn",
            summary=f"Legacy placeholder repo URL detected: {bad_val}",
            detail=str(ctx.app_dir),
            fix=f"Run `splitch doctor --fix` to update origin to {DEFAULT_REPO_URL}",
        )
    return None


def _repair_legacy_placeholder_repo_url(
    ctx: DoctorContext, _check: DoctorCheck | None
) -> list[str]:
    from backend.shared.updater import (
        DEFAULT_REPO_URL,
        LEGACY_PLACEHOLDER_REPO_URLS,
        _run,
        read_install_meta,
        write_install_meta,
    )

    actions: list[str] = []
    git_bin = shutil.which("git") or shutil.which("git.exe") or "git"
    if (ctx.app_dir / ".git").is_dir():
        rc, out, _ = _run([git_bin, "remote", "get-url", "origin"], cwd=ctx.app_dir)
        if rc == 0 and out.strip() in LEGACY_PLACEHOLDER_REPO_URLS:
            rc_set, _, _ = _run(
                [git_bin, "remote", "set-url", "origin", DEFAULT_REPO_URL], cwd=ctx.app_dir
            )
            if rc_set == 0:
                actions.append(f"Updated git origin remote to {DEFAULT_REPO_URL}")

    meta = read_install_meta()
    meta_repo = str(meta.get("repo_url") or ctx.meta.get("repo_url") or "").strip()
    if meta_repo in LEGACY_PLACEHOLDER_REPO_URLS:
        meta["repo_url"] = DEFAULT_REPO_URL
        write_install_meta(meta)
        ctx.meta["repo_url"] = DEFAULT_REPO_URL
        actions.append(f"Updated install_meta.json repo_url to {DEFAULT_REPO_URL}")

    bc = read_breadcrumb()
    if str(bc.get("repo_url") or "").strip() in LEGACY_PLACEHOLDER_REPO_URLS:
        write_breadcrumb({"repo_url": DEFAULT_REPO_URL})
        actions.append(f"Updated install.json breadcrumb repo_url to {DEFAULT_REPO_URL}")
    return actions


# ---------------------------------------------------------------------------
# Rule 2 (v0.55.0): legacy_http_desktop_url
# ---------------------------------------------------------------------------


def _detect_legacy_http_desktop_url(ctx: DoctorContext) -> DoctorCheck | None:
    from backend.shared.updater import DoctorCheck

    if not (ctx.data_root / "desktop.json").is_file():
        return None
    with contextlib.suppress(ImportError, OSError, ValueError):
        from backend.desktop.shortcuts import _check_router_healthy, load_desktop_config

        dcfg = load_desktop_config()
        rurl = dcfg.router_url.rstrip("/")
        if rurl.startswith("http://"):
            https_url = "https://" + rurl.removeprefix("http://")
            if not _check_router_healthy(rurl, timeout=1.5) and _check_router_healthy(
                https_url, timeout=1.5
            ):
                return DoctorCheck(
                    name="desktop_router",
                    status="warn",
                    summary=f"desktop.json uses http:// while router serves {https_url}",
                    fix="Run: splitch doctor --fix (auto-upgrades desktop.json to https://)",
                )
    return None


def _repair_legacy_http_desktop_url(
    ctx: DoctorContext, _check: DoctorCheck | None
) -> list[str]:
    if not (ctx.data_root / "desktop.json").is_file():
        return []
    with contextlib.suppress(ImportError, OSError, ValueError):
        from backend.desktop.shortcuts import (
            _check_router_healthy,
            load_desktop_config,
            save_desktop_config,
        )

        dcfg = load_desktop_config()
        rurl = dcfg.router_url.rstrip("/")
        if rurl.startswith("http://"):
            https_url = "https://" + rurl.removeprefix("http://")
            if _check_router_healthy(https_url, timeout=1.5):
                dcfg.router_url = https_url
                save_desktop_config(dcfg)
                return [f"Upgraded desktop.json router_url to {https_url}"]
    return []


# ---------------------------------------------------------------------------
# Rule 3 (v0.71.1): legacy_install_meta_to_breadcrumb
# ---------------------------------------------------------------------------


def _detect_legacy_install_meta_to_breadcrumb(ctx: DoctorContext) -> DoctorCheck | None:
    from backend.shared.updater import DoctorCheck

    meta_file = ctx.data_root / "install_meta.json"
    if not meta_file.is_file():
        return None
    bc_file = breadcrumb_path()
    if not bc_file.is_file():
        return DoctorCheck(
            name="breadcrumb",
            status="warn",
            summary="Legacy install_meta.json found without canonical breadcrumb install.json",
            detail=str(bc_file),
            fix="Run `splitch doctor --fix` to migrate install_meta.json into canonical breadcrumb",
        )
    bc = read_breadcrumb()
    if not str(bc.get("install_dir") or "").strip():
        return DoctorCheck(
            name="breadcrumb",
            status="warn",
            summary="Canonical breadcrumb install.json is missing install_dir",
            detail=str(bc_file),
            fix="Run `splitch doctor --fix` to populate canonical breadcrumb from install_meta.json",
        )
    return None


def _repair_legacy_install_meta_to_breadcrumb(
    ctx: DoctorContext, _check: DoctorCheck | None
) -> list[str]:
    from backend.shared.updater import read_install_meta

    meta_file = ctx.data_root / "install_meta.json"
    if not meta_file.is_file():
        return []
    meta = dict(read_install_meta())
    if not meta:
        meta = dict(ctx.meta)
    install_dir = str(meta.get("install_dir") or meta.get("app_dir") or ctx.app_dir)
    updates: dict[str, Any] = {
        "install_dir": install_dir,
        "data_root": str(meta.get("data_root") or ctx.data_root),
        "mode": str(meta.get("mode") or ctx.install_mode),
        "branch": str(meta.get("branch") or "main"),
        "repo_url": str(meta.get("repo_url") or ""),
        "storage_path": str(meta.get("storage_path") or ""),
        "bin_dir": str(meta.get("bin_dir") or ""),
        "agent_only": bool(meta.get("agent_only", False)),
    }
    target = write_breadcrumb(updates)
    return [f"Migrated legacy install_meta.json to canonical breadcrumb ({target})"]


# ---------------------------------------------------------------------------
# Rule 4 (v0.71.1): benign_uv_lock_drift
# ---------------------------------------------------------------------------


def _detect_benign_uv_lock_drift(ctx: DoctorContext) -> DoctorCheck | None:
    from backend.shared.updater import DoctorCheck, _dirty_entries, _only_benign_drift

    mode = str(ctx.meta.get("mode") or ctx.install_mode or "")
    git_bin = shutil.which("git") or shutil.which("git.exe") or "git"
    if mode != "managed" or not (ctx.app_dir / ".git").is_dir():
        return None
    dirty_now = _dirty_entries(ctx.app_dir, git_bin)
    if dirty_now and _only_benign_drift(ctx.app_dir, git_bin, dirty_now):
        return DoctorCheck(
            name="git_drift",
            status="warn",
            summary=f"Benign managed checkout drift ({len(dirty_now)} file(s): uv.lock/filemode)",
            detail=", ".join(dirty_now[:5]),
            fix="Run `splitch doctor --fix` to restore benign managed checkout drift",
        )
    return None


def _repair_benign_uv_lock_drift(ctx: DoctorContext, _check: DoctorCheck | None) -> list[str]:
    from backend.shared.updater import (
        _dirty_entries,
        _only_benign_drift,
        _restore_benign_drift,
    )

    mode = str(ctx.meta.get("mode") or ctx.install_mode or "")
    git_bin = shutil.which("git") or shutil.which("git.exe") or "git"
    if mode != "managed" or not (ctx.app_dir / ".git").is_dir():
        return []
    dirty_now = _dirty_entries(ctx.app_dir, git_bin)
    if dirty_now and _only_benign_drift(ctx.app_dir, git_bin, dirty_now):
        restored = _restore_benign_drift(ctx.app_dir, git_bin, dirty_now)
        if restored:
            return [f"Restored benign managed checkout drift: {', '.join(restored)}"]
    return []


# ---------------------------------------------------------------------------
# Rule 5 (v0.71.1): ephemeral_or_missing_kv_path
# ---------------------------------------------------------------------------


def _detect_ephemeral_or_missing_kv_path(_ctx: DoctorContext) -> DoctorCheck | None:
    from backend.shared.updater import (
        DoctorCheck,
        _extract_slot_save_path_from_args,
        _read_active_llama_exec_args,
    )

    kind, _llama_unit, cfg_path, exec_args = _read_active_llama_exec_args()
    if kind == "none" or cfg_path is None or not exec_args:
        return None
    slot_path = _extract_slot_save_path_from_args(exec_args)
    if not slot_path:
        return None
    is_bad, reason = _is_ephemeral_or_missing_dir(slot_path)
    if is_bad:
        return DoctorCheck(
            name="engine_config",
            status="error",
            summary=f"--slot-save-path {reason}: {slot_path}",
            detail=str(cfg_path),
            fix="Run `splitch doctor --fix` to restore persistent <storage_path>/.splitch_kv_cache",
        )
    return None


def _repair_ephemeral_or_missing_kv_path(
    ctx: DoctorContext, _check: DoctorCheck | None
) -> list[str]:
    from backend.agent.engine_config_routes import strip_llama_managed_flags
    from backend.shared.updater import _read_active_llama_exec_args

    kind, llama_unit, cfg_path, exec_args = _read_active_llama_exec_args()
    if kind == "none" or cfg_path is None or not exec_args:
        return []

    actions: list[str] = []
    default_kv = Path(_storage_root(ctx)) / ".splitch_kv_cache"
    default_kv.mkdir(parents=True, exist_ok=True)
    cleaned = strip_llama_managed_flags(list(exec_args))
    keep_flags = _keep_non_slot_managed_flags(exec_args)
    new_exec = cleaned + keep_flags + ["--slot-save-path", str(default_kv)]

    # Also align binary if managed shim exists so combined repairs stay coherent
    managed_shim = str(read_engine_meta().get("shim_path") or "").strip()
    if managed_shim and Path(managed_shim).is_file() and new_exec[0] != managed_shim:
        new_exec[0] = managed_shim

    if kind == "systemd":
        dropin = _write_systemd_llama_dropin(llama_unit, new_exec, str(default_kv))
        actions.append(f"Restored persistent --slot-save-path to {default_kv} in {dropin}")
        actions.extend(_reload_llama_service(kind, llama_unit))
    elif kind == "launchd":
        with contextlib.suppress(OSError, plistlib.InvalidFileException, ValueError):
            plist_data = plistlib.loads(cfg_path.read_bytes())
            plist_data["ProgramArguments"] = new_exec
            cfg_path.write_bytes(plistlib.dumps(plist_data))
            actions.append(f"Restored persistent --slot-save-path to {default_kv} in {cfg_path}")
            actions.extend(_reload_llama_service(kind, llama_unit))
    return actions


# ---------------------------------------------------------------------------
# Rule 6 (v0.71.1): engine_binary_alignment
# ---------------------------------------------------------------------------


def _detect_engine_binary_alignment(_ctx: DoctorContext) -> DoctorCheck | None:
    from backend.shared.updater import DoctorCheck, _read_active_llama_exec_args

    kind, llama_unit, cfg_path, exec_args = _read_active_llama_exec_args()
    if kind == "none" or cfg_path is None or not exec_args:
        return None
    eng_meta = read_engine_meta()
    managed_shim = str(eng_meta.get("shim_path") or "").strip()
    managed_bin = str(eng_meta.get("binary_path") or "").strip()
    svc_bin = exec_args[0]
    if managed_shim and svc_bin not in (managed_shim, managed_bin):
        managed_tag = str(eng_meta.get("tag") or "managed")
        return DoctorCheck(
            name="engine_binary_alignment",
            status="warn",
            summary=f"{llama_unit} uses {svc_bin} instead of managed {managed_shim} ({managed_tag})",
            detail=str(cfg_path),
            fix="Run `splitch doctor --fix` or point ExecStart to the managed shim",
        )
    return None


def _repair_engine_binary_alignment(
    _ctx: DoctorContext, _check: DoctorCheck | None
) -> list[str]:
    from backend.shared.updater import (
        _extract_slot_save_path_from_args,
        _read_active_llama_exec_args,
    )

    kind, llama_unit, cfg_path, exec_args = _read_active_llama_exec_args()
    managed_shim = str(read_engine_meta().get("shim_path") or "").strip()
    if (
        kind == "none"
        or cfg_path is None
        or not exec_args
        or not managed_shim
        or not Path(managed_shim).is_file()
        or exec_args[0] == managed_shim
    ):
        return []

    actions: list[str] = []
    new_exec = list(exec_args)
    new_exec[0] = managed_shim
    if kind == "systemd":
        slot_val = _extract_slot_save_path_from_args(new_exec)
        _write_systemd_llama_dropin(llama_unit, new_exec, slot_val)
        actions.append(f"Aligned {llama_unit} ExecStart to managed {managed_shim}")
        actions.extend(_reload_llama_service(kind, llama_unit))
    elif kind == "launchd":
        with contextlib.suppress(OSError, plistlib.InvalidFileException, ValueError):
            plist_data = plistlib.loads(cfg_path.read_bytes())
            plist_data["ProgramArguments"] = new_exec
            cfg_path.write_bytes(plistlib.dumps(plist_data))
            actions.append(f"Aligned {llama_unit} ProgramArguments to managed {managed_shim}")
            actions.extend(_reload_llama_service(kind, llama_unit))
    return actions


# ---------------------------------------------------------------------------
# Rule 7 (v0.72.0): sqlite_schema_migrations
# ---------------------------------------------------------------------------


def _sqlite_schema_gaps(db_path: Path) -> list[str]:
    gaps: list[str] = []
    with sqlite3.connect(db_path, timeout=2.0) as conn:
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "conversations" in tables:
            cols = {
                row[1]
                for row in conn.execute("PRAGMA table_info(conversations)").fetchall()
            }
            for req in ("vault_enabled", "owner_id"):
                if req not in cols:
                    gaps.append(f"conversations.{req}")
        if "workspaces" not in tables:
            gaps.append("table:workspaces")
    return gaps


def _detect_sqlite_schema_migrations(ctx: DoctorContext) -> DoctorCheck | None:
    from backend.shared.updater import DoctorCheck

    db_path = ctx.data_dir / "chats.db"
    if not db_path.is_file():
        return None
    try:
        gaps = _sqlite_schema_gaps(db_path)
    except sqlite3.Error as exc:
        return DoctorCheck(
            name="sqlite_schema",
            status="error",
            summary=f"SQLite schema check failed: {exc}",
            detail=str(db_path),
            fix="Run `splitch doctor --fix` to apply idempotent SQLite migrations",
        )
    if gaps:
        return DoctorCheck(
            name="sqlite_schema",
            status="warn",
            summary=f"chats.db missing v0.72 schema items: {', '.join(gaps)}",
            detail=str(db_path),
            fix="Run `splitch doctor --fix` to apply idempotent SQLite migrations",
        )
    return None


def _repair_sqlite_schema_migrations(
    ctx: DoctorContext, _check: DoctorCheck | None
) -> list[str]:
    db_path = ctx.data_dir / "chats.db"
    if not db_path.is_file():
        return []
    from backend.router.chat_store import ChatStore

    ChatStore(db_path)
    return [f"Applied idempotent SQLite schema migrations to {db_path}"]


# ---------------------------------------------------------------------------
# Rule 8 (v0.72.1): missing_engine_service
# ---------------------------------------------------------------------------


def _llama_service_exists() -> bool:
    if sys.platform.startswith("linux"):
        return (Path.home() / ".config" / "systemd" / "user" / "splitch-llama.service").is_file()
    if sys.platform == "darwin":
        agents_dir = Path.home() / "Library" / "LaunchAgents"
        return any(
            (agents_dir / f"{lb}.plist").is_file()
            for lb in ("com.splitch.llama", "ai.splitch.llama")
        )
    return True


def _has_gguf_models(storage_root: str) -> bool:
    sdir = Path(storage_root).expanduser()
    if not sdir.is_dir():
        return False
    try:
        return any(sdir.rglob("*.gguf"))
    except OSError:
        return False


def _detect_missing_engine_service(ctx: DoctorContext) -> DoctorCheck | None:
    from backend.shared.updater import DoctorCheck

    if sys.platform == "win32":
        return None
    if _llama_service_exists():
        return None
    eng_meta = read_engine_meta()
    shim_path = str(eng_meta.get("shim_path") or "").strip()
    if not shim_path or not Path(shim_path).is_file():
        return None
    storage_root = _storage_root(ctx)
    if not _has_gguf_models(storage_root):
        return None
    return DoctorCheck(
        name="engine_service",
        status="warn",
        summary=(
            "Managed llama.cpp and GGUF models exist, but no persistent "
            "llama-server user service is installed"
        ),
        detail=f"shim={shim_path}, models={storage_root}",
        fix="Run `splitch engine install-service` or `splitch doctor --fix`",
    )


def _repair_missing_engine_service(
    ctx: DoctorContext, _check: DoctorCheck | None
) -> list[str]:
    if sys.platform == "win32" or _llama_service_exists():
        return []
    eng_meta = read_engine_meta()
    shim_path = str(eng_meta.get("shim_path") or "").strip()
    if not shim_path or not Path(shim_path).is_file():
        return []
    res = install_llama_service(
        storage_path=_storage_root(ctx),
        bin_dir=Path(shim_path).parent,
        start_now=ctx.auto_apply_service_install,
    )
    if res.ok:
        return list(res.steps) or ["Installed persistent llama-server user service"]
    return [f"Failed to install llama-server service: {res.error}"]


# ---------------------------------------------------------------------------
# Rule 9 (v0.72.1): macos_tcc_removable_volume
# ---------------------------------------------------------------------------


def _detect_macos_tcc_removable_volume(_ctx: DoctorContext) -> DoctorCheck | None:
    from backend.shared.updater import DoctorCheck, _read_active_llama_exec_args, _run

    if sys.platform != "darwin" or not shutil.which("launchctl"):
        return None
    kind, llama_unit, _cfg_path, exec_args = _read_active_llama_exec_args()
    if kind != "launchd" or not exec_args:
        return None
    uid = os.getuid()
    rc_p, p_out, _ = _run(["launchctl", "print", f"gui/{uid}/{llama_unit}"], timeout=4.0)
    if rc_p != 0 or "state = running" not in p_out:
        return None

    models_arg = ""
    for idx, tok in enumerate(exec_args):
        if tok == "--models-dir" and idx + 1 < len(exec_args):
            models_arg = exec_args[idx + 1]
            break
        if tok.startswith("--models-dir="):
            models_arg = tok.split("=", 1)[1]
            break

    hf_cache = Path.home() / ".cache" / "huggingface"
    hf_under_volumes = False
    if hf_cache.exists() or hf_cache.is_symlink():
        with contextlib.suppress(OSError):
            hf_under_volumes = str(hf_cache.resolve()).startswith("/Volumes/")

    if not (models_arg.startswith("/Volumes/") or hf_under_volumes):
        return None

    svc_port = 8081
    for idx, tok in enumerate(exec_args):
        if tok == "--port" and idx + 1 < len(exec_args):
            with contextlib.suppress(ValueError):
                svc_port = int(exec_args[idx + 1])
            break
        if tok.startswith("--port="):
            with contextlib.suppress(ValueError):
                svc_port = int(tok.split("=", 1)[1])
            break

    healthy_port = False
    try:
        r = httpx.get(f"http://127.0.0.1:{svc_port}/health", timeout=0.6)
        healthy_port = r.status_code == 200
    except httpx.HTTPError:
        healthy_port = False

    if not healthy_port:
        return DoctorCheck(
            name="engine_tcc",
            status="warn",
            summary=(
                f"{llama_unit} is running but :{svc_port} is unreachable while accessing /Volumes/ "
                "(likely awaiting macOS TCC Removable Volumes permission)"
            ),
            detail=models_arg or str(hf_cache),
            fix=(
                "Click Allow on the macOS prompt or grant access in "
                "System Settings -> Privacy & Security -> Files & Folders."
            ),
        )
    return None


def _repair_macos_tcc_removable_volume(
    _ctx: DoctorContext, check: DoctorCheck | None
) -> list[str]:
    if check is None:
        return []
    return [
        (
            "macOS TCC Removable Volumes requires manual user approval: "
            "click Allow on the macOS dialog or grant access in "
            "System Settings -> Privacy & Security -> Files & Folders."
        )
    ]


# ---------------------------------------------------------------------------
# Rule 10 (v0.72.1): desktop_tray_deps
# ---------------------------------------------------------------------------


def _detect_desktop_tray_deps(ctx: DoctorContext) -> DoctorCheck | None:
    from backend.shared.updater import DoctorCheck

    if not (ctx.data_root / "desktop.json").is_file():
        return None
    # Probe via importlib.util.find_spec only — NEVER import pystray (would open X11 headless!)
    missing = [pkg for pkg in ("pystray", "PIL") if importlib.util.find_spec(pkg) is None]
    if missing:
        return DoctorCheck(
            name="desktop_tray_deps",
            status="warn",
            summary=f"Desktop tray dependencies missing: {', '.join(missing)}",
            fix="Run: uv sync --extra desktop",
        )
    return None


def _repair_desktop_tray_deps(
    _ctx: DoctorContext, check: DoctorCheck | None
) -> list[str]:
    if check is None:
        return []
    return ["Install optional tray dependencies with: uv sync --extra desktop"]


# ---------------------------------------------------------------------------
# Rule 11 (v0.72.5): desktop_tray_service
# ---------------------------------------------------------------------------


def _read_desktop_json(data_root: Path) -> dict[str, Any]:
    path = data_root / "desktop.json"
    if not path.is_file():
        return {}
    try:
        import json as _json

        raw = _json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def _detect_desktop_tray_service(ctx: DoctorContext) -> DoctorCheck | None:
    from backend.desktop.shortcuts import read_live_pid
    from backend.shared.updater import DoctorCheck, _run

    dcfg = _read_desktop_json(ctx.data_root)
    autostart = bool(dcfg.get("autostart", False))
    auto_tray = bool(dcfg.get("auto_tray", False))
    tray_pid = read_live_pid(ctx.data_root / "tray.pid")

    if sys.platform == "darwin":
        plist = Path.home() / "Library" / "LaunchAgents" / "com.splitch.tray.plist"
        plist_exists = plist.is_file()
        if not plist_exists and not (autostart or auto_tray):
            return None
        if autostart and not plist_exists:
            return DoctorCheck(
                name="desktop_tray",
                status="warn",
                summary="macOS tray autostart is enabled, but com.splitch.tray.plist is missing",
                detail=str(plist),
                fix="Run `splitch doctor --fix` or `splitch desktop install --autostart`",
            )
        if plist_exists:
            with contextlib.suppress(OSError, plistlib.InvalidFileException, ValueError):
                pdata = plistlib.loads(plist.read_bytes())
                if pdata.get("KeepAlive") is False:
                    return DoctorCheck(
                        name="desktop_tray",
                        status="warn",
                        summary=(
                            "com.splitch.tray.plist uses legacy KeepAlive=false "
                            "(tray will not auto-recover after crashes)"
                        ),
                        detail=str(plist),
                        fix="Run `splitch doctor --fix` to update KeepAlive and reload com.splitch.tray",
                    )
            if shutil.which("launchctl"):
                uid = os.getuid()
                rc_p, out_p, _ = _run(
                    ["launchctl", "print", f"gui/{uid}/com.splitch.tray"], timeout=4.0
                )
                if rc_p != 0 or "state = running" not in out_p:
                    return DoctorCheck(
                        name="desktop_tray",
                        status="warn",
                        summary="macOS menu bar tray (com.splitch.tray) is not running",
                        detail=str(plist),
                        fix=(
                            f"Run `splitch doctor --fix` or "
                            f"`launchctl kickstart -k gui/{uid}/com.splitch.tray`"
                        ),
                    )
                return None
        if tray_pid is None:
            return DoctorCheck(
                name="desktop_tray",
                status="warn",
                summary="macOS menu bar tray is not running",
                fix="Run `splitch doctor --fix` or `splitch tray`",
            )
        return None

    if sys.platform.startswith("linux"):
        if not (os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY")):
            return None
        if not (autostart or auto_tray):
            return None
        if tray_pid is None:
            return DoctorCheck(
                name="desktop_tray",
                status="warn",
                summary="Desktop tray is configured but not running",
                fix="Run `splitch doctor --fix` or `splitch tray`",
            )
        return None

    if sys.platform == "win32":
        if not (autostart or auto_tray):
            return None
        if tray_pid is None:
            return DoctorCheck(
                name="desktop_tray",
                status="warn",
                summary="Desktop tray is configured but not running",
                fix="Run `splitch doctor --fix` or `splitch tray`",
            )
        return None

    return None


def _repair_desktop_tray_service(
    ctx: DoctorContext, check: DoctorCheck | None
) -> list[str]:
    if check is None:
        return []
    from backend.desktop.shortcuts import set_tray_autostart, start_tray_detached
    from backend.shared.updater import _run

    dcfg = _read_desktop_json(ctx.data_root)
    autostart = bool(dcfg.get("autostart", False))
    actions: list[str] = []

    if sys.platform == "darwin":
        plist = Path.home() / "Library" / "LaunchAgents" / "com.splitch.tray.plist"
        needs_plist_refresh = (autostart and not plist.is_file())
        if plist.is_file():
            with contextlib.suppress(OSError, plistlib.InvalidFileException, ValueError):
                pdata = plistlib.loads(plist.read_bytes())
                if pdata.get("KeepAlive") is False:
                    needs_plist_refresh = True
        if needs_plist_refresh:
            updated = set_tray_autostart(True)
            if updated is not None:
                actions.append(f"Updated macOS tray LaunchAgent ({updated}) with crash KeepAlive")
        if plist.is_file() and shutil.which("launchctl"):
            uid = os.getuid()
            target = f"gui/{uid}/com.splitch.tray"
            rc_p, _, _ = _run(["launchctl", "print", target], timeout=4.0)
            if rc_p != 0:
                rc_b, _, _ = _run(["launchctl", "bootstrap", f"gui/{uid}", str(plist)], timeout=8.0)
                if rc_b != 0:
                    _run(["launchctl", "load", "-w", str(plist)], timeout=8.0)
            rc_k, _, _ = _run(["launchctl", "kickstart", "-k", target], timeout=10.0)
            if rc_k == 0:
                actions.append("Started/reloaded macOS tray LaunchAgent (com.splitch.tray)")
            return actions or ["Attempted macOS tray LaunchAgent reload (com.splitch.tray)"]
        if (
            ctx.auto_apply_service_install
            and not os.getenv("PYTEST_CURRENT_TEST")
            and start_tray_detached() is not None
        ):
            actions.append("Started Splitch system tray")
        return actions or ["Start the macOS tray with: splitch desktop install --autostart"]

    if (
        ctx.auto_apply_service_install
        and not os.getenv("PYTEST_CURRENT_TEST")
        and start_tray_detached() is not None
    ):
        return ["Started Splitch system tray"]
    return ["Start the desktop tray with: splitch tray"]


# ---------------------------------------------------------------------------
# Declarative Registry
# ---------------------------------------------------------------------------


def _detect_engine_backend_upgrade(ctx: DoctorContext) -> DoctorCheck | None:
    """Detect managed llama.cpp installed with a suboptimal backend (e.g. cpu on vulkan/cuda)."""
    from backend.shared.engines import detect_engine_hardware, read_engine_meta
    from backend.shared.updater import DoctorCheck

    meta = read_engine_meta()
    installed_backend = str(meta.get("backend") or "").strip().lower()
    if not installed_backend:
        return None
    rec_backend, _ = detect_engine_hardware()
    rec_lo = (rec_backend or "").strip().lower()
    if not rec_lo or installed_backend == rec_lo:
        return None
    return DoctorCheck(
        name="engine_backend",
        status="warn",
        summary=(
            f"llama.cpp installed with '{installed_backend}' backend, "
            f"but host recommends '{rec_lo}'"
        ),
        fix=f"Run: splitch doctor --fix  (switches to '{rec_lo}')",
    )


def _repair_engine_backend_upgrade(
    ctx: DoctorContext, check: DoctorCheck | None
) -> list[str]:
    """Reinstall managed llama.cpp with recommended backend and restart active engine services."""
    from backend.shared.engines import install_or_update_engine, read_engine_meta

    prev_backend = str(read_engine_meta().get("backend") or "").strip().lower()
    res = install_or_update_engine(engine="llama.cpp", backend="auto", force=True)
    if not res.ok:
        return [f"Failed to upgrade llama.cpp backend: {res.error}"]
    actions = [f"Upgraded llama.cpp backend: {prev_backend} -> {res.backend} ({res.current_tag})"]
    return actions


DOCTOR_REPAIRS: tuple[DoctorRepairRule, ...] = (
    DoctorRepairRule(
        id="legacy_placeholder_repo_url",
        introduced_in="v0.44.0",
        check_name="repo_origin",
        description="Rewrite legacy placeholder GitHub repo URLs in origin & install_meta.json",
        detect=_detect_legacy_placeholder_repo_url,
        repair=_repair_legacy_placeholder_repo_url,
    ),
    DoctorRepairRule(
        id="legacy_http_desktop_url",
        introduced_in="v0.55.0",
        check_name="desktop_router",
        description="Upgrade desktop.json router_url from http:// to https:// when router serves HTTPS",
        detect=_detect_legacy_http_desktop_url,
        repair=_repair_legacy_http_desktop_url,
    ),
    DoctorRepairRule(
        id="legacy_install_meta_to_breadcrumb",
        introduced_in="v0.71.1",
        check_name="breadcrumb",
        description="Migrate legacy install_meta.json into canonical per-user breadcrumb install.json",
        detect=_detect_legacy_install_meta_to_breadcrumb,
        repair=_repair_legacy_install_meta_to_breadcrumb,
    ),
    DoctorRepairRule(
        id="benign_uv_lock_drift",
        introduced_in="v0.71.1",
        check_name="git_drift",
        description="Restore benign uv.lock / filemode-only drift in managed checkouts",
        detect=_detect_benign_uv_lock_drift,
        repair=_repair_benign_uv_lock_drift,
    ),
    DoctorRepairRule(
        id="ephemeral_or_missing_kv_path",
        introduced_in="v0.71.1",
        check_name="engine_config",
        description="Replace /tmp or missing --slot-save-path with persistent <storage_path>/.splitch_kv_cache",
        detect=_detect_ephemeral_or_missing_kv_path,
        repair=_repair_ephemeral_or_missing_kv_path,
    ),
    DoctorRepairRule(
        id="engine_binary_alignment",
        introduced_in="v0.71.1",
        check_name="engine_binary_alignment",
        description="Align systemd/launchd llama-server binary path to managed engine_meta.json shim_path",
        detect=_detect_engine_binary_alignment,
        repair=_repair_engine_binary_alignment,
    ),
    DoctorRepairRule(
        id="sqlite_schema_migrations",
        introduced_in="v0.72.0",
        check_name="sqlite_schema",
        description="Verify and apply idempotent ChatStore SQLite schema migrations (vault_enabled, owner_id, workspaces)",
        detect=_detect_sqlite_schema_migrations,
        repair=_repair_sqlite_schema_migrations,
    ),
    DoctorRepairRule(
        id="missing_engine_service",
        introduced_in="v0.72.1",
        check_name="engine_service",
        description="Install persistent llama-server user service when managed llama.cpp and GGUF models exist",
        detect=_detect_missing_engine_service,
        repair=_repair_missing_engine_service,
    ),
    DoctorRepairRule(
        id="macos_tcc_removable_volume",
        introduced_in="v0.72.1",
        check_name="engine_tcc",
        description="Detect macOS TCC Removable Volumes permission hang on /Volumes/ model paths",
        detect=_detect_macos_tcc_removable_volume,
        repair=_repair_macos_tcc_removable_volume,
    ),
    DoctorRepairRule(
        id="desktop_tray_deps",
        introduced_in="v0.72.1",
        check_name="desktop_tray_deps",
        description="Verify optional pystray + Pillow dependencies are installed when desktop.json exists",
        detect=_detect_desktop_tray_deps,
        repair=_repair_desktop_tray_deps,
    ),
    DoctorRepairRule(
        id="desktop_tray_service",
        introduced_in="v0.72.5",
        check_name="desktop_tray",
        description="Verify configured desktop/menu-bar tray is running and LaunchAgent KeepAlive is current",
        detect=_detect_desktop_tray_service,
        repair=_repair_desktop_tray_service,
    ),
    DoctorRepairRule(
        id="engine_backend_upgrade",
        introduced_in="v0.76.0",
        check_name="engine_backend",
        description="Upgrade managed llama.cpp backend when host recommends a faster GPU backend (e.g. cpu -> vulkan/cuda)",
        detect=_detect_engine_backend_upgrade,
        repair=_repair_engine_backend_upgrade,
        auto_fix=True,
    ),
)

_REPAIRS_BY_ID: dict[str, DoctorRepairRule] = {r.id: r for r in DOCTOR_REPAIRS}


def get_repair_rule(rule_id: str) -> DoctorRepairRule:
    """Return a registered DoctorRepairRule by ID (raises KeyError if unknown)."""
    return _REPAIRS_BY_ID[rule_id]


def run_registry_checks(ctx: DoctorContext) -> list[DoctorCheck]:
    """Run detect() for every registered repair rule and return non-None checks."""
    out: list[DoctorCheck] = []
    for rule in DOCTOR_REPAIRS:
        chk = rule.detect(ctx)
        if chk is not None:
            out.append(chk)
    return out


def run_registry_repairs(
    ctx: DoctorContext,
    *,
    rule_ids: set[str] | None = None,
) -> list[str]:
    """Run repair() idempotently for every selected rule whose detect() returns warn/error."""
    actions: list[str] = []
    for rule in DOCTOR_REPAIRS:
        if rule_ids is not None and rule.id not in rule_ids:
            continue
        chk = rule.detect(ctx)
        if chk is not None and chk.status in ("warn", "error"):
            actions.extend(rule.repair(ctx, chk))
    return actions
