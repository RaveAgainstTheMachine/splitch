"""Install metadata, binary discovery, subprocess runner, uv sync, and UI build helpers."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from backend.router.config import default_data_root
from backend.shared.breadcrumb import discover_install, write_breadcrumb
from backend.shared.subproc import run_hidden


def _meta_path() -> Path:
    return default_data_root() / "install_meta.json"


def read_install_meta() -> dict:
    p = _meta_path()
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_install_meta(meta: dict) -> None:
    p = _meta_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    with contextlib.suppress(OSError):
        bin_path = str(meta.get("bin_path") or "").strip()
        write_breadcrumb(
            {
                "data_root": str(default_data_root()),
                "install_dir": str(meta.get("install_dir") or ""),
                "bin_dir": str(Path(bin_path).parent) if bin_path else "",
                "storage_path": str(meta.get("storage_path") or ""),
                "mode": str(meta.get("mode") or "managed"),
                "branch": str(meta.get("branch") or "main"),
                "repo_url": str(meta.get("repo_url") or ""),
                "agent_only": bool(meta.get("agent_only", False)),
                "desktop_extra": bool(meta.get("desktop_extra", False)),
            }
        )


def resolve_app_dir(explicit: Path | None = None) -> Path:
    if explicit is not None:
        return explicit.resolve()
    meta = read_install_meta()
    raw = str(meta.get("install_dir") or "").strip()
    if raw:
        candidate = Path(raw).expanduser()
        if (candidate / "pyproject.toml").exists():
            return candidate.resolve()
    discovered = discover_install(explicit_data_root=default_data_root())
    return Path(discovered.install_dir)


def _run(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    timeout: float = 20.0,
    env: dict[str, str] | None = None,
) -> tuple[int, str, str]:
    try:
        proc = run_hidden(
            cmd,
            cwd=str(cwd) if cwd else None,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
    except FileNotFoundError:
        return 127, "", f"{cmd[0]}: command not found"
    except subprocess.TimeoutExpired:
        return 124, "", f"Timed out after {timeout:.0f}s: {' '.join(cmd)}"


def _find_node_bin() -> tuple[str | None, str | None, str]:
    """Return (node_bin, npm_bin, version_str), checking PATH and Splitch's managed Node."""
    managed_root = default_data_root() / "node"
    managed_bin = managed_root / "bin"
    is_win = sys.platform == "win32"
    path_npm = (shutil.which("npm.cmd") or shutil.which("npm")) if is_win else shutil.which("npm")
    candidates: list[tuple[str | None, str | None]] = [
        (shutil.which("node"), path_npm),
        (
            str(managed_bin / "node") if (managed_bin / "node").exists() else None,
            str(managed_bin / "npm") if (managed_bin / "npm").exists() else None,
        ),
    ]
    if is_win:
        candidates.append(
            (
                str(managed_root / "node.exe") if (managed_root / "node.exe").exists() else None,
                str(managed_root / "npm.cmd") if (managed_root / "npm.cmd").exists() else None,
            )
        )
    elif sys.platform == "darwin":
        for brew_dir in ("/opt/homebrew/bin", "/usr/local/bin"):
            bn = Path(brew_dir) / "node"
            bp = Path(brew_dir) / "npm"
            if bn.exists():
                candidates.append((str(bn), str(bp) if bp.exists() else None))
    for node_path, npm_path in candidates:
        if not node_path:
            continue
        code, out, _ = _run([node_path, "--version"], timeout=5.0)
        if code == 0 and out:
            return node_path, npm_path, out.lstrip("v")
    return None, None, ""


def _find_git_bin() -> str | None:
    """Resolve `git` on PATH, falling back to standard Windows Git install locations."""
    found = shutil.which("git")
    if found:
        return found
    if sys.platform == "win32":
        candidates = [
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git" / "cmd" / "git.exe",
            Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Git" / "cmd" / "git.exe",
        ]
        if local_app := os.environ.get("LOCALAPPDATA", "").strip():
            candidates.append(Path(local_app) / "Programs" / "Git" / "cmd" / "git.exe")
        for cand in candidates:
            if cand.is_file():
                return str(cand)
    return None


def _parse_major(ver: str) -> int:
    try:
        return int(ver.split(".", 1)[0])
    except ValueError:
        return 0


def _should_include_desktop_extra(resolved: Path, meta: dict) -> bool:
    """Preserve `--extra desktop` (dbus-next/pystray/pillow) during uv sync on desktop hosts."""
    if os.getenv("SPLITCH_NO_DESKTOP", "").strip().lower() in ("1", "true", "yes"):
        return False
    if meta.get("desktop_extra"):
        return True
    if (default_data_root() / "desktop.json").is_file():
        return True
    try:
        from backend.desktop.shortcuts import desktop_shortcuts_installed

        if desktop_shortcuts_installed():
            return True
    except (ImportError, OSError):
        pass
    venv_dir = resolved / ".venv"
    if venv_dir.is_dir():
        for pkg in ("dbus_next", "pystray"):
            if any(venv_dir.glob(f"**/site-packages/{pkg}")):
                return True
    return False


def _uv_sync_cmd(uv_bin: str, resolved: Path, meta: dict, *, frozen: bool = True) -> list[str]:
    cmd = [uv_bin, "sync"]
    if frozen and (resolved / "uv.lock").is_file():
        cmd.append("--frozen")
    if _should_include_desktop_extra(resolved, meta):
        cmd.extend(["--extra", "desktop"])
    return cmd


def _rebuild_dashboard_bundle(
    resolved: Path,
    *,
    step_ctx: Any,
    install_label: str = "Installing dashboard dependencies",
    build_label: str = "Building dashboard bundle",
    require_node_error: str | None = None,
) -> tuple[bool, str | None]:
    """Install dashboard deps with --ignore-scripts and build the Vite bundle."""
    node_bin, npm_bin, node_ver = _find_node_bin()
    if not node_bin or not npm_bin or _parse_major(node_ver) < 20:
        if require_node_error:
            return False, require_node_error
        return False, None
    env = os.environ.copy()
    env["PATH"] = f"{Path(node_bin).parent}{os.pathsep}{env.get('PATH', '')}"
    dash_dir = resolved / "dashboard"
    install_cmd = (
        [npm_bin, "ci", "--ignore-scripts", "--no-audit", "--no-fund"]
        if (dash_dir / "package-lock.json").exists()
        else [npm_bin, "install", "--ignore-scripts", "--no-audit", "--no-fund"]
    )
    with step_ctx(install_label):
        rc_i, _, err_i = _run(install_cmd, cwd=dash_dir, timeout=180.0, env=env)
    if rc_i != 0:
        return False, f"npm install failed: {err_i}"
    with step_ctx(build_label):
        rc_b, _, err_b = _run([npm_bin, "run", "build"], cwd=dash_dir, timeout=180.0, env=env)
    if rc_b != 0:
        return False, f"Dashboard build failed: {err_b}"
    return True, None
