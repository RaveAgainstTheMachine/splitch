"""
Canonical per-user installation breadcrumb for CWD-independent discovery.

Pointer file (fixed location per user, independent of custom `--dir` / `SPLITCH_DATA_ROOT`):
  - Linux / macOS: `${XDG_CONFIG_HOME:-~/.config}/splitch/install.json`
  - Windows: `%APPDATA%\\splitch\\install.json`

Discovery fallback chain (first valid match wins):
  1. Explicit CLI flag / env var (`SPLITCH_DATA_ROOT`, `SPLITCH_HOME`)
  2. Canonical breadcrumb (`install.json`)
  3. Legacy `<default_data_root>/install_meta.json` (auto-migrated to breadcrumb)
  4. Active `splitch` / `splitch.cmd` shim on `$PATH`
  5. Active `systemd --user` / macOS `LaunchAgents` unit `WorkingDirectory=` / `ExecStart=`
  6. Default `<default_data_root>/app`
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from backend.router.config import default_data_root


class DiscoveredInstall(BaseModel):
    data_root: str
    install_dir: str
    bin_dir: str = ""
    storage_path: str = ""
    mode: str = "source"
    branch: str = "main"
    repo_url: str = ""
    agent_only: bool = False
    desktop_extra: bool = False
    services: list[str] = Field(default_factory=list)
    engines: dict[str, str] = Field(default_factory=dict)
    source: str = "default"


def breadcrumb_path() -> Path:
    """Return the fixed per-user breadcrumb JSON path."""
    if sys.platform == "win32":
        appdata = os.getenv("APPDATA", "").strip()
        base = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
    else:
        xdg_cfg = os.getenv("XDG_CONFIG_HOME", "").strip()
        base = Path(xdg_cfg) if xdg_cfg else Path.home() / ".config"
    return base / "splitch" / "install.json"


def _read_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def read_breadcrumb() -> dict[str, Any]:
    """Read the canonical per-user breadcrumb dict (empty dict if missing/invalid)."""
    return _read_json_dict(breadcrumb_path())


def write_breadcrumb(updates: dict[str, Any]) -> Path:
    """Atomically merge and persist the canonical per-user breadcrumb."""
    target = breadcrumb_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    current = read_breadcrumb()
    for key, val in updates.items():
        if val is None:
            continue
        if isinstance(val, str) and not val.strip() and key in current and current[key]:
            continue
        current[key] = val
    current["schema_version"] = 1
    current["updated_at"] = time.time()
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(current, indent=2) + "\n", encoding="utf-8")
    if sys.platform != "win32":
        with contextlib.suppress(OSError):
            tmp.chmod(0o600)
    tmp.replace(target)
    return target


def _parse_shim_app_dir(shim_path: Path) -> Path | None:
    """Extract `<app_dir>` from a POSIX `splitch` or Windows `splitch.cmd` shim script."""
    if not shim_path.is_file():
        return None
    try:
        text = shim_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    # POSIX: exec "/path/to/app/.venv/bin/splitch" "$@"
    m = re.search(r'exec\s+["\']?([^"\'\n]+?)/\.venv/bin/splitch["\']?', text)
    if m:
        cand = Path(m.group(1)).expanduser()
        if (cand / "pyproject.toml").is_file():
            return cand.resolve()
    # Windows: "C:\path\to\app\.venv\Scripts\python.exe" -m backend.cli %*
    m_win = re.search(r'["\']([^"\'\r\n]+?)[\\/]\.venv[\\/]Scripts[\\/]python\.exe["\']', text, re.IGNORECASE)
    if m_win:
        cand = Path(m_win.group(1)).expanduser()
        if (cand / "pyproject.toml").is_file():
            return cand.resolve()
    return None


def _discover_from_services() -> tuple[Path | None, list[str]]:
    """Inspect user systemd units or macOS LaunchAgents for Splitch app directory & active units."""
    found_dir: Path | None = None
    units: list[str] = []

    if sys.platform.startswith("linux"):
        unit_dir = Path.home() / ".config" / "systemd" / "user"
        for unit in ("splitch-agent.service", "splitch-router.service", "splitch-llama.service"):
            p = unit_dir / unit
            if not p.is_file():
                continue
            units.append(unit)
            if found_dir is None and unit in ("splitch-agent.service", "splitch-router.service"):
                with contextlib.suppress(OSError):
                    txt = p.read_text(encoding="utf-8", errors="replace")
                    m_wd = re.search(r"(?m)^WorkingDirectory=(.+)$", txt)
                    if m_wd:
                        cand = Path(m_wd.group(1).strip().strip('"')).expanduser()
                        if (cand / "pyproject.toml").is_file():
                            found_dir = cand.resolve()
    elif sys.platform == "darwin":
        import plistlib

        agents_dir = Path.home() / "Library" / "LaunchAgents"
        for label in (
            "com.splitch.agent",
            "ai.splitch.agent",
            "com.splitch.router",
            "ai.splitch.router",
            "com.splitch.llama",
            "ai.splitch.llama",
        ):
            p = agents_dir / f"{label}.plist"
            if not p.is_file():
                continue
            units.append(label)
            if found_dir is None and label.endswith((".agent", ".router")):
                with contextlib.suppress(OSError, ValueError, plistlib.InvalidFileException):
                    data = plistlib.loads(p.read_bytes())
                    wd = str(data.get("WorkingDirectory") or "").strip()
                    if wd:
                        cand = Path(wd).expanduser()
                        if (cand / "pyproject.toml").is_file():
                            found_dir = cand.resolve()
    return found_dir, units


def _collect_engine_shims(data_root: Path) -> dict[str, str]:
    engines: dict[str, str] = {}
    for key, fname in (
        ("llama.cpp", "engine_meta.json"),
        ("sd.cpp", "sd_engine_meta.json"),
        ("mlx-lm", "mlx_engine_meta.json"),
        ("strata", "strata_engine_meta.json"),
    ):
        meta = _read_json_dict(data_root / fname)
        path_val = str(meta.get("shim_path") or meta.get("binary_path") or "").strip()
        if path_val:
            engines[key] = path_val
    return engines


def _valid_app_dir(raw: str) -> Path | None:
    s = (raw or "").strip()
    if not s:
        return None
    cand = Path(s).expanduser()
    if (cand / "pyproject.toml").is_file():
        return cand.resolve()
    return None


def discover_install(
    *,
    explicit_app_dir: Path | None = None,
    explicit_data_root: Path | None = None,
    migrate_legacy: bool = False,
) -> DiscoveredInstall:
    """Resolve the active Splitch installation using the 6-step breadcrumb chain."""
    env_data = os.getenv("SPLITCH_DATA_ROOT", "").strip()
    env_home = os.getenv("SPLITCH_HOME", "").strip()
    default_root = explicit_data_root or default_data_root()
    bc = read_breadcrumb()
    _, svc_units = _discover_from_services()

    # 1. Explicit CLI arg or env override
    if explicit_app_dir is not None:
        return DiscoveredInstall(
            data_root=str(default_root),
            install_dir=str(explicit_app_dir.resolve()),
            bin_dir=str(Path(bc["bin_dir"])) if bc.get("bin_dir") else "",
            storage_path=str(bc.get("storage_path") or ""),
            mode=str(bc.get("mode") or "source"),
            branch=str(bc.get("branch") or "main"),
            repo_url=str(bc.get("repo_url") or ""),
            agent_only=bool(bc.get("agent_only", False)),
            desktop_extra=bool(bc.get("desktop_extra", False)),
            services=svc_units,
            engines=_collect_engine_shims(default_root),
            source="explicit",
        )
    if env_home:
        cand = _valid_app_dir(env_home)
        if cand is not None:
            return DiscoveredInstall(
                data_root=str(default_root),
                install_dir=str(cand),
                bin_dir=str(bc.get("bin_dir") or ""),
                storage_path=str(bc.get("storage_path") or ""),
                mode=str(bc.get("mode") or "source"),
                branch=str(bc.get("branch") or "main"),
                repo_url=str(bc.get("repo_url") or ""),
                agent_only=bool(bc.get("agent_only", False)),
                desktop_extra=bool(bc.get("desktop_extra", False)),
                services=svc_units,
                engines=_collect_engine_shims(default_root),
                source="env",
            )

    # 2. Canonical breadcrumb (skip if explicit SPLITCH_DATA_ROOT points elsewhere with its own meta)
    if bc:
        bc_root_str = str(bc.get("data_root") or "").strip()
        bc_app = _valid_app_dir(str(bc.get("install_dir") or ""))
        use_bc = bc_app is not None
        if use_bc and env_data and bc_root_str:
            with contextlib.suppress(OSError):
                if Path(bc_root_str).expanduser().resolve() != default_root.expanduser().resolve():
                    use_bc = False
        if use_bc and bc_app is not None:
            eff_root = Path(bc_root_str).expanduser() if (bc_root_str and not env_data) else default_root
            return DiscoveredInstall(
                data_root=str(eff_root),
                install_dir=str(bc_app),
                bin_dir=str(bc.get("bin_dir") or ""),
                storage_path=str(bc.get("storage_path") or ""),
                mode=str(bc.get("mode") or "managed"),
                branch=str(bc.get("branch") or "main"),
                repo_url=str(bc.get("repo_url") or ""),
                agent_only=bool(bc.get("agent_only", False)),
                desktop_extra=bool(bc.get("desktop_extra", False)),
                services=svc_units or list(bc.get("services") or []),
                engines=_collect_engine_shims(eff_root) or dict(bc.get("engines") or {}),
                source="breadcrumb",
            )

    # 3. Legacy `<data_root>/install_meta.json` (optionally auto-migrated into breadcrumb)
    legacy = _read_json_dict(default_root / "install_meta.json")
    leg_app = _valid_app_dir(str(legacy.get("install_dir") or ""))
    if leg_app is not None:
        info = DiscoveredInstall(
            data_root=str(default_root),
            install_dir=str(leg_app),
            bin_dir=str(Path(str(legacy["bin_path"])).parent) if legacy.get("bin_path") else "",
            storage_path=str(legacy.get("storage_path") or ""),
            mode=str(legacy.get("mode") or "managed"),
            branch=str(legacy.get("branch") or "main"),
            repo_url=str(legacy.get("repo_url") or ""),
            agent_only=bool(legacy.get("agent_only", False)),
            desktop_extra=bool(legacy.get("desktop_extra", False)),
            services=svc_units,
            engines=_collect_engine_shims(default_root),
            source="legacy_meta",
        )
        if migrate_legacy:
            with contextlib.suppress(OSError):
                write_breadcrumb(info.model_dump(exclude={"source"}))
        return info

    # 4. Active `splitch` shim on PATH
    shim_bin = shutil.which("splitch.cmd" if sys.platform == "win32" else "splitch")
    if shim_bin:
        shim_app = _parse_shim_app_dir(Path(shim_bin))
        if shim_app is not None:
            return DiscoveredInstall(
                data_root=str(default_root),
                install_dir=str(shim_app),
                bin_dir=str(Path(shim_bin).parent),
                services=svc_units,
                engines=_collect_engine_shims(default_root),
                source="path_shim",
            )

    # 5. Active systemd / LaunchAgent service unit
    svc_app, svc_units = _discover_from_services()
    if svc_app is not None:
        return DiscoveredInstall(
            data_root=str(default_root),
            install_dir=str(svc_app),
            services=svc_units,
            engines=_collect_engine_shims(default_root),
            source="service_unit",
        )

    # 6. Fallback to default `<data_root>/app` or repo containing this module
    default_app = default_root / "app"
    if (default_app / "pyproject.toml").is_file():
        chosen = default_app.resolve()
        src = "default"
    else:
        chosen = Path(__file__).resolve().parents[2]
        src = "source_tree"
    return DiscoveredInstall(
        data_root=str(default_root),
        install_dir=str(chosen),
        services=svc_units,
        engines=_collect_engine_shims(default_root),
        source=src,
    )
