"""
Cross-platform Desktop Shortcuts, App Menu / Start Menu / macOS .app integration,
Smart GUI Launcher (`splitch launch`), Autostart, Notifications & Graceful Shutdown.

Supports Linux (KDE Plasma, GNOME, Hyprland, Sway, XFCE, Cinnamon, MATE, LXQt,
COSMIC, i3, bspwm, AwesomeWM, etc.), macOS, and Windows with zero extra dependencies.
"""

from __future__ import annotations

import contextlib
import ctypes
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import webbrowser
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import httpx
import psutil
from pydantic import BaseModel, Field

from backend.desktop.icons import (
    atomic_write_bytes,
    atomic_write_text,
    ensure_tray_icon_theme,
    prune_stale_icons,
    render_icns_bytes,
    render_ico_bytes,
    render_png_bytes,
    render_svg_text,
    theme_tag,
)
from backend.router.auth import read_stored_router_api_key
from backend.router.config import default_data_root
from backend.shared.models import UiThemeConfig
from backend.shared.secrets import SecretVault, resolve_secret_value
from backend.shared.subproc import popen_hidden, run_hidden
from backend.version import __version__ as VERSION

REPO_ROOT = Path(__file__).resolve().parents[2]
SVG_LOGO_SRC = REPO_ROOT / "docs" / "assets" / "splitch-logo.svg"
_ICON_LINE_RE = re.compile(r"^Icon=.*$", re.MULTILINE)
_CF_BUNDLE_ICON_RE = re.compile(r"(<key>CFBundleIconFile</key>\s*<string>)([^<]*)(</string>)")
_DESKTOP_VAULT_KEY = "desktop_api_key"


def _parse_env_file_key(path: Path, key_name: str) -> str:
    """Safely parse `KEY=VALUE` / `export KEY='VALUE'` from a private env file without shell eval."""
    if not path.is_file():
        return ""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k.strip() != key_name:
            continue
        val = v.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        return val.strip()
    return ""


def _desktop_env_file_candidates() -> list[Path]:
    cands: list[Path] = []
    xdg_cfg = os.getenv("XDG_CONFIG_HOME", "").strip()
    cfg_dir = Path(xdg_cfg).expanduser() if xdg_cfg else (Path.home() / ".config")
    cands.append(cfg_dir / "splitch" / "tray.env")
    cands.append(default_data_root() / "tray.env")
    cands.append(cfg_dir / "splitch" / "router.env")
    return cands


def resolve_desktop_api_key() -> str:
    """
    Resolve the Splitch router API key across all OSes and GUI launch paths:
      1. `SPLITCH_API_KEY` environment variable (supports `file:` / `vault:` refs)
      2. Encrypted `SecretVault` (`desktop_api_key` or `SPLITCH_API_KEY`)
      3. Private env files (`~/.config/splitch/tray.env`, `<data_root>/tray.env`, `router.env`)
    """
    raw_env = os.getenv("SPLITCH_API_KEY", "").strip()
    if raw_env:
        try:
            resolved = resolve_secret_value(raw_env, check_permissions=False)
            if resolved:
                return resolved.strip()
        except (OSError, PermissionError, ValueError):
            return raw_env

    data_dir = default_data_root() / "data"
    with contextlib.suppress(OSError, ValueError, PermissionError, RuntimeError):
        vault = SecretVault(data_dir)
        for name in (_DESKTOP_VAULT_KEY, "SPLITCH_API_KEY"):
            val = vault.get(name)
            if val and val.strip():
                return val.strip()

    for env_file in _desktop_env_file_candidates():
        val = _parse_env_file_key(env_file, "SPLITCH_API_KEY")
        if val:
            return val

    # 4. Local-mode fallback: auto-generated router key file on disk (never sent to remote routers)
    cfg = load_desktop_config()
    parsed_url = urlparse((cfg.router_url or "").strip())
    host_lo = (parsed_url.hostname or "").strip().lower()
    is_loopback = host_lo in ("127.0.0.1", "localhost", "::1")
    if is_loopback or (cfg.mode == "local" and not host_lo and not (cfg.router_url or "").strip()):
        local_data_dir = Path(os.getenv("SPLITCH_DATA_DIR", "").strip() or str(data_dir))
        key_txt = read_stored_router_api_key(local_data_dir)
        if key_txt:
            return key_txt
    return ""


def save_desktop_api_key(api_key: str) -> str:
    """Persist the router API key into Splitch's local AES-256-GCM SecretVault (`0600`)."""
    cleaned = api_key.strip()
    vault = SecretVault(default_data_root() / "data")
    if not cleaned:
        vault.delete(_DESKTOP_VAULT_KEY)
        return ""
    return vault.set(_DESKTOP_VAULT_KEY, cleaned)


def clear_desktop_api_key() -> bool:
    """Remove any stored desktop API key from the local SecretVault."""
    vault = SecretVault(default_data_root() / "data")
    return vault.delete(_DESKTOP_VAULT_KEY)


class DesktopConfig(BaseModel):
    mode: Literal["local", "remote"] = "local"
    router_url: str = "https://127.0.0.1:8080"
    auto_tray: bool = True
    autostart: bool = False
    desktop_icon: bool = True
    local_service: str = ""
    launch_mode: Literal["app", "browser", "firefoxpwa"] = "app"
    theme: UiThemeConfig = Field(default_factory=UiThemeConfig)


def desktop_config_path() -> Path:
    return default_data_root() / "desktop.json"


def load_desktop_config() -> DesktopConfig:
    p = desktop_config_path()
    if not p.exists():
        return DesktopConfig()
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        return DesktopConfig.model_validate(raw)
    except (OSError, ValueError):
        return DesktopConfig()


def save_desktop_config(cfg: DesktopConfig) -> Path:
    p = desktop_config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(cfg.model_dump_json(indent=2) + "\n", encoding="utf-8")
    if sys.platform != "win32":
        with contextlib.suppress(OSError):
            p.chmod(0o600)
    return p


def upgrade_desktop_router_url_to_https() -> bool:
    """Auto-upgrade stale local `http://` router_url in desktop.json to `https://`."""
    p = desktop_config_path()
    if not p.exists():
        return False
    cfg = load_desktop_config()
    url = (cfg.router_url or "").strip()
    if url.startswith("http://"):
        parsed_host = (urlparse(url).hostname or "").lower()
        if parsed_host in ("127.0.0.1", "localhost", "::1"):
            cfg.router_url = "https://" + url.removeprefix("http://")
            save_desktop_config(cfg)
            return True
    return False


def is_desktop_applicable() -> bool:
    """Return True if this host appears to have an interactive graphical desktop session."""
    if os.getenv("SPLITCH_NO_DESKTOP", "").strip().lower() in ("1", "true", "yes"):
        return False
    if sys.platform == "win32":
        return True
    if sys.platform == "darwin":
        return not (os.getenv("SSH_CONNECTION") and not os.getenv("TERM_PROGRAM"))
    # Linux / BSD: check Wayland, X11, or desktop session env vars
    if any(
        os.getenv(k)
        for k in (
            "WAYLAND_DISPLAY",
            "DISPLAY",
            "XDG_CURRENT_DESKTOP",
            "DESKTOP_SESSION",
            "HYPRLAND_INSTANCE_SIGNATURE",
            "SWAYSOCK",
        )
    ):
        return True
    return os.getenv("XDG_SESSION_TYPE", "").lower() in ("wayland", "x11")


def resolve_splitch_bin() -> str:
    """Resolve the most stable `splitch` executable path for desktop launcher files."""
    if sys.platform == "win32":
        if getattr(sys, "frozen", False):
            return str(Path(sys.executable))
        bundle_exe = default_data_root() / "bin-bundle" / "splitch.exe"
        if bundle_exe.is_file():
            return str(bundle_exe)
        managed = default_data_root() / "bin" / "splitch.cmd"
        if managed.is_file():
            return str(managed)
        venv_exe = Path(sys.executable).parent / "splitch.exe"
        if venv_exe.is_file():
            return str(venv_exe)
        return shutil.which("splitch") or str(venv_exe)

    user_shim = Path.home() / ".local" / "bin" / "splitch"
    if user_shim.is_file() and os.access(user_shim, os.X_OK):
        return str(user_shim)
    found = shutil.which("splitch")
    if found:
        return found
    venv_bin = Path(sys.executable).parent / "splitch"
    if venv_bin.is_file():
        return str(venv_bin)
    return "splitch"


