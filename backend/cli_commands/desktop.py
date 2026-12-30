"""Desktop integration, GUI launcher, and system tray CLI commands."""

from __future__ import annotations

import argparse
import getpass
import json
import sys

import httpx

from backend.desktop.shortcuts import (
    clear_desktop_api_key,
    desktop_integration_status,
    install_desktop_integration,
    is_desktop_applicable,
    launch_splitch_gui,
    load_desktop_config,
    resolve_desktop_api_key,
    save_desktop_api_key,
    send_desktop_notification,
    sync_desktop_icons,
    uninstall_desktop_integration,
)
from backend.desktop.tray import run_tray
from backend.shared.engines import get_engine_status
from backend.shared.updater import check_update


def _cmd_launch(args: argparse.Namespace) -> int:
    launch_mode = None
    if getattr(args, "browser", False):
        launch_mode = "browser"
    elif getattr(args, "app", False):
        launch_mode = "app"
    ok, msg = launch_splitch_gui(
        router_url=args.url,
        start_tray=not bool(args.no_tray),
        open_browser=not bool(args.no_browser),
        launch_mode=launch_mode,
    )
    print(f"[splitch] {msg}")
    return 0 if ok else 1


def _cmd_tray(args: argparse.Namespace) -> int:
    return run_tray(router_url=args.url, api_key=getattr(args, "api_key", None))


def _cmd_desktop(args: argparse.Namespace) -> int:
    if args.desktop_cmd == "install":
        if not args.force and not is_desktop_applicable():
            print("[splitch] Headless session detected — skipped desktop shortcuts (pass --force to override).")
            return 0
        res = install_desktop_integration(
            desktop_icon=not bool(args.no_desktop_icon),
            autostart=bool(args.autostart),
            router_url=args.url,
            mode=args.mode,
            local_service=args.service,
            api_key=getattr(args, "api_key", None),
        )
        print(f"[splitch] Desktop integration installed ({res['platform']}):")
        for p in res["installed_paths"]:
            print(f"  ✓ {p}")
        return 0

    if args.desktop_cmd == "set-api-key":
        if getattr(args, "clear", False):
            removed = clear_desktop_api_key()
            print(
                "[splitch] Removed stored desktop API key from encrypted vault."
                if removed
                else "[splitch] No stored desktop API key found in vault."
            )
            return 0
        raw_val = getattr(args, "value", None)
        if raw_val is None:
            raw_val = getpass.getpass("Enter router SPLITCH_API_KEY (saved encrypted in local vault): ")
        if not raw_val.strip():
            print("[splitch] Error: API key cannot be empty (pass --clear to remove).", file=sys.stderr)
            return 1
        ref = save_desktop_api_key(raw_val)
        print(f"[splitch] Stored desktop API key securely ({ref}). Running tray will pick it up automatically.")
        return 0

    if args.desktop_cmd == "uninstall":
        res = uninstall_desktop_integration()
        if res["removed"]:
            for p in res["removed"]:
                print(f"  ✓ Removed {p}")
        else:
            print("[splitch] No desktop shortcuts found to remove.")
        return 0

    if args.desktop_cmd == "sync-icon":
        theme_payload: dict[str, object] | None = None
        if args.accent is not None or args.scheme is not None or args.surface is not None:
            cur = load_desktop_config().theme.model_dump()
            if args.accent is not None:
                cur["accent"] = args.accent.strip()
            if args.scheme is not None:
                cur["scheme"] = args.scheme
                cur["resolved_light"] = args.scheme == "light"
            if args.surface is not None:
                cur["surface"] = args.surface
            theme_payload = cur
        else:
            from backend.desktop.shortcuts import _resolve_ca_bundle

            target_url = (args.url or load_desktop_config().router_url or "http://127.0.0.1:8080").rstrip("/")
            api_key = resolve_desktop_api_key()
            headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
            verify = _resolve_ca_bundle()
            candidates = [target_url]
            if target_url.startswith("http://"):
                candidates.append("https://" + target_url.removeprefix("http://"))
            for cand in candidates:
                try:
                    req_kwargs: dict[str, object] = {"headers": headers, "timeout": 3.0}
                    if cand.startswith("https://") or verify is not True:
                        req_kwargs["verify"] = verify
                    r = httpx.get(f"{cand}/api/theme", **req_kwargs)
                    if r.status_code == 200:
                        theme_payload = r.json()
                        break
                    if r.status_code in (401, 403):
                        print(
                            "[splitch] Router rejected /api/theme (auth required) — run: splitch desktop set-api-key",
                            file=sys.stderr,
                        )
                        break
                except (httpx.HTTPError, ValueError):
                    continue
        res = sync_desktop_icons(theme_payload)
        print(f"[splitch] Synced desktop & tray icons ({res['platform']}, tag={res['tag']}):")
        for p in res["updated_paths"]:
            print(f"  ✓ {p}")
        return 0

    if args.desktop_cmd == "check-updates":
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
        send_desktop_notification("Splitch Updates", msg)
        print(f"[splitch] {msg}")
        return 0

    st = desktop_integration_status()
    if args.json:
        print(json.dumps(st, indent=2))
        return 0
    print(f"Splitch Desktop Status ({st['platform']})")
    print(f"  Desktop session:  {st['desktop_applicable']}")
    print(f"  App Menu entry:   {st['app_menu_installed']}")
    print(f"  Desktop shortcut: {st['desktop_icon_installed']}")
    print(f"  System tray:      {'running (PID ' + str(st['tray_pid']) + ')' if st['tray_running'] else 'stopped'}")
    print(f"  API key stored:   {st['api_key_configured']}")
    print(f"  Icon theme tag:   {st['theme_tag']} ({'in sync' if st['icons_in_sync'] else 'needs sync'})")
    print(f"  Target router:    {st['config']['router_url']} ({st['config']['mode']} mode)")
    return 0
