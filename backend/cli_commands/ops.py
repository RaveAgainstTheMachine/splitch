"""Operational CLI commands: `version`, `bench`, `doctor`, `engine`, `update`, `rollback`."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from backend.cli_commands.bench_kv_tui import parse_contexts_arg, run_kv_bench_cli
from backend.router.telemetry import VERSION
from backend.shared.bench import BenchRunRequest, format_bench_table, run_benchmark_suite
from backend.shared.engines import (
    get_engine_status,
    install_llama_service,
    install_or_update_engine,
)
from backend.shared.models.telemetry import KvBenchRequest
from backend.shared.progress import TerminalProgress
from backend.shared.updater import (
    fix_doctor_issues,
    perform_rollback,
    perform_update,
    reconcile_os_services,
    run_doctor,
)


def _cmd_version(_args: argparse.Namespace) -> int:
    print(f"splitch {VERSION}")
    return 0


def _cmd_bench(args: argparse.Namespace) -> int:
    import asyncio

    models: list[str] = []
    for raw in args.model or ["auto"]:
        for part in str(raw).split(","):
            cleaned = part.strip()
            if cleaned and cleaned not in models:
                models.append(cleaned)
    req = BenchRunRequest(
        models=models or ["auto"],
        max_tokens=args.max_tokens,
        concurrency=args.concurrency,
        include_tool_eval=not bool(args.no_tools),
        include_json_eval=not bool(args.no_json_eval),
        prompt=args.prompt or "",
    )
    api_key = (args.api_key or os.getenv("SPLITCH_API_KEY", "")).strip()
    report = asyncio.run(
        run_benchmark_suite(
            req,
            router_url=args.router,
            api_key=api_key,
        )
    )
    if args.json:
        print(json.dumps(report.model_dump(mode="json"), indent=2))
    else:
        print(format_bench_table(report))
    return 0 if all(r.ok for r in report.results) else 1


def _cmd_bench_kv(args: argparse.Namespace) -> int:
    models: list[str] = []
    for raw in args.model or []:
        for part in str(raw).split(","):
            cleaned = part.strip()
            if cleaned and cleaned not in models:
                models.append(cleaned)
    req = KvBenchRequest(
        node_id=args.node,
        models=models,
        preset=args.preset,
        contexts=parse_contexts_arg(args.contexts),
        cold_disk=not bool(args.no_cold_disk),
        allow_engine_reconfigure=bool(args.reconfigure_engine),
        keep_snapshots=bool(args.keep_snapshots),
        needles_per_rung=int(args.needles),
    )
    api_key = (args.api_key or os.getenv("SPLITCH_API_KEY", "")).strip()
    return run_kv_bench_cli(
        router_url=args.router,
        api_key=api_key,
        req=req,
        layout=args.layout,
        ca_bundle=args.ca_bundle or "",
        insecure=bool(args.insecure),
        out_path=args.out or "",
        timeline_path=args.emit_timeline or "",
    )


def _cmd_doctor(args: argparse.Namespace) -> int:
    if args.fix:
        print("[splitch] Running automated doctor fixes...")
        for msg in reconcile_os_services():
            print(f"  ✓ {msg}")
        progress = TerminalProgress()
        for msg in fix_doctor_issues(
            engine=args.engine,
            backend=args.backend,
            with_media=bool(getattr(args, "with_media", False)),
            progress=progress,
        ):
            print(f"  ✓ {msg}")
        print()

    report = run_doctor(check_engine_updates=bool(args.check_updates))
    if args.json:
        print(json.dumps(report.model_dump(mode="json"), indent=2))
        return 0 if report.ok else 1

    enc = getattr(sys.stdout, "encoding", None) or "ascii"
    try:
        "─·✓▲✗".encode(enc)
        unicode_ok = True
    except (UnicodeEncodeError, LookupError):
        unicode_ok = False
    if unicode_ok:
        icons = {"ok": "✓", "warn": "▲", "error": "✗", "info": "·"}
        rule = "─" * 64
        sep = " · "
    else:
        icons = {"ok": "[ok]", "warn": "[!]", "error": "[ERR]", "info": "[i]"}
        rule = "-" * 64
        sep = " | "
    colors = {"ok": "1;32", "warn": "1;33", "error": "1;31", "info": "90"}
    use_color = (
        sys.stdout.isatty()
        and os.getenv("TERM", "") != "dumb"
        and not bool(os.getenv("NO_COLOR", "").strip())
    )

    def _c(code: str, text: str) -> str:
        return f"\x1b[{code}m{text}\x1b[0m" if use_color else text

    groups: list[tuple[str, set[str]]] = [
        (
            "Runtime & Source",
            {"python", "uv", "git", "git_drift", "repo_origin", "breadcrumb", "nodejs", "dashboard_dist"},
        ),
        (
            "Hardware & Engines",
            {"accelerator", "engine_binary", "engine_binary_alignment", "local_engine", "media_engine"},
        ),
        (
            "Services & Config",
            {
                "engine_service",
                "engine_config",
                "engine_tcc",
                "desktop_tray",
                "desktop_tray_deps",
                "data_dir",
                "sqlite_schema",
            },
        ),
        ("Security & Connectivity", {"security", "desktop_router"}),
    ]
    grouped_names = {n for _, ns in groups for n in ns}
    by_name = {c.name: c for c in report.checks}

    print(
        _c("1;35", f"Splitch v{report.version}")
        + _c("90", f"{sep}Environment Doctor{sep}{report.platform}/{report.arch}")
    )
    print(_c("90", rule))
    print(f"  {_c('90', 'App dir  ')} {report.app_dir} {_c('90', f'({report.install_mode})')}")
    print(f"  {_c('90', 'Data root')} {report.data_root}")

    def _print_check(chk: Any) -> None:
        glyph = _c(colors.get(chk.status, "0"), icons.get(chk.status, "?"))
        label = chk.name.replace("_", " ")
        summary_txt = chk.summary if chk.status != "error" else _c("31", chk.summary)
        print(f"  {glyph} {label:24s} {summary_txt}")
        if chk.detail:
            print(f"    {'':24s} {_c('90', chk.detail)}")
        if chk.fix:
            print(f"    {'':24s} {_c('33', 'Fix:')} {chk.fix}")

    for title, names in groups:
        present = [by_name[n] for n in names if n in by_name]
        order = {c.name: idx for idx, c in enumerate(report.checks)}
        present.sort(key=lambda c: order.get(c.name, 999))
        if not present:
            continue
        print(f"\n  {_c('1', title)}")
        for chk in present:
            _print_check(chk)

    extras = [c for c in report.checks if c.name not in grouped_names]
    if extras:
        print(f"\n  {_c('1', 'Other')}")
        for chk in extras:
            _print_check(chk)

    n_ok = sum(1 for c in report.checks if c.status == "ok")
    n_warn = sum(1 for c in report.checks if c.status == "warn")
    n_err = sum(1 for c in report.checks if c.status == "error")
    n_info = sum(1 for c in report.checks if c.status == "info")
    print(_c("90", f"\n{rule}"))
    parts = [
        _c("32", f"{n_ok} passed"),
        _c("33", f"{n_warn} warning{'s' if n_warn != 1 else ''}") if n_warn else _c("90", "0 warnings"),
        _c("31", f"{n_err} error{'s' if n_err != 1 else ''}") if n_err else _c("90", "0 errors"),
    ]
    if n_info:
        parts.append(_c("90", f"{n_info} info"))
    print("  " + _c("90", sep).join(parts))
    if n_warn or n_err:
        print(_c("90", "  Tip: run `splitch doctor --fix` to apply safe automated repairs."))
    return 0 if report.ok else 1


def _cmd_engine(args: argparse.Namespace) -> int:
    if args.engine_cmd == "status":
        st = get_engine_status(
            check_remote=bool(args.check_remote),
            backend_override=args.backend,
        )
        if args.json:
            print(json.dumps(st.model_dump(mode="json"), indent=2))
            return 0
        cuda_note = f" (CUDA {st.cuda_version})" if st.cuda_version else ""
        print(
            f"Splitch Engine Status ({st.platform}/{st.arch}) — "
            f"recommended backend: {st.recommended_backend}{cuda_note}"
        )
        if st.detected_gpus:
            for g in st.detected_gpus:
                vram_s = f" · {g.vram_total_mb / 1024:.1f} GB" if g.vram_total_mb > 0 else ""
                print(f"  [gpu] GPU {g.index} [{g.vendor}] {g.name}{vram_s}")
        if st.installed:
            for e in st.installed:
                kind = "managed" if e.managed else "system"
                print(
                    f"  [ok] {e.engine:10s} ({kind}) {e.build_tag or e.version or 'present'} — {e.path}"
                )
        else:
            print("  [!]  No local engine binaries installed (run `splitch engine install llama.cpp`)")
        if st.latest_llama_tag:
            flag = "UPDATE AVAILABLE" if st.update_available else "up to date"
            print(
                f"  [i]  Upstream llama.cpp: {st.latest_llama_tag} ({flag})"
                + (f" — asset: {st.matched_asset}" if st.matched_asset else "")
            )
            if st.matched_cudart_asset:
                print(f"       CUDA runtime asset: {st.matched_cudart_asset}")
        if st.error:
            print(f"  [!]  {st.error}", file=sys.stderr)
        return 0

    if args.engine_cmd == "install-service":
        res = install_llama_service(
            storage_path=str(getattr(args, "models_dir", "") or ""),
            host=str(getattr(args, "host", "127.0.0.1") or "127.0.0.1"),
            port=int(getattr(args, "port", 8081) or 8081),
            ctx_size=int(getattr(args, "ctx_size", 32768) or 32768),
            flash_attn=not bool(getattr(args, "no_flash_attn", False)),
            models_max=int(getattr(args, "models_max", 1) or 1),
            sleep_idle_seconds=int(getattr(args, "sleep_idle_seconds", 600) or 600),
            bin_dir=Path(args.bin_dir).expanduser() if getattr(args, "bin_dir", None) else None,
            start_now=not bool(getattr(args, "no_start", False)),
        )
        for step in res.steps:
            print(f"  ✓ {step}")
        if not res.ok:
            print(f"[splitch] engine install-service failed: {res.error}", file=sys.stderr)
            return 1
        return 0

    progress = TerminalProgress()
    res = install_or_update_engine(
        args.target,
        backend=args.backend,
        version=getattr(args, "version", "auto"),
        channel=getattr(args, "channel", None),
        bin_dir=Path(args.bin_dir).expanduser() if getattr(args, "bin_dir", None) else None,
        force=bool(args.force),
        dry_run=bool(getattr(args, "dry_run", False)),
        progress=progress,
    )
    if getattr(args, "dry_run", False) or res.action == "dry-run":
        for step in res.steps:
            print(f"  ✓ {step}")
    elif res.ok and res.shim_path:
        print(f"  ✓ Shim ready: {res.shim_path}")
    if not res.ok:
        print(f"[splitch] Engine {args.engine_cmd} failed: {res.error}", file=sys.stderr)
        return 1
    return 0


def _cmd_update(args: argparse.Namespace) -> int:
    progress = TerminalProgress()
    res = perform_update(
        branch=args.branch,
        agent_only=bool(args.agent_only),
        rebuild_ui=bool(args.rebuild_ui),
        restart_services=not bool(args.no_restart),
        force=bool(args.force),
        check_only=bool(args.check),
        with_engine=bool(args.with_engine),
        engine_backend=args.engine_backend,
        engine_channel=args.engine_channel,
        progress=progress,
    )
    for step in res.steps:
        print(f"  ✓ {step}")
    if not res.ok:
        rb_note = " (rolled back cleanly to previous commit)" if res.rolled_back else ""
        print(f"[splitch] Update error{rb_note}: {res.error}", file=sys.stderr)
        return 1
    if args.check:
        return 0
    if res.updated or res.ui_rebuilt:
        print(f"[splitch] Update complete ({res.previous_sha} -> {res.current_sha}).")
    else:
        print(f"[splitch] Already up to date ({res.current_sha}).")
    return 0


def _cmd_rollback(args: argparse.Namespace) -> int:
    progress = TerminalProgress()
    res = perform_rollback(
        to_sha=args.to,
        agent_only=bool(args.agent_only),
        rebuild_ui=bool(args.rebuild_ui),
        restart_services=not bool(args.no_restart),
        force=bool(args.force),
        progress=progress,
    )
    for step in res.steps:
        print(f"  ✓ {step}")
    if not res.ok:
        print(f"[splitch] Rollback error: {res.error}", file=sys.stderr)
        return 1
    print(f"[splitch] Rolled back ({res.previous_sha} -> {res.current_sha}).")
    return 0