def resolve_splitch_gui_cmd(splitch_bin: str | None = None) -> tuple[str, list[str]]:
    """
    Resolve a windowless GUI launcher command `(executable, prefix_args)`.
    On Windows, prefers `splitchw.exe` (PyInstaller `--noconsole`) or `pythonw.exe -m backend.cli`
    so Start Menu / Desktop / Startup shortcuts and tray spawns never flash a terminal window.
    """
    if sys.platform == "win32":
        # If caller explicitly passed a windowless executable (splitchw.exe / pythonw.exe), honor it;
        # otherwise upgrade console shims (`splitch.cmd`, `splitch.exe`) to a windowless launcher.
        if splitch_bin and Path(splitch_bin).name.lower() in ("splitchw.exe", "pythonw.exe"):
            prefix = ["-m", "backend.cli"] if Path(splitch_bin).name.lower() == "pythonw.exe" else []
            return splitch_bin, prefix
        if getattr(sys, "frozen", False):
            sibling_w = Path(sys.executable).parent / "splitchw.exe"
            if sibling_w.is_file():
                return str(sibling_w), []
            return str(Path(sys.executable)), []
        bundle_w = default_data_root() / "bin-bundle" / "splitchw.exe"
        if bundle_w.is_file():
            return str(bundle_w), []
        venv_pyw = default_data_root() / "app" / ".venv" / "Scripts" / "pythonw.exe"
        if venv_pyw.is_file():
            return str(venv_pyw), ["-m", "backend.cli"]
        cur_pyw = Path(sys.executable).parent / "pythonw.exe"
        if cur_pyw.is_file():
            return str(cur_pyw), ["-m", "backend.cli"]
        if splitch_bin:
            return splitch_bin, []
    elif splitch_bin:
        return splitch_bin, []
    return resolve_splitch_bin(), []


def _xdg_desktop_dir() -> Path:
    if sys.platform.startswith("linux") and shutil.which("xdg-user-dir"):
        try:
            res = run_hidden(
                ["xdg-user-dir", "DESKTOP"],
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
            val = res.stdout.strip()
            if (
                res.returncode == 0
                and val
                and Path(val).is_dir()
                and Path(val).resolve().is_relative_to(Path.home().resolve())
            ):
                return Path(val)
        except (OSError, subprocess.TimeoutExpired):
            pass
    return Path.home() / "Desktop"


def _detect_local_user_service() -> str:
    """Detect existing local systemd user unit for Splitch if present."""
    if not sys.platform.startswith("linux") or not shutil.which("systemctl"):
        return ""
    unit_dir = Path.home() / ".config" / "systemd" / "user"
    for name in ("splitch-router.service", "splitch-agent.service", "splitch-llama.service"):
        if (unit_dir / name).is_file():
            return name
    return ""


def _linux_desktop_entry_content(splitch_bin: str, icon_value: str = "splitch") -> str:
    return (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Version=1.5\n"
        "Name=Splitch\n"
        "GenericName=Local AI Router & Control Plane\n"
        "Comment=Launch Splitch Web UI (auto-starts local server and system tray if needed)\n"
        f'Exec="{splitch_bin}" launch\n'
        f"Icon={icon_value}\n"
        "Terminal=false\n"
        "StartupNotify=true\n"
        "StartupWMClass=splitch\n"
        "Categories=Development;\n"
        "Keywords=AI;LLM;GPU;Router;Ollama;Llama;MCP;\n"
        "Actions=OpenUI;StartTray;CheckUpdates;StopSplitch;\n"
        "\n"
        "[Desktop Action OpenUI]\n"
        "Name=Open Web UI\n"
        f"Icon={icon_value}\n"
        f'Exec="{splitch_bin}" launch --no-tray\n'
        "\n"
        "[Desktop Action StartTray]\n"
        "Name=Start System Tray\n"
        f"Icon={icon_value}\n"
        f'Exec="{splitch_bin}" tray\n'
        "\n"
        "[Desktop Action CheckUpdates]\n"
        "Name=Check for Updates\n"
        f"Icon={icon_value}\n"
        f'Exec="{splitch_bin}" desktop check-updates\n'
        "\n"
        "[Desktop Action StopSplitch]\n"
        "Name=Stop Splitch\n"
        f"Icon={icon_value}\n"
        f'Exec="{splitch_bin}" stop\n'
    )


def _linux_autostart_content(splitch_bin: str, icon_value: str = "splitch") -> str:
    return (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=Splitch Tray\n"
        "Comment=Splitch cluster status monitor and system tray\n"
        f'Exec="{splitch_bin}" tray\n'
        f"Icon={icon_value}\n"
        "Terminal=false\n"
        "X-GNOME-Autostart-enabled=true\n"
        "X-KDE-autostart-after=panel\n"
        "StartupNotify=false\n"
    )


def _linux_desktop_env() -> dict[str, str]:
    """Ensure session D-Bus / XDG runtime vars exist even when invoked from systemd/SSH daemons."""
    env = os.environ.copy()
    if sys.platform.startswith("linux"):
        with contextlib.suppress(AttributeError, OSError):
            uid = os.getuid()
            runtime_dir = Path(f"/run/user/{uid}")
            if not env.get("XDG_RUNTIME_DIR") and runtime_dir.is_dir():
                env["XDG_RUNTIME_DIR"] = str(runtime_dir)
            bus_sock = runtime_dir / "bus"
            if not env.get("DBUS_SESSION_BUS_ADDRESS") and bus_sock.exists():
                env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus_sock}"
    return env


