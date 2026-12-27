"""
Universal Cross-Platform System Tray for Splitch.

Linux Compositor / WM Support:
  - Tier 1 (Modern Wayland & X11): Native pure-Python `org.kde.StatusNotifierItem`
    + `com.canonical.dbusmenu` over `dbus-next`, registering with BOTH
    `org.kde.StatusNotifierWatcher` AND `org.freedesktop.StatusNotifierWatcher`,
    exporting BOTH `IconThemePath`/`IconName` AND `IconPixmap` (ARGB32), and
    auto-re-registering if the panel/bar restarts.
    Covers: KDE Plasma (Wayland/X11), Hyprland/Sway/River/Niri (Waybar, AGS, EWW,
    Quickshell, sfwbar), GNOME (AppIndicator/KStatusNotifierItem), COSMIC, XFCE,
    Cinnamon, MATE, LXQt, Budgie, Polybar, Deepin.
  - Tier 2 (Legacy Pure-X11 WMs without an SNI watcher: i3bar, dwm, openbox/tint2,
    stalonetray, trayer, fluxbox, icewm): Automatic fallback to `pystray` XEmbed.
  - macOS (`NSStatusBar`) & Windows (`Shell_NotifyIcon`): Native `pystray` + Pillow.

Live state updates arrive via `/ws/status` WebSocket (zero polling CPU/GPU wakeups).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import io
import json
import logging
import os
import ssl
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from backend.desktop._sni_dbus import run_linux_sni_tray
from backend.desktop.icons import (
    StatusBadge,
    ensure_tray_icon_theme,
    render_argb32_pixmap,
    render_menu_icon_png,
    render_png_bytes,
    theme_tag,
    tray_icon_stem,
)
from backend.desktop.shortcuts import (
    DesktopConfig,
    copy_to_clipboard,
    desktop_icons_in_sync,
    desktop_shortcuts_installed,
    load_desktop_config,
    open_path_in_file_manager,
    read_live_pid,
    resolve_desktop_api_key,
    restart_splitch_service,
    save_desktop_config,
    send_desktop_notification,
    set_tray_autostart,
    stop_splitch_graceful,
    sync_desktop_icons,
    write_pid_file,
)
from backend.router.config import default_data_root
from backend.shared.engines import get_engine_status
from backend.shared.subproc import popen_hidden
from backend.shared.updater import check_update
from backend.version import __version__ as VERSION

logger = logging.getLogger("splitch.tray")


@dataclass
class TrayMenuItem:
    id: int
    label: str = ""
    enabled: bool = True
    is_separator: bool = False
    toggle_type: str = ""  # "" | "checkmark" | "radio"
    toggle_state: int = -1  # -1 unset | 0 off | 1 on
    icon_name: str = ""
    icon_png: bytes = b""
    children: list[TrayMenuItem] = field(default_factory=list)
    on_click: Callable[[], None] | None = None


def _stable_menu_id(key: str) -> int:
    """Return a deterministic positive 31-bit integer ID for dbusmenu item caching."""
    val = int.from_bytes(hashlib.sha256(key.encode("utf-8")).digest()[:4], "big") & 0x7FFFFFFF
    return max(10, val)


class TrayController:
    """Shared live cluster state & menu model across all OS / compositor tray backends."""

    def __init__(self, router_url: str | None = None, api_key: str | None = None) -> None:
        self.cfg: DesktopConfig = load_desktop_config()
        if router_url:
            self.cfg.router_url = router_url.rstrip("/")
            if not any(h in self.cfg.router_url for h in ("127.0.0.1", "localhost")):
                self.cfg.mode = "remote"
        self.router_url: str = self.cfg.router_url.rstrip("/")
        self._explicit_api_key: str = (api_key or "").strip()
        self.api_key: str = self._explicit_api_key or resolve_desktop_api_key()
        self.online: bool = False
        self.auth_error: bool = False
        self.tls_error: bool = False
        self.snapshot: dict[str, Any] = {}
        self.theme: dict[str, Any] = self.cfg.theme.model_dump()
        self._theme_tag: str = theme_tag(self.theme)
        self._initial_sync_verified: bool = False
        self._started_at: float = time.time()
        self.update_note: str = ""
        self._notified_remote_sha: str = ""
        self.revision: int = 1
        self._listeners: list[Callable[[], None]] = []
        self._action_map: dict[int, Callable[[], None]] = {}
        self._stop_event = threading.Event()
        self._quit_callbacks: list[Callable[[], None]] = []
        self._pixmap_cache: dict[tuple[StatusBadge, str], list[tuple[int, int, bytes]]] = {}
        self._desktop_sync_lock = threading.Lock()
        self._desktop_sync_timer: threading.Timer | None = None

    def refresh_api_key(self) -> str:
        """Reload desktop API key from env / SecretVault / tray.env so newly saved keys work without restart."""
        if not self._explicit_api_key:
            self.api_key = resolve_desktop_api_key()
        return self.api_key

    def on_change(self, cb: Callable[[], None]) -> None:
        self._listeners.append(cb)

    def on_quit(self, cb: Callable[[], None]) -> None:
        self._quit_callbacks.append(cb)

    def _notify_changed(self) -> None:
        self.revision += 1
        for cb in list(self._listeners):
            with contextlib.suppress(Exception):
                cb()

    def request_quit(self) -> None:
        self._stop_event.set()
        with self._desktop_sync_lock:
            if self._desktop_sync_timer is not None:
                self._desktop_sync_timer.cancel()
                self._desktop_sync_timer = None
        for cb in list(self._quit_callbacks):
            with contextlib.suppress(Exception):
                cb()

    def _schedule_desktop_icon_sync(self, theme_snapshot: dict[str, Any]) -> None:
        """Debounce desktop/app-menu/launcher icon sync so color-picker drags stay smooth."""
        def _run() -> None:
            if self._stop_event.is_set():
                return
            with contextlib.suppress(OSError, RuntimeError, ValueError):
                sync_desktop_icons(theme_snapshot)

        with self._desktop_sync_lock:
            if self._desktop_sync_timer is not None:
                self._desktop_sync_timer.cancel()
            timer = threading.Timer(0.45, _run)
            timer.daemon = True
            self._desktop_sync_timer = timer
            timer.start()

    def apply_snapshot(self, data: dict[str, Any], *, sync_desktop: bool = True) -> None:
        """Apply a fresh `/api/status` or `/ws/status` snapshot and react to theme changes."""
        self.snapshot = data
        self.online = True
        self.auth_error = False
        self.tls_error = False
        raw_theme = data.get("theme")
        if isinstance(raw_theme, dict):
            new_tag = theme_tag(raw_theme)
            needs_sync = False
            if new_tag != self._theme_tag:
                self.theme = dict(raw_theme)
                self._theme_tag = new_tag
                self._pixmap_cache.clear()
                with contextlib.suppress(OSError, ValueError):
                    ensure_tray_icon_theme(
                        default_data_root() / "icons", theme=self.theme, prune=False
                    )
                needs_sync = True
            elif not self._initial_sync_verified:
                self.theme = dict(raw_theme)
                if (
                    sync_desktop
                    and not os.getenv("PYTEST_CURRENT_TEST")
                    and desktop_shortcuts_installed()
                    and not desktop_icons_in_sync(raw_theme)
                ):
                    with contextlib.suppress(OSError, ValueError):
                        ensure_tray_icon_theme(
                            default_data_root() / "icons", theme=self.theme, prune=False
                        )
                    needs_sync = True
            self._initial_sync_verified = True
            if needs_sync and sync_desktop and not os.getenv("PYTEST_CURRENT_TEST"):
                self._schedule_desktop_icon_sync(dict(self.theme))
        raw_upd = data.get("update_summary")
        if isinstance(raw_upd, dict):
            if raw_upd.get("update_available"):
                behind = int(raw_upd.get("behind_count") or 0)
                rsha = str(raw_upd.get("remote_sha") or "")
                suffix = "s" if behind != 1 else ""
                self.update_note = f"Update available ({behind} commit{suffix})"
                if (
                    rsha
                    and rsha != self._notified_remote_sha
                    and not os.getenv("PYTEST_CURRENT_TEST")
                ):
                    self._notified_remote_sha = rsha
                    send_desktop_notification(
                        "Splitch Update Available",
                        f"{behind} new commit{suffix} available ({rsha}). Open Settings → Security & System to update.",
                    )
            elif self.update_note.startswith("Update available"):
                self.update_note = ""
        self._notify_changed()

    def auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}

    @staticmethod
    def _ca_bundle_path() -> str | None:
        env_ca = os.getenv("SPLITCH_CA_BUNDLE", "").strip()
        if env_ca:
            return env_ca
        certs_dir = default_data_root() / "certs"
        for name in ("cluster-ca.pem", "ca.crt", "splitch-selfsigned.crt"):
            candidate = certs_dir / name
            if candidate.is_file():
                return str(candidate)
        return None

    def _httpx_verify(self) -> bool | ssl.SSLContext:
        ca = self._ca_bundle_path()
        if ca:
            with contextlib.suppress(OSError, ssl.SSLError):
                return ssl.create_default_context(cafile=ca)
        return True

    def _ws_ssl_context(self, ws_url: str) -> ssl.SSLContext | None:
        if not ws_url.startswith("wss://"):
            return None
        ca = self._ca_bundle_path()
        return ssl.create_default_context(cafile=ca) if ca else ssl.create_default_context()

    def status_badge(self) -> StatusBadge:
        if not self.online:
            return "offline"
        control = self.snapshot.get("control") or {}
        if control.get("gaming_mode"):
            return "warn"
        nodes = self.snapshot.get("nodes") or []
        if any(
            (n.get("busy_reason") or "").endswith(("_gpu_busy_app", "_gpu_busy", "_gpu_cooldown"))
            for n in nodes
        ):
            return "warn"
        if nodes and not all(n.get("online") for n in nodes):
            return "warn"
        return "ok"

    def icon_name(self) -> str:
        return tray_icon_stem(self.status_badge(), theme=self.theme)

    def icon_pixmaps(self) -> list[tuple[int, int, bytes]]:
        badge = self.status_badge()
        cache_key = (badge, self._theme_tag)
        if cache_key not in self._pixmap_cache:
            self._pixmap_cache[cache_key] = [
                render_argb32_pixmap(22, badge, theme=self.theme),
                render_argb32_pixmap(32, badge, theme=self.theme),
                render_argb32_pixmap(64, badge, theme=self.theme),
            ]
        return self._pixmap_cache[cache_key]

    def tooltip_summary(self) -> tuple[str, str]:
        nodes = self.snapshot.get("nodes") or []
        online_nodes = [n for n in nodes if n.get("online")]
        ver = self.snapshot.get("version") or VERSION
        if not self.online:
            if self.auth_error:
                return (
                    f"Splitch v{ver} — Auth Required",
                    f"Router requires API key ({self.router_url}) — run: splitch desktop set-api-key",
                )
            if self.tls_error:
                return (
                    f"Splitch v{ver} — TLS Cert Untrusted",
                    f"Set SPLITCH_CA_BUNDLE or trust ca.crt for {self.router_url}",
                )
            return f"Splitch v{ver} — Offline", f"Router unreachable ({self.router_url})"

        control = self.snapshot.get("control") or {}
        state_lbl = "Gaming Yield" if control.get("gaming_mode") else "Online"
        title = f"Splitch v{ver} — {state_lbl} ({len(online_nodes)}/{len(nodes)} nodes)"
        lines: list[str] = []
        for n in nodes:
            t = n.get("telemetry") or {}
            vram_tot = float(t.get("vram_total_mb") or 0.0)
            vram_used = float(t.get("vram_used_mb") or 0.0)
            mem_s = f"{vram_used / 1024:.1f}/{vram_tot / 1024:.1f} GB" if vram_tot > 0 else "CPU"
            st = "READY" if (n.get("online") and not n.get("busy_reason")) else (
                "OFFLINE" if not n.get("online") else str(n.get("busy_reason"))
            )
            lines.append(f"{n.get('display_name', n.get('node_id'))}: {mem_s} ({st})")
        if self.update_note and "Update available" in self.update_note:
            lines.append(self.update_note)
        return title, "\n".join(lines)

    # ── Actions ──────────────────────────────────────────────────────────────

    def action_open_app(self) -> None:
        from backend.desktop.shortcuts import launch_splitch_gui

        threading.Thread(
            target=lambda: launch_splitch_gui(
                router_url=self.router_url,
                start_tray=False,
                open_browser=True,
                launch_mode="app",
            ),
            daemon=True,
        ).start()

    def action_open_browser(self) -> None:
        from backend.desktop.shortcuts import launch_splitch_gui

        threading.Thread(
            target=lambda: launch_splitch_gui(
                router_url=self.router_url,
                start_tray=False,
                open_browser=True,
                launch_mode="browser",
            ),
            daemon=True,
        ).start()

    def action_open_ui(self) -> None:
        self.action_open_app()

    def action_copy_endpoint(self) -> None:
        endpoint = f"{self.router_url}/v1"
        ok = copy_to_clipboard(endpoint)
        send_desktop_notification(
            "Splitch",
            f"Copied {endpoint}" if ok else f"API endpoint: {endpoint}",
        )

    def _post_control(self, payload: dict[str, Any]) -> None:
        def _worker() -> None:
            try:
                r = httpx.post(
                    f"{self.router_url}/api/control",
                    json=payload,
                    headers=self.auth_headers(),
                    timeout=5.0,
                    verify=self._httpx_verify(),
                )
                if r.status_code == 200:
                    self.poll_once_sync()
            except httpx.HTTPError as exc:
                send_desktop_notification("Splitch", f"Control update failed: {exc}")

        threading.Thread(target=_worker, daemon=True).start()

    def action_toggle_gaming(self) -> None:
        cur = bool((self.snapshot.get("control") or {}).get("gaming_mode"))
        self._post_control({"gaming_mode": not cur})

    def action_set_force_node(self, node_id: str) -> None:
        self._post_control({"force_node": node_id})

    def action_check_updates(self) -> None:
        def _worker() -> None:
            self.update_note = "Checking updates…"
            self._notify_changed()
            try:
                up = check_update(fetch_remote=True)
                eng = get_engine_status(check_remote=True)
                parts: list[str] = []
                if up.update_available:
                    parts.append(f"Splitch update available ({up.behind_count} behind)")
                else:
                    parts.append(f"Splitch up to date ({up.local_sha or 'local'})")
                if eng.update_available and eng.latest_llama_tag:
                    parts.append(f"llama.cpp {eng.latest_llama_tag} available")
                elif eng.latest_llama_tag:
                    parts.append(f"llama.cpp {eng.latest_llama_tag} current")
                msg = " • ".join(parts)
                self.update_note = msg
                send_desktop_notification("Splitch Updates", msg)
            except (OSError, httpx.HTTPError, RuntimeError, ValueError) as exc:
                self.update_note = f"Update check failed: {exc}"
                send_desktop_notification("Splitch Updates", self.update_note)
            self._notify_changed()

        threading.Thread(target=_worker, daemon=True).start()

    def action_open_data_dir(self) -> None:
        open_path_in_file_manager(default_data_root())

    def action_toggle_autostart(self) -> None:
        new_val = not self.cfg.autostart
        set_tray_autostart(new_val)
        self.cfg.autostart = new_val
        send_desktop_notification(
            "Splitch", "Enabled tray start on login" if new_val else "Disabled tray start on login"
        )
        self._notify_changed()

    def action_restart(self) -> None:
        def _worker() -> None:
            ok, msg = restart_splitch_service()
            if not ok:
                send_desktop_notification("Splitch", msg)
            time.sleep(1.0)
            self.poll_once_sync()

        threading.Thread(target=_worker, daemon=True).start()

    def action_stop_and_quit(self) -> None:
        def _worker() -> None:
            stop_splitch_graceful(stop_tray=False)
            self.request_quit()

        threading.Thread(target=_worker, daemon=True).start()

    def action_quit_tray_only(self) -> None:
        self.request_quit()

    # ── Declarative Menu Builder ─────────────────────────────────────────────

    def build_menu(self) -> list[TrayMenuItem]:
        """Build fresh live menu items with deterministic semantic IDs (prevents dbusmenu caching/shift bugs)."""
        items: list[TrayMenuItem] = []
        actions: dict[int, Callable[[], None]] = {}
        used_ids: set[int] = set()

        def add(
            key: str,
            label: str = "",
            *,
            enabled: bool = True,
            is_separator: bool = False,
            toggle_type: str = "",
            toggle_state: int = -1,
            icon_key: str = "",
            icon_name: str = "",
            children: list[TrayMenuItem] | None = None,
            on_click: Callable[[], None] | None = None,
        ) -> TrayMenuItem:
            mid = _stable_menu_id(key)
            while mid in used_ids:
                mid += 1
            used_ids.add(mid)
            icon_png = render_menu_icon_png(icon_key, theme=self.theme) if icon_key else b""
            item = TrayMenuItem(
                id=mid,
                label=label,
                enabled=enabled,
                is_separator=is_separator,
                toggle_type=toggle_type,
                toggle_state=toggle_state,
                icon_name=icon_name,
                icon_png=icon_png,
                children=children or [],
                on_click=on_click,
            )
            if on_click is not None:
                actions[mid] = on_click
            return item

        title, _ = self.tooltip_summary()
        items.append(add("hdr:title", title, enabled=False, icon_key="web-app", icon_name="splitch"))
        items.append(add("hdr:endpoint", f"Endpoint: {self.router_url}/v1", enabled=False))
        if self.auth_error:
            items.append(add("hdr:auth", "  Auth needed: run `splitch desktop set-api-key`", enabled=False))
        if self.tls_error:
            items.append(add("hdr:tls", "  TLS cert untrusted: set SPLITCH_CA_BUNDLE", enabled=False))

        nodes = self.snapshot.get("nodes") or []
        loaded_models: list[str] = []
        for idx, n in enumerate(nodes):
            t = n.get("telemetry") or {}
            vram_tot = float(t.get("vram_total_mb") or 0.0)
            vram_used = float(t.get("vram_used_mb") or 0.0)
            g_cnt = int(t.get("gpu_count") or len(t.get("gpus") or []))
            gpu_tag = f"{g_cnt} GPUs · " if g_cnt > 1 else ""
            mem_s = f"{vram_used / 1024:.1f}/{vram_tot / 1024:.1f} GB" if vram_tot > 0 else "CPU"
            dot = "●" if (n.get("online") and not n.get("busy_reason")) else ("◐" if n.get("online") else "○")
            nid = str(n.get("node_id") or idx)
            name = n.get("display_name") or nid or "node"
            st = "READY" if (n.get("online") and not n.get("busy_reason")) else (
                "OFFLINE" if not n.get("online") else str(n.get("busy_reason")).upper()
            )
            items.append(add(f"node:{nid}", f"  {dot} {name} — {gpu_tag}{mem_s} ({st})", enabled=False))
            for m in t.get("models") or []:
                if isinstance(m, dict) and m.get("status") == "loaded" and m.get("id"):
                    loaded_models.append(str(m["id"]))

        if loaded_models:
            preview = ", ".join(dict.fromkeys(loaded_models))
            if len(preview) > 52:
                preview = preview[:49] + "…"
            items.append(add("hdr:loaded", f"  Loaded: {preview}", enabled=False))

        if self.update_note:
            items.append(add("hdr:update", f"  {self.update_note}", enabled=False))

        items.append(add("sep:1", is_separator=True))
        items.append(
            add(
                "act:open_app",
                "Open Web App",
                icon_key="web-app",
                icon_name="splitch",
                on_click=self.action_open_app,
            )
        )
        items.append(
            add(
                "act:open_browser",
                "Open in Browser",
                icon_key="web-browser",
                icon_name="applications-internet",
                on_click=self.action_open_browser,
            )
        )
        items.append(
            add(
                "act:copy_endpoint",
                "Copy API Endpoint (/v1)",
                icon_key="copy",
                icon_name="edit-copy",
                on_click=self.action_copy_endpoint,
            )
        )

        control = self.snapshot.get("control") or {}
        gaming = bool(control.get("gaming_mode"))
        force_node = str(control.get("force_node") or "auto")

        items.append(
            add(
                "act:gaming_mode",
                "Gaming Mode (Yield GPUs)",
                enabled=self.online,
                toggle_type="checkmark",
                toggle_state=1 if gaming else 0,
                icon_key="gaming",
                icon_name="input-gaming",
                on_click=self.action_toggle_gaming,
            )
        )

        # Routing Target submenu
        route_children: list[TrayMenuItem] = [
            add(
                "route:auto",
                "Auto Split",
                enabled=self.online,
                toggle_type="radio",
                toggle_state=1 if force_node == "auto" else 0,
                on_click=lambda: self.action_set_force_node("auto"),
            )
        ]
        for n in nodes:
            nid = str(n.get("node_id") or "")
            dname = str(n.get("display_name") or nid)
            if nid:
                route_children.append(
                    add(
                        f"route:{nid}",
                        dname,
                        enabled=self.online,
                        toggle_type="radio",
                        toggle_state=1 if force_node == nid else 0,
                        on_click=lambda _nid=nid: self.action_set_force_node(_nid),
                    )
                )
        items.append(
            add(
                "sub:routing",
                "Routing Target",
                enabled=self.online,
                icon_key="routing",
                icon_name="network-workgroup",
                children=route_children,
            )
        )

        items.append(add("sep:2", is_separator=True))
        items.append(
            add(
                "act:check_updates",
                "Check for Updates…",
                icon_key="update",
                icon_name="view-refresh",
                on_click=self.action_check_updates,
            )
        )
        items.append(
            add(
                "act:open_data_dir",
                "Open Data & Logs Folder",
                icon_key="folder",
                icon_name="folder-open",
                on_click=self.action_open_data_dir,
            )
        )
        items.append(
            add(
                "act:autostart",
                "Start Tray on Login",
                toggle_type="checkmark",
                toggle_state=1 if self.cfg.autostart else 0,
                icon_key="autostart",
                icon_name="system-run",
                on_click=self.action_toggle_autostart,
            )
        )

        items.append(add("sep:3", is_separator=True))
        restart_label = (
            f"Restart Local Agent ({self.cfg.local_service})"
            if (self.cfg.mode == "remote" and self.cfg.local_service)
            else "Start / Restart Splitch"
        )
        items.append(
            add(
                "act:restart",
                restart_label,
                icon_key="restart",
                icon_name="system-reboot",
                on_click=self.action_restart,
            )
        )
        stop_label = (
            "Stop Local Agent & Quit"
            if self.cfg.mode == "remote"
            else "Graceful Shutdown & Quit"
        )
        items.append(
            add(
                "act:stop_quit",
                stop_label,
                icon_key="stop",
                icon_name="system-shutdown",
                on_click=self.action_stop_and_quit,
            )
        )
        items.append(
            add(
                "act:quit_tray",
                "Quit Tray Only",
                icon_key="quit",
                icon_name="application-exit",
                on_click=self.action_quit_tray_only,
            )
        )

        self._action_map = actions
        return items

    def trigger_item(self, item_id: int) -> None:
        cb = self._action_map.get(item_id)
        if cb is not None:
            cb()

    # ── Live State Subscription (WebSocket with HTTP fallback) ───────────────

    def _upgrade_http_to_https(self) -> None:
        if not self.router_url.startswith("http://"):
            return
        https_url = "https://" + self.router_url.removeprefix("http://")
        old_url = self.router_url
        self.router_url = https_url
        if self.cfg.router_url.rstrip("/") == old_url:
            self.cfg.router_url = https_url
            with contextlib.suppress(OSError):
                save_desktop_config(self.cfg)

    def poll_once_sync(self) -> None:
        self.refresh_api_key()
        if (
            not os.getenv("PYTEST_CURRENT_TEST")
            and _check_tray_restart_needed(self._started_at, default_data_root())
        ):
            _reexec_tray(self.router_url)
            return
        verify = self._httpx_verify()
        urls = [self.router_url]
        if self.router_url.startswith("http://"):
            urls.append("https://" + self.router_url.removeprefix("http://"))

        saw_tls_error = False
        for idx, candidate in enumerate(urls):
            try:
                req_kwargs: dict[str, Any] = {
                    "headers": self.auth_headers(),
                    "timeout": 3.0,
                }
                if candidate.startswith("https://") or verify is not True:
                    req_kwargs["verify"] = verify
                r = httpx.get(f"{candidate}/api/status", **req_kwargs)
                if r.status_code == 200:
                    if idx > 0:
                        self._upgrade_http_to_https()
                    self.apply_snapshot(r.json())
                    return
                if r.status_code in (401, 403):
                    if idx > 0:
                        self._upgrade_http_to_https()
                    changed = self.online or not self.auth_error or self.tls_error
                    self.online = False
                    self.auth_error = True
                    self.tls_error = False
                    if changed:
                        self._notify_changed()
                    return
            except httpx.HTTPError as exc:
                if "CERTIFICATE_VERIFY_FAILED" in str(exc) or isinstance(
                    getattr(exc, "__cause__", None), ssl.SSLCertVerificationError
                ):
                    saw_tls_error = True
            except ValueError:
                pass

        changed = self.online or self.auth_error or (self.tls_error != saw_tls_error)
        self.online = False
        self.auth_error = False
        self.tls_error = saw_tls_error
        if changed:
            self._notify_changed()

    def _mint_ws_ticket(self, api_key: str) -> str | None:
        """Exchange the bearer API key for a short-lived single-use WebSocket ticket."""
        verify = self._httpx_verify()
        req_kwargs: dict[str, Any] = {
            "headers": {"Authorization": f"Bearer {api_key}"},
            "timeout": 4.0,
        }
        if self.router_url.startswith("https://") or verify is not True:
            req_kwargs["verify"] = verify
        try:
            r = httpx.post(f"{self.router_url}/api/auth/ws-ticket", **req_kwargs)
            if r.status_code == 200:
                ticket = str(r.json().get("ticket") or "").strip()
                if ticket:
                    return ticket
        except (httpx.HTTPError, ValueError, OSError):
            pass
        return None

    async def watch_status_loop(self) -> None:
        """Async WebSocket subscriber to `/ws/status` (auto-reconnects cleanly)."""
        from urllib.parse import quote

        import websockets
        import websockets.exceptions

        backoff = 1.5
        while not self._stop_event.is_set():
            key = self.refresh_api_key()
            ws_base = self.router_url.replace("https://", "wss://").replace("http://", "ws://")
            ws_url = f"{ws_base}/ws/status"
            connect_kwargs: dict[str, Any] = {
                "open_timeout": 4.0,
                "ping_interval": 20.0,
                "ping_timeout": 10.0,
                "ssl": self._ws_ssl_context(ws_url),
            }
            if key:
                ticket = await asyncio.to_thread(self._mint_ws_ticket, key)
                if ticket:
                    ws_url = f"{ws_url}?ticket={quote(ticket, safe='')}"
                else:
                    connect_kwargs["additional_headers"] = {"Authorization": f"Bearer {key}"}
            try:
                async with websockets.connect(ws_url, **connect_kwargs) as ws:
                    backoff = 1.5
                    async for raw in ws:
                        if self._stop_event.is_set():
                            break
                        if _check_tray_stop_needed(self._started_at, default_data_root()):
                            self.request_quit()
                            break
                        if _check_tray_restart_needed(self._started_at, default_data_root()):
                            _reexec_tray(self.router_url)
                            break
                        try:
                            data = json.loads(raw)
                        except ValueError:
                            continue
                        if isinstance(data, dict):
                            self.apply_snapshot(data)
            except websockets.exceptions.ConnectionClosed as exc:
                rcvd = getattr(exc, "rcvd", None)
                if rcvd is not None and getattr(rcvd, "code", None) == 1008:
                    changed = self.online or not self.auth_error
                    self.online = False
                    self.auth_error = True
                    if changed:
                        self._notify_changed()
                logger.debug("Tray WebSocket closed (%s)", type(exc).__name__)
            except (
                websockets.exceptions.WebSocketException,
                OSError,
                httpx.HTTPError,
                TimeoutError,
                ValueError,
                RuntimeError,
            ) as exc:
                logger.debug("Tray WebSocket reconnecting after %s", type(exc).__name__)
            except Exception as exc:  # noqa: BLE001 — keep tray watcher alive across transport errors
                logger.warning("Unexpected tray WebSocket error: %s", exc)
            if self._stop_event.is_set():
                break
            # Fallback single HTTP check in case WS dropped or is blocked by proxy
            await asyncio.to_thread(self.poll_once_sync)
            await asyncio.sleep(backoff)
            backoff = min(10.0, backoff * 1.4)


# ── Tier 2 / macOS / Windows: `pystray` + Pillow Backend ────────────────────


def _check_tray_stop_needed(started_at: float, data_root: Path) -> bool:
    """Return True if `<data_root>/tray_stop.ts` is newer than `started_at`."""
    stamp_file = data_root / "tray_stop.ts"
    if not stamp_file.is_file():
        return False
    try:
        raw = stamp_file.read_text(encoding="utf-8").strip()
        return float(raw) > started_at
    except (OSError, ValueError):
        return False


def _check_tray_restart_needed(started_at: float, data_root: Path) -> bool:
    """Return True if `<data_root>/tray_restart.ts` is newer than `started_at`."""
    stamp_file = data_root / "tray_restart.ts"
    if not stamp_file.is_file():
        return False
    try:
        raw = stamp_file.read_text(encoding="utf-8").strip()
        return float(raw) > started_at
    except (OSError, ValueError):
        return False


def _enable_windows_dpi_awareness() -> None:
    """Enable Per-Monitor-V2 DPI awareness on Windows 10/11 for crisp HiDPI tray menus."""
    if sys.platform != "win32":
        return
    with contextlib.suppress(Exception):
        import ctypes

        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))


def _reexec_tray(
    router_url: str | None = None,
    *,
    stop_icon: Callable[[], None] | None = None,
) -> None:
    """Reload the tray process inside the user's own GUI session across Linux/macOS/Windows."""
    import shutil
    import subprocess

    from backend.desktop.shortcuts import start_tray_detached

    pid_file = default_data_root() / "tray.pid"
    with contextlib.suppress(OSError):
        pid_file.unlink(missing_ok=True)
    if sys.platform == "win32":
        if stop_icon is not None:
            with contextlib.suppress(Exception):
                stop_icon()
        start_tray_detached(router_url=router_url)
        os._exit(0)
    if sys.platform == "darwin":
        # Never os.execv() in-place on macOS: replacing an active AppKit/NSSceneStatusItem
        # image in the same PID orphans BoardServices scene registration and hides the icon.
        plist = Path.home() / "Library" / "LaunchAgents" / "com.splitch.tray.plist"
        launchctl = shutil.which("launchctl")
        if plist.is_file() and launchctl:
            uid = os.getuid()
            with contextlib.suppress(OSError):
                popen_hidden(
                    [launchctl, "kickstart", "-k", f"gui/{uid}/com.splitch.tray"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                os._exit(0)
        start_tray_detached(router_url=router_url)
        os._exit(0)
    try:
        argv = [sys.executable, *sys.argv] if not getattr(sys, "frozen", False) else list(sys.argv)
        os.execv(argv[0], argv)
    except OSError:
        start_tray_detached(router_url=router_url)
        os._exit(0)


def _make_pystray_action(fn: Callable[[], Any]) -> Callable[[Any, Any], None]:
    """2-parameter action wrapper required by pystray.MenuItem._assert_action()."""

    def _act(_icon: Any, _item: Any) -> None:
        fn()

    return _act


def _make_pystray_checked(is_checked: bool) -> Callable[[Any], bool]:
    """1-parameter checked wrapper required by pystray.MenuItem()."""

    def _chk(_item: Any) -> bool:
        return is_checked

    return _chk


def build_pystray_menu(items: list[TrayMenuItem]) -> Any:
    """Convert TrayMenuItem list into a real pystray.Menu (headless-testable)."""
    import pystray

    def _convert(menu_items: list[TrayMenuItem]) -> list[Any]:
        out: list[Any] = []
        for it in menu_items:
            if it.is_separator:
                out.append(pystray.Menu.SEPARATOR)
                continue
            if it.children:
                out.append(
                    pystray.MenuItem(
                        it.label,
                        pystray.Menu(*_convert(it.children)),
                        enabled=it.enabled,
                    )
                )
                continue
            cb = it.on_click
            checked = (
                _make_pystray_checked(it.toggle_state == 1)
                if it.toggle_type in ("checkmark", "radio")
                else None
            )
            out.append(
                pystray.MenuItem(
                    it.label,
                    _make_pystray_action(cb) if cb else None,
                    enabled=it.enabled,
                    checked=checked,
                    radio=(it.toggle_type == "radio"),
                    default=(it.label == "Open Web App"),
                )
            )
        return out

    return pystray.Menu(*_convert(items))


def _make_tray_sync_scheduler(
    apply_fn: Callable[[], None],
    dispatch_fn: Callable[[Callable[[], None]], None] | None = None,
) -> Callable[[], None]:
    """Return a thread-safe, coalescing scheduler for tray UI/menu updates.

    On macOS (`darwin`), AppKit's `-[NSStatusItem setMenu:]` crashes with
    `SIGTRAP` (`BSServiceMainRunLoopQueue assertBarrierOnQueue`) when called
    from a background WebSocket thread. Callers pass `AppHelper.callAfter` as
    `dispatch_fn` so updates execute strictly on the Cocoa main RunLoop.
    """
    lock = threading.Lock()
    state = {"pending": False}

    def _run_coalesced() -> None:
        with lock:
            state["pending"] = False
        apply_fn()

    def _schedule() -> None:
        if dispatch_fn is None:
            apply_fn()
            return
        with lock:
            if state["pending"]:
                return
            state["pending"] = True
        dispatch_fn(_run_coalesced)

    return _schedule


def _darwin_main_thread_dispatch() -> Callable[[Callable[[], None]], None] | None:
    """Return `PyObjCTools.AppHelper.callAfter` on macOS when available."""
    if sys.platform != "darwin":
        return None
    try:
        from PyObjCTools import AppHelper
    except ImportError:
        return None
    return AppHelper.callAfter


def _format_pystray_tooltip(title: str, body: str) -> str:
    """Format `(title, body)` into a Windows/macOS pystray tooltip (max 127 chars)."""
    body_lines = [ln for ln in (body or "").splitlines() if ln.strip()]
    out = title
    for ln in body_lines:
        candidate = f"{out}\n{ln}"
        if len(candidate) <= 127:
            out = candidate
        else:
            if out == title:
                out = candidate[:127]
            break
    return out[:127]


def _run_pystray_tray(ctrl: TrayController) -> None:
    import pystray
    from PIL import Image

    _enable_windows_dpi_awareness()
    img_cache: dict[tuple[StatusBadge, str], Any] = {}
    ui_lock = threading.Lock()

    def _get_image() -> Any:
        b = ctrl.status_badge()
        key = (b, ctrl._theme_tag)
        if key not in img_cache:
            # Keep cache bounded to current theme only
            if len(img_cache) > 8:
                img_cache.clear()
            img = Image.open(io.BytesIO(render_png_bytes(64, b, theme=ctrl.theme))).convert("RGBA")
            img.load()
            img_cache[key] = img
        return img_cache[key]

    def _build_menu() -> Any:
        return build_pystray_menu(ctrl.build_menu())

    icon = pystray.Icon("splitch", _get_image(), "Splitch", menu=_build_menu())
    dispatch = _darwin_main_thread_dispatch()

    def _apply_sync() -> None:
        with ui_lock:
            title, body = ctrl.tooltip_summary()
            icon.icon = _get_image()
            icon.title = _format_pystray_tooltip(title, body)
            # Setting `icon.menu` invokes `pystray` `_update_menu()` once on the current thread.
            icon.menu = _build_menu()

    def _stop_icon() -> None:
        if dispatch is not None:
            dispatch(icon.stop)
        else:
            icon.stop()

    ctrl.on_change(_make_tray_sync_scheduler(_apply_sync, dispatch))
    ctrl.on_quit(_stop_icon)

    # Start background WebSocket loop only after pystray initializes the GUI RunLoop
    def _bg_ws() -> None:
        asyncio.run(ctrl.watch_status_loop())

    def _setup(ic: Any) -> None:
        ic.visible = True
        threading.Thread(target=_bg_ws, daemon=True).start()

    icon.run(setup=_setup)


def run_tray(router_url: str | None = None, api_key: str | None = None) -> int:
    """Entry point for `splitch tray` with single-instance lock & automatic compositor selection."""
    pid_file = default_data_root() / "tray.pid"
    existing = read_live_pid(pid_file)
    if existing is not None and existing != os.getpid():
        print(f"[splitch] System tray is already running (PID {existing}).")
        return 0

    write_pid_file(pid_file, os.getpid())
    ctrl = TrayController(router_url=router_url, api_key=api_key)

    try:
        if sys.platform.startswith("linux"):
            try:
                ran_sni = asyncio.run(run_linux_sni_tray(ctrl))
                if ran_sni:
                    return 0
            except ImportError:
                logger.warning("dbus-next not installed; falling back to pystray")
            except (OSError, RuntimeError) as exc:
                logger.warning("SNI tray backend unavailable (%s); trying pystray fallback", exc)

        try:
            _run_pystray_tray(ctrl)
            return 0
        except ImportError:
            print(
                "[splitch] System tray dependencies not installed. "
                "Install with: uv sync --extra desktop",
                file=sys.stderr,
            )
            return 1
        except (OSError, RuntimeError) as exc:
            print(f"[splitch] Tray backend error: {exc}", file=sys.stderr)
            return 1
    finally:
        if read_live_pid(pid_file) == os.getpid():
            with contextlib.suppress(OSError):
                pid_file.unlink()