def _mark_desktop_file_trusted(desk_file: Path) -> None:
    """Mark ~/Desktop/splitch.desktop trusted on GNOME/Ubuntu/Cinnamon after atomic replacement."""
    if not sys.platform.startswith("linux") or not desk_file.is_file() or not shutil.which("gio"):
        return
    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
        run_hidden(
            ["gio", "set", "-t", "string", str(desk_file), "metadata::trusted", "true"],
            env=_linux_desktop_env(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3.0,
            check=False,
        )


def _atomic_write_text(path: Path, text: str, *, mode: int | None = None) -> None:
    """Atomically replace a file in place so DE monitors (KDirWatch) reload icons without losing grid placement."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
        if mode is not None and sys.platform != "win32":
            tmp_path.chmod(mode)
        os.replace(tmp_path, path)
    except OSError:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


def _rewrite_desktop_file_icon(
    desktop_file: Path,
    icon_value: str,
    *,
    mark_trusted: bool = False,
) -> bool:
    """Update all `Icon=` lines inside an existing `.desktop` file atomically."""
    if not desktop_file.is_file():
        return False
    try:
        old = desktop_file.read_text(encoding="utf-8")
    except OSError:
        return False
    updated = _ICON_LINE_RE.sub(f"Icon={icon_value}", old)
    if updated == old:
        return False
    _atomic_write_text(desktop_file, updated, mode=0o755)
    if mark_trusted:
        _mark_desktop_file_trusted(desktop_file)
    return True


def _refresh_linux_icon_caches(app_dir: Path | None = None) -> None:
    """Refresh Freedesktop, GTK, and KDE Plasma in-memory icon & menu caches (non-fatal)."""
    env = _linux_desktop_env()
    cmds: list[list[str]] = []
    if app_dir is not None and app_dir.is_dir():
        cmds.append(["update-desktop-database", str(app_dir)])
    hicolor = Path.home() / ".local" / "share" / "icons" / "hicolor"
    if (hicolor / "index.theme").is_file():
        cmds.append(["gtk-update-icon-cache", "-f", "-t", str(hicolor)])
    else:
        stale_cache = hicolor / "icon-theme.cache"
        if stale_cache.is_file():
            with contextlib.suppress(OSError):
                stale_cache.unlink()
    cmds.extend(
        [
            ["kbuildsycoca6", "--noincremental"],
            ["kbuildsycoca5", "--noincremental"],
        ]
    )
    for cmd in cmds:
        if shutil.which(cmd[0]):
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                run_hidden(
                    cmd,
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5.0,
                    check=False,
                )

    # Broadcast KDE icon-change signals on session D-Bus so plasmashell flushes
    # in-memory icon pixmap caches immediately without restarting the shell
    if shutil.which("dbus-send") and env.get("DBUS_SESSION_BUS_ADDRESS"):
        for sig_cmd in (
            [
                "dbus-send",
                "--session",
                "--type=signal",
                "/KIconLoader",
                "org.kde.KIconLoader.iconChanged",
                "int32:0",
            ],
            [
                "dbus-send",
                "--session",
                "--type=signal",
                "/KGlobalSettings",
                "org.kde.KGlobalSettings.notifyChange",
                "int32:4",
                "int32:0",
            ],
        ):
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                run_hidden(
                    sig_cmd,
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=3.0,
                    check=False,
                )


def _windows_desktop_dirs() -> list[Path]:
    """Return deduplicated existing Windows Desktop directories (including Known Folder / OneDrive)."""
    raw_cands: list[Path] = []
    if sys.platform == "win32":
        with contextlib.suppress(AttributeError, OSError):
            buf = ctypes.create_unicode_buffer(260)
            # CSIDL_DESKTOPDIRECTORY = 0x0010, SHGFP_TYPE_CURRENT = 0
            if ctypes.windll.shell32.SHGetFolderPathW(0, 0x0010, 0, 0, buf) == 0 and buf.value:  # type: ignore[attr-defined]
                raw_cands.append(Path(buf.value))
    raw_cands.append(Path.home() / "Desktop")
    for env_key in ("OneDrive", "OneDriveCommercial", "OneDriveConsumer"):
        od = os.getenv(env_key, "").strip()
        if od:
            raw_cands.append(Path(od) / "Desktop")
    seen: set[str] = set()
    out: list[Path] = []
    for d in raw_cands:
        if not d.is_dir():
            continue
        key = str(d.resolve()).lower()
        if key not in seen:
            seen.add(key)
            out.append(d)
    return out


def _windows_splitch_shortcuts() -> list[Path]:
    """Discover all existing Splitch `.lnk` shortcuts (CLI, Inno Setup, OneDrive Desktop, Taskbar)."""
    cands: list[Path] = []
    for desk_dir in _windows_desktop_dirs():
        cands.append(desk_dir / "Splitch.lnk")
        cands.append(desk_dir / "Splitch AI Orchestrator.lnk")
    appdata = os.getenv("APPDATA", "").strip()
    if appdata:
        programs = Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs"
        cands.extend(
            [
                programs / "Splitch.lnk",
                programs / "Splitch AI Orchestrator" / "Splitch AI Orchestrator.lnk",
                programs / "Splitch AI Orchestrator" / "Splitch System Tray.lnk",
                programs / "Splitch AI Orchestrator" / "Splitch Doctor.lnk",
                programs / "Startup" / "Splitch Tray.lnk",
                Path(appdata)
                / "Microsoft"
                / "Internet Explorer"
                / "Quick Launch"
                / "User Pinned"
                / "TaskBar"
                / "Splitch.lnk",
                Path(appdata)
                / "Microsoft"
                / "Internet Explorer"
                / "Quick Launch"
                / "User Pinned"
                / "TaskBar"
                / "Splitch AI Orchestrator.lnk",
            ]
        )
    seen: set[str] = set()
    existing: list[Path] = []
    for p in cands:
        if not p.is_file():
            continue
        key = str(p.resolve()).lower()
        if key not in seen:
            seen.add(key)
            existing.append(p)
    return existing


def _notify_windows_shell_icons(updated_lnks: list[Path] | None = None) -> None:
    """Ask Windows Explorer to refresh desktop, Start Menu & Taskbar shortcut icon caches."""
    if sys.platform != "win32":
        return
    with contextlib.suppress(AttributeError, OSError):
        shell32 = ctypes.windll.shell32  # type: ignore[attr-defined]
        # SHCNE_UPDATEITEM = 0x00002000, SHCNF_PATHW = 0x0005
        for lnk in updated_lnks or []:
            shell32.SHChangeNotify(0x00002000, 0x0005, ctypes.c_wchar_p(str(lnk)), None)
        # SHCNE_UPDATEDIR = 0x00001000
        for desk_dir in _windows_desktop_dirs():
            shell32.SHChangeNotify(0x00001000, 0x0005, ctypes.c_wchar_p(str(desk_dir)), None)
        # SHCNE_ASSOCCHANGED = 0x08000000, SHCNF_IDLIST = 0x0000
        shell32.SHChangeNotify(0x08000000, 0x0000, None, None)


def _write_windows_themed_ico(
    icons_root: Path,
    theme: Any = None,
    *,
    prune: bool = True,
) -> Path:
    """Atomically write canonical `splitch.ico` and cache-busted `splitch-<tag>.ico`."""
    icons_root.mkdir(parents=True, exist_ok=True)
    tag = theme_tag(theme)
    ico_bytes = render_ico_bytes("plain", theme=theme)
    canonical = icons_root / "splitch.ico"
    hashed = icons_root / f"splitch-{tag}.ico"
    atomic_write_bytes(hashed, ico_bytes)
    atomic_write_bytes(canonical, ico_bytes)
    if prune:
        for entry in icons_root.iterdir():
            if (
                entry.is_file()
                and entry.name.startswith("splitch-")
                and entry.name.endswith(".ico")
                and entry.name != hashed.name
            ):
                with contextlib.suppress(OSError):
                    entry.unlink()
    return hashed


def _macos_info_plist_content(icon_filename: str) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
        '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
        '<plist version="1.0"><dict>\n'
        "  <key>CFBundleName</key><string>Splitch</string>\n"
        "  <key>CFBundleDisplayName</key><string>Splitch</string>\n"
        "  <key>CFBundleIdentifier</key><string>ai.splitch.desktop</string>\n"
        f"  <key>CFBundleVersion</key><string>{VERSION}</string>\n"
        "  <key>CFBundleExecutable</key><string>splitch-launcher</string>\n"
        f"  <key>CFBundleIconFile</key><string>{icon_filename}</string>\n"
        "  <key>LSUIElement</key><true/>\n"
        "</dict></plist>\n"
    )


def _sync_macos_app_bundle_icon(
    app_dir: Path,
    theme: Any,
    *,
    refresh_caches: bool = True,
) -> list[str]:
    """
    Atomically write a native multi-res `.icns` (`splitch-<tag>.icns`), update `Info.plist`
    `CFBundleIconFile`, prune stale `.icns` files, and refresh LaunchServices / NSWorkspace.
    """
    res_dir = app_dir / "Contents" / "Resources"
    if not res_dir.is_dir():
        return []
    tag = theme_tag(theme)
    icns_name = f"splitch-{tag}.icns"
    icns_dst = res_dir / icns_name
    png_dst = res_dir / "splitch.png"
    atomic_write_bytes(icns_dst, render_icns_bytes("plain", theme=theme))
    atomic_write_bytes(png_dst, render_png_bytes(256, "plain", theme=theme))
    updated = [str(icns_dst), str(png_dst)]

    plist_path = app_dir / "Contents" / "Info.plist"
    if plist_path.is_file():
        old_plist = plist_path.read_text(encoding="utf-8", errors="replace")
        if _CF_BUNDLE_ICON_RE.search(old_plist):
            new_plist = _CF_BUNDLE_ICON_RE.sub(rf"\g<1>{icns_name}\g<3>", old_plist)
        else:
            new_plist = _macos_info_plist_content(icns_name)
    else:
        new_plist = _macos_info_plist_content(icns_name)
    _atomic_write_text(plist_path, new_plist, mode=0o644)
    updated.append(str(plist_path))

    for entry in res_dir.iterdir():
        if (
            entry.is_file()
            and entry.name.startswith("splitch-")
            and entry.name.endswith(".icns")
            and entry.name != icns_name
        ):
            with contextlib.suppress(OSError):
                entry.unlink()

    with contextlib.suppress(OSError):
        os.utime(plist_path, None)
        os.utime(app_dir, None)

    if refresh_caches:
        lsreg = "/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister"
        if Path(lsreg).is_file():
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                run_hidden(
                    [lsreg, "-f", str(app_dir)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=4.0,
                    check=False,
                )
        if shutil.which("osascript"):
            app_json = json.dumps(str(app_dir))
            jxa = (
                'ObjC.import("AppKit"); '
                f"$.NSWorkspace.sharedWorkspace.noteFileSystemChanged($({app_json}));"
            )
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                run_hidden(
                    ["osascript", "-l", "JavaScript", "-e", jxa],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=3.0,
                    check=False,
                )
    return updated


def _update_windows_shortcuts_icons(lnk_paths: list[Path], icon_path: Path) -> list[Path]:
    """Batch-update `IconLocation` on existing Windows `.lnk` shortcuts in a single PowerShell call."""
    targets = [p for p in lnk_paths if p.is_file()]
    if sys.platform != "win32" or not targets:
        return []
    ps_bin = shutil.which("powershell") or shutil.which("pwsh")
    if not ps_bin:
        return []

    def esc(s: str) -> str:
        return s.replace("'", "''")

    icon_esc = esc(str(icon_path))
    lines = ["$ws = New-Object -ComObject WScript.Shell"]
    for lnk in targets:
        lnk_esc = esc(str(lnk))
        lines.append(
            f"try {{ $sc = $ws.CreateShortcut('{lnk_esc}'); "
            f"$sc.IconLocation = '{icon_esc},0'; $sc.Save(); Write-Output '{lnk_esc}' }} catch {{}}"
        )
    script = "; ".join(lines)
    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
        proc = run_hidden(
            [ps_bin, "-NoProfile", "-Command", script],
            capture_output=True,
            text=True,
            timeout=15.0,
            check=False,
        )
        if proc.returncode == 0:
            saved = {line.strip().lower() for line in proc.stdout.splitlines() if line.strip()}
            return [p for p in targets if str(p).lower() in saved]
    return []


def _update_windows_shortcut_icon(lnk_path: Path, icon_path: Path) -> bool:
    return bool(_update_windows_shortcuts_icons([lnk_path], icon_path))


def desktop_shortcuts_installed() -> bool:
    """Return True if any Splitch OS shortcut / app-menu entry currently exists on this host."""
    if sys.platform.startswith("linux"):
        return any(
            p.is_file()
            for p in (
                Path.home() / ".local" / "share" / "applications" / "splitch.desktop",
                _xdg_desktop_dir() / "splitch.desktop",
                Path.home() / ".config" / "autostart" / "splitch-tray.desktop",
            )
        )
    if sys.platform == "darwin":
        return (Path.home() / "Applications" / "Splitch.app").is_dir()
    if sys.platform == "win32":
        return bool(_windows_splitch_shortcuts())
    return False


def desktop_icons_in_sync(theme: UiThemeConfig | dict[str, Any] | None = None) -> bool:
    """Return True if on-disk icon assets and installed OS shortcuts already match `theme`."""
    eff_theme = load_desktop_config().theme if theme is None else theme
    tag = theme_tag(eff_theme)
    icons_root = default_data_root() / "icons"

    if sys.platform.startswith("linux"):
        expected_png = icons_root / f"splitch-256-{tag}.png"
        if not expected_png.is_file():
            return False
        expected_str = str(expected_png)
        for df in (
            Path.home() / ".local" / "share" / "applications" / "splitch.desktop",
            _xdg_desktop_dir() / "splitch.desktop",
            Path.home() / ".config" / "autostart" / "splitch-tray.desktop",
        ):
            if df.is_file():
                try:
                    if f"Icon={expected_str}" not in df.read_text(encoding="utf-8", errors="replace"):
                        return False
                except OSError:
                    return False
        return True

    if sys.platform == "darwin":
        app_dir = Path.home() / "Applications" / "Splitch.app"
        if not app_dir.is_dir():
            return (icons_root / f"splitch-256-{tag}.png").is_file()
        icns_name = f"splitch-{tag}.icns"
        if not (app_dir / "Contents" / "Resources" / icns_name).is_file():
            return False
        plist = app_dir / "Contents" / "Info.plist"
        if not plist.is_file():
            return False
        try:
            return icns_name in plist.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return False

    if sys.platform == "win32":
        return (icons_root / f"splitch-{tag}.ico").is_file()

    return True


def sync_desktop_icons(
    theme: UiThemeConfig | dict[str, Any] | None = None,
    *,
    refresh_caches: bool = True,
) -> dict:
    """
    Regenerate Splitch icon assets (tray, hicolor, desktop, app menu / Start Menu / macOS .app)
    for `theme` and update existing shortcuts atomically with cache-busted icon paths.
    """
    cfg = load_desktop_config()
    if theme is None:
        eff_theme = cfg.theme
    elif isinstance(theme, UiThemeConfig):
        eff_theme = theme
    else:
        eff_theme = UiThemeConfig.model_validate(theme)

    if cfg.theme.model_dump() != eff_theme.model_dump():
        cfg.theme = eff_theme
        save_desktop_config(cfg)

    tag = theme_tag(eff_theme)
    # Write new hashed + canonical files atomically FIRST without pruning so no DE/panel
    # ever observes a missing icon while shortcuts and D-Bus properties are switching over.
    icons_root = ensure_tray_icon_theme(default_data_root() / "icons", theme=eff_theme, prune=False)
    updated_paths: list[str] = [str(icons_root / f"splitch-256-{tag}.png")]

    if sys.platform.startswith("linux"):
        hicolor = Path.home() / ".local" / "share" / "icons" / "hicolor"
        if (hicolor / "scalable" / "apps").is_dir() or desktop_shortcuts_installed():
            svg_dst = hicolor / "scalable" / "apps" / "splitch.svg"
            atomic_write_text(svg_dst, render_svg_text(theme=eff_theme))
            updated_paths.append(str(svg_dst))

            for px in (48, 64, 128, 256):
                png_dst = hicolor / f"{px}x{px}" / "apps" / "splitch.png"
                atomic_write_bytes(png_dst, render_png_bytes(px, "plain", theme=eff_theme))
                updated_paths.append(str(png_dst))

            top_icon = Path.home() / ".local" / "share" / "icons" / "splitch.png"
            atomic_write_bytes(top_icon, render_png_bytes(256, "plain", theme=eff_theme))
            updated_paths.append(str(top_icon))

        abs_icon_path = str(icons_root / f"splitch-256-{tag}.png")
        app_desktop = Path.home() / ".local" / "share" / "applications" / "splitch.desktop"
        desk_file = _xdg_desktop_dir() / "splitch.desktop"
        auto_file = Path.home() / ".config" / "autostart" / "splitch-tray.desktop"
        for df, is_desk in ((app_desktop, False), (desk_file, True), (auto_file, False)):
            if _rewrite_desktop_file_icon(df, abs_icon_path, mark_trusted=is_desk):
                updated_paths.append(str(df))

        if refresh_caches:
            _refresh_linux_icon_caches(app_desktop.parent)
        prune_stale_icons(icons_root, keep_tag=tag)

    elif sys.platform == "darwin":
        app_dir = Path.home() / "Applications" / "Splitch.app"
        updated_paths.extend(
            _sync_macos_app_bundle_icon(app_dir, eff_theme, refresh_caches=refresh_caches)
        )
        prune_stale_icons(icons_root, keep_tag=tag)

    elif sys.platform == "win32":
        hashed_ico = _write_windows_themed_ico(icons_root, theme=eff_theme, prune=False)
        updated_paths.append(str(hashed_ico))
        lnks = _windows_splitch_shortcuts()
        updated_lnks = _update_windows_shortcuts_icons(lnks, hashed_ico)
        updated_paths.extend(str(lnk) for lnk in updated_lnks)
        if refresh_caches:
            _notify_windows_shell_icons(updated_lnks)
        prune_stale_icons(icons_root, keep_tag=tag)

    else:
        prune_stale_icons(icons_root, keep_tag=tag)

    return {
        "ok": True,
        "platform": sys.platform,
        "tag": tag,
        "theme": eff_theme.model_dump(),
        "updated_paths": updated_paths,
    }


def set_tray_autostart(enabled: bool, *, splitch_bin: str | None = None) -> Path | None:
    """Enable or disable system tray login autostart across Linux, macOS, and Windows."""
    bin_path = splitch_bin or resolve_splitch_bin()
    cfg = load_desktop_config()
    cfg.autostart = enabled
    save_desktop_config(cfg)
    tag = theme_tag(cfg.theme)

    if sys.platform.startswith("linux"):
        auto_file = Path.home() / ".config" / "autostart" / "splitch-tray.desktop"
        if enabled:
            hashed_png = default_data_root() / "icons" / f"splitch-256-{tag}.png"
            icon_png = default_data_root() / "icons" / "splitch-256.png"
            icon_val = str(hashed_png) if hashed_png.is_file() else (str(icon_png) if icon_png.is_file() else "splitch")
            _atomic_write_text(auto_file, _linux_autostart_content(bin_path, icon_val), mode=0o755)
            return auto_file
        if auto_file.exists():
            auto_file.unlink()
        return None

    if sys.platform == "darwin":
        plist = Path.home() / "Library" / "LaunchAgents" / "com.splitch.tray.plist"
        if enabled:
            log_dir = default_data_root() / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            plist.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write_text(
                plist,
                '<?xml version="1.0" encoding="UTF-8"?>\n'
                '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
                '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
                '<plist version="1.0"><dict>\n'
                "  <key>Label</key><string>com.splitch.tray</string>\n"
                "  <key>ProgramArguments</key><array>\n"
                f"    <string>{bin_path}</string><string>tray</string>\n"
                "  </array>\n"
                "  <key>LimitLoadToSessionType</key><string>Aqua</string>\n"
                "  <key>RunAtLoad</key><true/>\n"
                "  <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>\n"
                f"  <key>StandardOutPath</key><string>{log_dir / 'tray.log'}</string>\n"
                f"  <key>StandardErrorPath</key><string>{log_dir / 'tray.log'}</string>\n"
                "</dict></plist>\n",
                mode=0o644,
            )
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                run_hidden(["launchctl", "load", "-w", str(plist)], timeout=4.0, check=False)
            return plist
        if plist.exists():
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                run_hidden(["launchctl", "unload", str(plist)], timeout=4.0, check=False)
            plist.unlink()
        return None

    if sys.platform == "win32":
        appdata = os.getenv("APPDATA", "")
        if not appdata:
            return None
        lnk = Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "Splitch Tray.lnk"
        if enabled:
            hashed_ico = default_data_root() / "icons" / f"splitch-{tag}.ico"
            ico = hashed_ico if hashed_ico.is_file() else (default_data_root() / "icons" / "splitch.ico")
            gui_exe, gui_prefix = resolve_splitch_gui_cmd(splitch_bin)
            tray_args = " ".join([*gui_prefix, "tray"]).strip()
            _create_windows_shortcut(lnk, gui_exe, tray_args, ico, "Splitch System Tray")
            return lnk
        if lnk.exists():
            lnk.unlink()
        return None

    return None


def _create_windows_shortcut(
    lnk_path: Path, target: str, arguments: str, icon_path: Path, description: str
) -> None:
    ps_bin = shutil.which("powershell") or shutil.which("pwsh")
    if not ps_bin:
        return
    lnk_path.parent.mkdir(parents=True, exist_ok=True)

    def esc(s: str) -> str:
        return s.replace("'", "''")
    work_dir = str(default_data_root())
    script = (
        "$ws = New-Object -ComObject WScript.Shell; "
        f"$sc = $ws.CreateShortcut('{esc(str(lnk_path))}'); "
        f"$sc.TargetPath = '{esc(target)}'; "
        f"$sc.Arguments = '{esc(arguments)}'; "
        f"$sc.WorkingDirectory = '{esc(work_dir)}'; "
        f"$sc.IconLocation = '{esc(str(icon_path))},0'; "
        f"$sc.Description = '{esc(description)}'; "
        "$sc.WindowStyle = 7; "
        "$sc.Save()"
    )
    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
        run_hidden([ps_bin, "-NoProfile", "-Command", script], timeout=8.0, check=False)


def install_desktop_integration(
    *,
    desktop_icon: bool = True,
    autostart: bool = False,
    router_url: str | None = None,
    mode: Literal["local", "remote"] | None = None,
    local_service: str | None = None,
    splitch_bin: str | None = None,
    theme: UiThemeConfig | dict[str, Any] | None = None,
    api_key: str | None = None,
) -> dict:
    """Install OS Application Menu / Start Menu entry, optional Desktop Icon, icons & config."""
    bin_path = splitch_bin or resolve_splitch_bin()
    if api_key is not None and api_key.strip():
        save_desktop_api_key(api_key)
    existing = load_desktop_config()
    eff_url = (router_url or existing.router_url or "https://127.0.0.1:8080").rstrip("/")
    eff_mode: Literal["local", "remote"] = (
        mode
        if mode is not None
        else ("remote" if router_url and not any(h in eff_url for h in ("127.0.0.1", "localhost")) else existing.mode)
    )
    eff_service = (
        local_service if local_service is not None else (existing.local_service or _detect_local_user_service())
    )
    if isinstance(theme, UiThemeConfig):
        eff_theme = theme
    elif isinstance(theme, dict):
        eff_theme = UiThemeConfig.model_validate(theme)
    else:
        eff_theme = existing.theme
        if not os.getenv("PYTEST_CURRENT_TEST"):
            resolved_key = resolve_desktop_api_key()
            hdrs = {"Authorization": f"Bearer {resolved_key}"} if resolved_key else {}
            with contextlib.suppress(httpx.HTTPError, ValueError):
                r = httpx.get(f"{eff_url}/api/theme", headers=hdrs, timeout=1.5)
                if r.status_code == 200:
                    eff_theme = UiThemeConfig.model_validate(r.json())

    cfg = DesktopConfig(
        mode=eff_mode,
        router_url=eff_url,
        auto_tray=True,
        autostart=autostart,
        desktop_icon=desktop_icon,
        local_service=eff_service,
        theme=eff_theme,
    )
    save_desktop_config(cfg)

    tag = theme_tag(eff_theme)
    icons_root = ensure_tray_icon_theme(default_data_root() / "icons", theme=eff_theme)
    installed_paths: list[str] = [str(icons_root)]

    if sys.platform.startswith("linux"):
        hicolor = Path.home() / ".local" / "share" / "icons" / "hicolor"
        svg_dst = hicolor / "scalable" / "apps" / "splitch.svg"
        atomic_write_text(svg_dst, render_svg_text(theme=eff_theme))
        installed_paths.append(str(svg_dst))

        for px in (48, 64, 128, 256):
            png_dst = hicolor / f"{px}x{px}" / "apps" / "splitch.png"
            atomic_write_bytes(png_dst, render_png_bytes(px, "plain", theme=eff_theme))
            installed_paths.append(str(png_dst))

        # Also place top-level fallback `~/.local/share/icons/splitch.png` per XDG Icon Theme Spec
        top_icon = Path.home() / ".local" / "share" / "icons" / "splitch.png"
        atomic_write_bytes(top_icon, render_png_bytes(256, "plain", theme=eff_theme))
        installed_paths.append(str(top_icon))

        # Remove stale icon-theme.cache if hicolor has no index.theme (prevents GTK/KDE empty cache hits)
        stale_cache = hicolor / "icon-theme.cache"
        if stale_cache.is_file() and not (hicolor / "index.theme").is_file():
            with contextlib.suppress(OSError):
                stale_cache.unlink()

        # Use explicit absolute cache-busted 256px PNG path in .desktop files so every DE/WM/Qt/GTK
        # renders the active theme color immediately without icon-name cache staleness
        abs_icon_path = str(icons_root / f"splitch-256-{tag}.png")
        entry_text = _linux_desktop_entry_content(bin_path, abs_icon_path)
        app_desktop = Path.home() / ".local" / "share" / "applications" / "splitch.desktop"
        _atomic_write_text(app_desktop, entry_text, mode=0o755)
        installed_paths.append(str(app_desktop))

        if desktop_icon:
            desk_dir = _xdg_desktop_dir()
            if desk_dir.is_dir():
                desk_file = desk_dir / "splitch.desktop"
                _atomic_write_text(desk_file, entry_text, mode=0o755)
                installed_paths.append(str(desk_file))
                _mark_desktop_file_trusted(desk_file)

        _refresh_linux_icon_caches(app_desktop.parent)

    elif sys.platform == "darwin":
        app_dir = Path.home() / "Applications" / "Splitch.app"
        macos_dir = app_dir / "Contents" / "MacOS"
        res_dir = app_dir / "Contents" / "Resources"
        macos_dir.mkdir(parents=True, exist_ok=True)
        res_dir.mkdir(parents=True, exist_ok=True)
        launcher = macos_dir / "splitch-launcher"
        _atomic_write_text(
            launcher,
            f'#!/usr/bin/env sh\nexec "{bin_path}" launch "$@"\n',
            mode=0o755,
        )
        installed_paths.append(str(app_dir))
        installed_paths.extend(
            _sync_macos_app_bundle_icon(app_dir, eff_theme, refresh_caches=True)
        )

    elif sys.platform == "win32":
        ico = _write_windows_themed_ico(icons_root, theme=eff_theme)
        installed_paths.append(str(ico))
        appdata = os.getenv("APPDATA", "")
        gui_exe, gui_prefix = resolve_splitch_gui_cmd(splitch_bin)
        launch_args = " ".join([*gui_prefix, "launch"]).strip()
        created_lnks: list[Path] = []
        if appdata:
            sm_lnk = Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Splitch.lnk"
            _create_windows_shortcut(sm_lnk, gui_exe, launch_args, ico, "Splitch Local AI Control Plane")
            installed_paths.append(str(sm_lnk))
            created_lnks.append(sm_lnk)
        if desktop_icon:
            win_desks = _windows_desktop_dirs()
            desk_dir = win_desks[0] if win_desks else (Path.home() / "Desktop")
            desk_lnk = desk_dir / "Splitch.lnk"
            _create_windows_shortcut(desk_lnk, gui_exe, launch_args, ico, "Splitch Local AI Control Plane")
            installed_paths.append(str(desk_lnk))
            created_lnks.append(desk_lnk)
        _notify_windows_shell_icons(created_lnks)

    auto_path = set_tray_autostart(autostart, splitch_bin=bin_path)
    if auto_path:
        installed_paths.append(str(auto_path))

    return {
        "ok": True,
        "platform": sys.platform,
        "config": cfg.model_dump(),
        "installed_paths": installed_paths,
    }


def uninstall_desktop_integration() -> dict:
    """Remove all Splitch desktop shortcuts, icons, and login autostart entries cleanly."""
    removed: list[str] = []
    candidates: list[Path] = [
        Path.home() / ".local" / "share" / "applications" / "splitch.desktop",
        _xdg_desktop_dir() / "splitch.desktop",
        Path.home() / ".config" / "autostart" / "splitch-tray.desktop",
        Path.home() / ".local" / "share" / "icons" / "splitch.png",
        Path.home() / ".local" / "share" / "icons" / "hicolor" / "scalable" / "apps" / "splitch.svg",
        Path.home() / ".local" / "share" / "icons" / "hicolor" / "48x48" / "apps" / "splitch.png",
        Path.home() / ".local" / "share" / "icons" / "hicolor" / "64x64" / "apps" / "splitch.png",
        Path.home() / ".local" / "share" / "icons" / "hicolor" / "128x128" / "apps" / "splitch.png",
        Path.home() / ".local" / "share" / "icons" / "hicolor" / "256x256" / "apps" / "splitch.png",
        Path.home() / "Library" / "LaunchAgents" / "com.splitch.tray.plist",
    ]
    if sys.platform == "win32":
        appdata = os.getenv("APPDATA", "")
        if appdata:
            candidates.append(Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Splitch.lnk")
            candidates.append(
                Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "Splitch Tray.lnk"
            )
        candidates.append(Path.home() / "Desktop" / "Splitch.lnk")
        for d in _windows_desktop_dirs():
            candidates.append(d / "Splitch.lnk")
            candidates.append(d / "Splitch AI Orchestrator.lnk")

    for p in candidates:
        if p.is_file():
            with contextlib.suppress(OSError):
                p.unlink()
                removed.append(str(p))

    mac_app = Path.home() / "Applications" / "Splitch.app"
    if mac_app.is_dir():
        shutil.rmtree(mac_app, ignore_errors=True)
        removed.append(str(mac_app))

    return {"ok": True, "removed": removed}


def desktop_integration_status() -> dict:
    cfg = load_desktop_config()
    tray_pid = read_live_pid(default_data_root() / "tray.pid")
    router_pid = read_live_pid(default_data_root() / "router.pid")
    if sys.platform.startswith("linux"):
        app_menu = (Path.home() / ".local" / "share" / "applications" / "splitch.desktop").is_file()
    elif sys.platform == "darwin":
        app_menu = (Path.home() / "Applications" / "Splitch.app").is_dir()
    elif sys.platform == "win32":
        appdata = os.getenv("APPDATA", "")
        app_menu = bool(
            appdata
            and (Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Splitch.lnk").is_file()
        )
    else:
        app_menu = False
    if sys.platform == "win32":
        desktop_shortcut = any(
            (d / "Splitch.lnk").is_file() for d in (_windows_desktop_dirs() or [Path.home() / "Desktop"])
        )
    else:
        desktop_shortcut = (_xdg_desktop_dir() / "splitch.desktop").is_file()
    return {
        "desktop_applicable": is_desktop_applicable(),
        "platform": sys.platform,
        "app_menu_installed": app_menu,
        "desktop_icon_installed": desktop_shortcut,
        "tray_running": tray_pid is not None,
        "tray_pid": tray_pid,
        "managed_router_pid": router_pid,
        "api_key_configured": bool(resolve_desktop_api_key()),
        "theme_tag": theme_tag(cfg.theme),
        "icons_in_sync": desktop_icons_in_sync(cfg.theme),
        "config": cfg.model_dump(),
    }


def read_live_pid(pid_file: Path) -> int | None:
    if not pid_file.is_file():
        return None
    try:
        pid = int(pid_file.read_text(encoding="utf-8").strip())
        if pid > 0 and psutil.pid_exists(pid):
            proc = psutil.Process(pid)
            if proc.status() != psutil.STATUS_ZOMBIE:
                return pid
    except (OSError, ValueError, psutil.Error):
        pass
    with contextlib.suppress(OSError):
        pid_file.unlink()
    return None


def write_pid_file(pid_file: Path, pid: int) -> None:
    pid_file.parent.mkdir(parents=True, exist_ok=True)
    pid_file.write_text(f"{pid}\n", encoding="utf-8")


def send_desktop_notification(title: str, body: str) -> None:
    """Best-effort native desktop notification across Linux, macOS, and Windows."""
    if sys.platform.startswith("linux") and shutil.which("notify-send"):
        cfg = load_desktop_config()
        themed_icon = default_data_root() / "icons" / f"splitch-256-{theme_tag(cfg.theme)}.png"
        icon_arg = str(themed_icon) if themed_icon.is_file() else "splitch"
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            run_hidden(
                ["notify-send", "-a", "Splitch", "-i", icon_arg, title, body],
                env=_linux_desktop_env(),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3.0,
                check=False,
            )
    elif sys.platform == "darwin" and shutil.which("osascript"):
        safe_t = title.replace('"', '\\"')
        safe_b = body.replace('"', '\\"')
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            run_hidden(
                ["osascript", "-e", f'display notification "{safe_b}" with title "{safe_t}"'],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3.0,
                check=False,
            )
    elif sys.platform == "win32":
        ps_bin = shutil.which("powershell") or shutil.which("pwsh")
        if ps_bin:
            import xml.sax.saxutils as _sax

            safe_t = _sax.escape(title).replace("'", "''")
            safe_b = _sax.escape(body).replace("'", "''")
            # Use Windows PowerShell's built-in registered AppUserModelID so Windows 10/11
            # displays the toast notification instead of silently dropping an unregistered AUMID.
            ps_aumid = r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"
            script = (
                "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null; "
                "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] > $null; "
                "$xml = New-Object Windows.Data.Xml.Dom.XmlDocument; "
                f"$xml.LoadXml('<toast><visual><binding template=\"ToastGeneric\"><text>{safe_t}</text><text>{safe_b}</text></binding></visual></toast>'); "
                "$toast = [Windows.UI.Notifications.ToastNotification]::new($xml); "
                f"[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{ps_aumid}').Show($toast)"
            )
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                popen_hidden(
                    [ps_bin, "-NoProfile", "-WindowStyle", "Hidden", "-Command", script],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
                )


def copy_to_clipboard(text: str) -> bool:
    """Copy `text` to OS clipboard (Wayland `wl-copy`, X11 `xclip`/`xsel`, macOS `pbcopy`, Win `clip`)."""
    cmds: list[list[str]] = []
    if sys.platform.startswith("linux"):
        if os.getenv("WAYLAND_DISPLAY") and shutil.which("wl-copy"):
            cmds.append(["wl-copy"])
        if shutil.which("xclip"):
            cmds.append(["xclip", "-selection", "clipboard"])
        if shutil.which("xsel"):
            cmds.append(["xsel", "--clipboard", "--input"])
    elif sys.platform == "darwin" and shutil.which("pbcopy"):
        cmds.append(["pbcopy"])
    elif sys.platform == "win32" and shutil.which("clip"):
        cmds.append(["clip"])

    for cmd in cmds:
        try:
            proc = run_hidden(cmd, input=text, text=True, timeout=3.0, check=False)
            if proc.returncode == 0:
                return True
        except (OSError, subprocess.TimeoutExpired):
            continue
    return False


def _spawn_detached(cmd: list[str]) -> bool:
    """Spawn a GUI/browser process detached from the current terminal/tray."""
    kwargs: dict[str, Any] = {
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if sys.platform != "win32":
        kwargs["start_new_session"] = True
    try:
        popen_hidden(cmd, **kwargs)
        return True
    except OSError:
        return False


def _find_firefoxpwa_site_id(url: str) -> str | None:
    """Return installed PWAsForFirefox site ID matching `url` origin, if any."""
    ffpwa = shutil.which("firefoxpwa")
    if not ffpwa:
        return None
    parsed = urlparse(url)
    origin = f"{parsed.scheme}://{parsed.netloc}".lower() if parsed.netloc else url.lower()
    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
        res = run_hidden(
            [ffpwa, "site", "list"],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
        if res.returncode != 0:
            return None
        for line in res.stdout.splitlines():
            if origin in line.lower() or (parsed.netloc and parsed.netloc.lower() in line.lower()):
                # `firefoxpwa site list` lines include a 26-char ULID identifier.
                m = re.search(r"\b([0-9A-HJKMNP-TV-Z]{26})\b", line)
                if m:
                    return m.group(1)
    return None


def _launch_firefoxpwa(url: str) -> bool:
    site_id = _find_firefoxpwa_site_id(url)
    ffpwa = shutil.which("firefoxpwa")
    if not site_id or not ffpwa:
        return False
    return _spawn_detached([ffpwa, "site", "launch", site_id])


def _launch_chromium_app(url: str) -> bool:
    """Launch `url` in a chromeless Chromium-family `--app=` window."""
    if sys.platform.startswith("linux"):
        for binary in (
            "google-chrome",
            "google-chrome-stable",
            "chromium",
            "chromium-browser",
            "brave-browser",
            "microsoft-edge",
            "vivaldi",
        ):
            exe = shutil.which(binary)
            if exe and _spawn_detached([exe, f"--app={url}", "--class=splitch"]):
                return True
        return False

    if sys.platform == "darwin" and shutil.which("open"):
        app_names = (
            "Google Chrome.app",
            "Brave Browser.app",
            "Microsoft Edge.app",
            "Chromium.app",
            "Vivaldi.app",
        )
        roots = (Path.home() / "Applications", Path("/Applications"))
        for root in roots:
            for app_name in app_names:
                candidate = root / app_name
                if candidate.exists() and _spawn_detached(
                    ["open", "-na", str(candidate), "--args", f"--app={url}"]
                ):
                    return True
        return False

    if sys.platform == "win32":
        for binary in ("msedge", "chrome", "brave"):
            exe = shutil.which(binary)
            if exe and _spawn_detached([exe, f"--app={url}"]):
                return True
        win_candidates = (
            Path(os.environ.get("PROGRAMFILES(X86)", "")) / "Microsoft/Edge/Application/msedge.exe",
            Path(os.environ.get("PROGRAMFILES", "")) / "Google/Chrome/Application/chrome.exe",
            Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/Application/chrome.exe",
        )
        for candidate in win_candidates:
            if candidate.is_file() and _spawn_detached([str(candidate), f"--app={url}"]):
                return True
    return False


def open_url_in_app_mode(
    url: str,
    *,
    mode: Literal["auto", "app", "browser", "firefoxpwa"] = "auto",
) -> bool:
    """Open Splitch in chromeless PWA/app window, falling back to default browser."""
    if mode == "browser":
        return open_url_in_browser(url)
    if mode == "firefoxpwa":
        return _launch_firefoxpwa(url) or _launch_chromium_app(url) or open_url_in_browser(url)
    return _launch_firefoxpwa(url) or _launch_chromium_app(url) or open_url_in_browser(url)


def open_url_in_browser(url: str) -> bool:
    if sys.platform.startswith("linux") and shutil.which("xdg-open"):
        with contextlib.suppress(OSError):
            popen_hidden(
                ["xdg-open", url],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return True
    if sys.platform == "darwin" and shutil.which("open"):
        with contextlib.suppress(OSError):
            popen_hidden(["open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
    return bool(webbrowser.open(url))


def open_path_in_file_manager(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    if sys.platform.startswith("linux") and shutil.which("xdg-open"):
        with contextlib.suppress(OSError):
            popen_hidden(
                ["xdg-open", str(path)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
    elif sys.platform == "darwin" and shutil.which("open"):
        with contextlib.suppress(OSError):
            popen_hidden(["open", str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    elif sys.platform == "win32":
        with contextlib.suppress(OSError):
            os.startfile(str(path))  # type: ignore[attr-defined]


def _resolve_ca_bundle() -> bool | str:
    env_ca = os.getenv("SPLITCH_CA_BUNDLE", "").strip()
    if env_ca:
        return env_ca
    certs_dir = default_data_root() / "certs"
    for name in ("cluster-ca.pem", "ca.crt", "splitch-selfsigned.crt"):
        candidate = certs_dir / name
        if candidate.is_file():
            return str(candidate)
    return True


def _check_router_healthy(url: str, timeout: float = 1.5) -> bool:
    verify = _resolve_ca_bundle()
    req_kwargs: dict = {"timeout": timeout}
    if url.startswith("https://") or verify is not True:
        req_kwargs["verify"] = verify
    try:
        r = httpx.get(f"{url.rstrip('/')}/health", **req_kwargs)
        return r.status_code == 200
    except httpx.HTTPError:
        return False


def start_tray_detached(router_url: str | None = None) -> int | None:
    """Launch `splitch tray` detached outside agent cgroups if not already running; returns PID."""
    pid_file = default_data_root() / "tray.pid"
    existing = read_live_pid(pid_file)
    if existing is not None:
        return existing
    gui_exe, gui_prefix = resolve_splitch_gui_cmd()
    cmd = [gui_exe, *gui_prefix, "tray"]
    if router_url:
        cmd.extend(["--url", router_url])

    # On Linux, escape systemd service cgroups (e.g. splitch-agent.service) via systemd-run --user
    # so restarting the agent never tears down the user's graphical tray icon.
    if (
        sys.platform.startswith("linux")
        and not os.getenv("PYTEST_CURRENT_TEST")
        and shutil.which("systemd-run")
    ):
        env = _linux_desktop_env()
        unit_name = f"splitch-tray-{int(time.time())}"
        sr_cmd = [
            "systemd-run",
            "--user",
            "--no-block",
            "--collect",
            f"--unit={unit_name}",
            "--description=Splitch System Tray",
            "--",
            *cmd,
        ]
        try:
            res = run_hidden(
                sr_cmd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=4.0,
                check=False,
            )
            if res.returncode == 0:
                return 0
        except (OSError, subprocess.TimeoutExpired):
            pass

    log_dir = default_data_root() / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_fh = (log_dir / "tray.log").open("ab")
    try:
        kwargs: dict = {
            "stdin": subprocess.DEVNULL,
            "stdout": log_fh,
            "stderr": log_fh,
        }
        if sys.platform == "win32":
            kwargs["creationflags"] = (
                subprocess.CREATE_NO_WINDOW  # type: ignore[attr-defined]
                | subprocess.DETACHED_PROCESS  # type: ignore[attr-defined]
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            )
        else:
            kwargs["start_new_session"] = True
            if sys.platform.startswith("linux"):
                kwargs["env"] = _linux_desktop_env()
        proc = popen_hidden(cmd, **kwargs)
        return proc.pid
    except OSError:
        return None
    finally:
        log_fh.close()


def ensure_splitch_running(cfg: DesktopConfig) -> tuple[bool, str]:
    """Ensure target Splitch router (or local agent in remote mode) is running."""
    url = cfg.router_url.rstrip("/")

    if cfg.mode == "remote":
        if cfg.local_service and sys.platform.startswith("linux") and shutil.which("systemctl"):
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                st = run_hidden(
                    ["systemctl", "--user", "is-active", cfg.local_service],
                    capture_output=True,
                    text=True,
                    timeout=3.0,
                    check=False,
                )
                if st.stdout.strip() != "active":
                    run_hidden(
                        ["systemctl", "--user", "start", cfg.local_service],
                        timeout=6.0,
                        check=False,
                    )
        if _check_router_healthy(url, timeout=2.0):
            return True, f"Connected to remote Splitch router at {url}"
        if url.startswith("http://"):
            https_url = "https://" + url.removeprefix("http://")
            if _check_router_healthy(https_url, timeout=2.0):
                cfg.router_url = https_url
                with contextlib.suppress(OSError):
                    save_desktop_config(cfg)
                return True, f"Connected to remote Splitch router at {https_url}"
        return False, f"Remote Splitch router unreachable at {url}"

    if _check_router_healthy(url):
        return True, f"Splitch already running at {url}"

    # Try systemd user unit first if installed
    if sys.platform.startswith("linux") and shutil.which("systemctl"):
        unit = Path.home() / ".config" / "systemd" / "user" / "splitch-router.service"
        if unit.is_file():
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                run_hidden(["systemctl", "--user", "start", "splitch-router.service"], timeout=6.0, check=False)
                for _ in range(30):
                    if _check_router_healthy(url, timeout=0.8):
                        return True, f"Started splitch-router.service at {url}"
                    time.sleep(0.35)

    # Otherwise spawn detached `splitch up`
    send_desktop_notification("Splitch", "Starting local AI router…")
    gui_exe, gui_prefix = resolve_splitch_gui_cmd()
    log_dir = default_data_root() / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_fh = (log_dir / "router.log").open("ab")
    try:
        kwargs: dict = {
            "stdin": subprocess.DEVNULL,
            "stdout": log_fh,
            "stderr": log_fh,
        }
        if sys.platform == "win32":
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS  # type: ignore[attr-defined]
        else:
            kwargs["start_new_session"] = True
        proc = popen_hidden([gui_exe, *gui_prefix, "up"], **kwargs)
        write_pid_file(default_data_root() / "router.pid", proc.pid)
    except OSError as exc:
        return False, f"Failed to launch Splitch: {exc}"
    finally:
        log_fh.close()

    for _ in range(42):
        if _check_router_healthy(url, timeout=0.8):
            return True, f"Splitch ready at {url}"
        time.sleep(0.35)
    return False, f"Timed out waiting for Splitch at {url} (check {log_dir / 'router.log'})"


def launch_splitch_gui(
    *,
    router_url: str | None = None,
    start_tray: bool = True,
    open_browser: bool = True,
    launch_mode: Literal["auto", "app", "browser", "firefoxpwa"] | None = None,
) -> tuple[bool, str]:
    """Start Splitch if not running, launch system tray, and open Web UI (app-mode by default)."""
    cfg = load_desktop_config()
    if router_url:
        cfg.router_url = router_url.rstrip("/")
        if not any(h in cfg.router_url for h in ("127.0.0.1", "localhost")):
            cfg.mode = "remote"

    ok, msg = ensure_splitch_running(cfg)
    if start_tray and cfg.auto_tray and is_desktop_applicable():
        start_tray_detached(cfg.router_url)
    if open_browser:
        effective_mode = launch_mode or cfg.launch_mode
        open_url_in_app_mode(cfg.router_url, mode=effective_mode)
    if not ok:
        send_desktop_notification("Splitch", msg)
    return ok, msg


def restart_splitch_service() -> tuple[bool, str]:
    """Gracefully restart managed local Splitch router/agent service."""
    cfg = load_desktop_config()
    if cfg.mode == "remote":
        if cfg.local_service and sys.platform.startswith("linux") and shutil.which("systemctl"):
            res = run_hidden(
                ["systemctl", "--user", "restart", cfg.local_service],
                capture_output=True,
                text=True,
                timeout=10.0,
                check=False,
            )
            if res.returncode == 0:
                send_desktop_notification("Splitch", f"Restarted {cfg.local_service}")
                return True, f"Restarted {cfg.local_service}"
            return False, res.stderr.strip() or f"Failed to restart {cfg.local_service}"
        if sys.platform == "win32":
            from backend.shared.updater import _restart_detached_agent

            if _restart_detached_agent():
                send_desktop_notification("Splitch", "Restarted local Splitch agent")
                return True, "Restarted local Splitch agent"
        return True, "Remote mode: no local service configured"

    stop_splitch_graceful(stop_tray=False)
    time.sleep(0.4)
    return ensure_splitch_running(cfg)


def stop_splitch_graceful(*, stop_tray: bool = True) -> list[str]:
    """Gracefully terminate managed Splitch router, local agent service, and optionally tray."""
    cfg = load_desktop_config()
    stopped: list[str] = []

    # 1. Stop managed `splitch up` process tree via SIGTERM -> wait -> SIGKILL
    router_pid_file = default_data_root() / "router.pid"
    rpid = read_live_pid(router_pid_file)
    if rpid is not None:
        try:
            proc = psutil.Process(rpid)
            children = proc.children(recursive=True)
            proc.terminate()
            for ch in children:
                with contextlib.suppress(psutil.Error):
                    ch.terminate()
            _, alive = psutil.wait_procs([proc, *children], timeout=5.0)
            for p in alive:
                with contextlib.suppress(psutil.Error):
                    p.kill()
            stopped.append(f"managed router (PID {rpid})")
        except psutil.Error:
            pass
        with contextlib.suppress(OSError):
            router_pid_file.unlink()

    # 1b. Stop standalone detached `splitch agent` (Windows / non-systemd workers)
    agent_pid_file = default_data_root() / "agent.pid"
    apid = read_live_pid(agent_pid_file)
    if apid is not None and apid != os.getpid():
        try:
            proc = psutil.Process(apid)
            proc.terminate()
            try:
                proc.wait(timeout=4.0)
            except psutil.TimeoutExpired:
                proc.kill()
            stopped.append(f"managed agent (PID {apid})")
        except psutil.Error:
            pass
        with contextlib.suppress(OSError):
            agent_pid_file.unlink()

    # 2. Stop user systemd services if active
    if sys.platform.startswith("linux") and shutil.which("systemctl"):
        units = ["splitch-router.service", "splitch-agent.service"]
        if cfg.local_service and cfg.local_service not in units:
            units.append(cfg.local_service)
        for unit in units:
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                st = run_hidden(
                    ["systemctl", "--user", "is-active", unit],
                    capture_output=True,
                    text=True,
                    timeout=3.0,
                    check=False,
                )
                if st.stdout.strip() == "active":
                    run_hidden(["systemctl", "--user", "stop", unit], timeout=8.0, check=False)
                    stopped.append(unit)

    # 3. Optionally stop tray daemon (graceful tray_stop.ts on Windows avoids ghost icons)
    if stop_tray:
        tray_pid_file = default_data_root() / "tray.pid"
        tpid = read_live_pid(tray_pid_file)
        if tpid is not None and tpid != os.getpid():
            if sys.platform == "win32":
                stop_stamp = default_data_root() / "tray_stop.ts"
                with contextlib.suppress(OSError):
                    stop_stamp.parent.mkdir(parents=True, exist_ok=True)
                    stop_stamp.write_text(f"{time.time():.6f}\n", encoding="utf-8")
                try:
                    proc = psutil.Process(tpid)
                    try:
                        proc.wait(timeout=2.5)
                    except psutil.TimeoutExpired:
                        proc.terminate()
                except psutil.Error:
                    pass
                stopped.append(f"tray (PID {tpid})")
            else:
                with contextlib.suppress(OSError):
                    os.kill(tpid, signal.SIGTERM)
                    stopped.append(f"tray (PID {tpid})")
            with contextlib.suppress(OSError):
                tray_pid_file.unlink()

    if stopped:
        send_desktop_notification("Splitch", f"Stopped: {', '.join(stopped)}")
    return stopped
