"""
Splitch CLI — 1-command launcher for single-node or multi-node clusters.

Usage:
  splitch up [--engine-url http://127.0.0.1:11434] [--port 8080] [--enable-tools]
  splitch router [--config splitch.toml] [--host 0.0.0.0] [--port 8080]
  splitch agent [--id gpu-rig] [--engine-url http://127.0.0.1:8081] [--join http://ROUTER:8080]
  splitch init [--output splitch.toml]
  splitch doctor [--json] [--check-updates] [--fix]
  splitch update [--check] [--with-engine] [--agent-only] [--rebuild-ui] [--no-restart] [--force]
  splitch engine status|install|update [...]
  splitch version
"""

from __future__ import annotations

import argparse
import os
import sys

from backend.cli_commands import (
    _MAX_LOG_BACKUPS,
    _MAX_LOG_BYTES,
    _build_local_agent_cmd,
    _cmd_agent,
    _cmd_bench,
    _cmd_bench_kv,
    _cmd_desktop,
    _cmd_doctor,
    _cmd_engine,
    _cmd_init,
    _cmd_join,
    _cmd_launch,
    _cmd_logs,
    _cmd_rollback,
    _cmd_router,
    _cmd_secret,
    _cmd_service,
    _cmd_stop,
    _cmd_tls,
    _cmd_tray,
    _cmd_up,
    _cmd_update,
    _cmd_version,
    _detect_local_engine,
    _enforce_auth_on_exposed_bind,
    _ensure_local_router_keys,
    _ensure_std_streams,
    _guess_lan_ip,
    _maybe_start_local_llama_server,
    _resolve_local_llama_binary,
    _rotate_log_if_large,
    _slugify,
    _uvicorn_tls_and_proxy_kwargs,
    _win_register_task,
    ensure_utf8_stdio,
)
from backend.shared.updater import _restart_active_services

__all__ = [
    "_MAX_LOG_BACKUPS",
    "_MAX_LOG_BYTES",
    "_build_local_agent_cmd",
    "_cmd_agent",
    "_cmd_bench",
    "_cmd_desktop",
    "_cmd_doctor",
    "_cmd_engine",
    "_cmd_init",
    "_cmd_join",
    "_cmd_launch",
    "_cmd_logs",
    "_cmd_rollback",
    "_cmd_router",
    "_cmd_secret",
    "_cmd_service",
    "_cmd_stop",
    "_cmd_tls",
    "_cmd_tray",
    "_cmd_up",
    "_cmd_update",
    "_cmd_version",
    "_detect_local_engine",
    "_enforce_auth_on_exposed_bind",
    "_ensure_local_router_keys",
    "_ensure_std_streams",
    "_guess_lan_ip",
    "_maybe_start_local_llama_server",
    "_resolve_local_llama_binary",
    "_restart_active_services",
    "_rotate_log_if_large",
    "_slugify",
    "_uvicorn_tls_and_proxy_kwargs",
    "_win_register_task",
    "ensure_utf8_stdio",
    "main",
]


def main() -> None:
    _ensure_std_streams()
    parser = argparse.ArgumentParser(
        prog="splitch",
        description="Splitch — Hardware-aware multi-node local AI router & control plane",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    def _add_tls_flags(p: argparse.ArgumentParser, *, include_proxy: bool = True) -> None:
        p.add_argument("--ssl-certfile", default=None, help="Path to TLS PEM certificate / fullchain")
        p.add_argument("--ssl-keyfile", default=None, help="Path to TLS PEM private key")
        p.add_argument(
            "--tls-self-signed",
            action="store_true",
            help="Auto-generate and serve an ECDSA P-256 self-signed HTTPS certificate (default)",
        )
        p.add_argument(
            "--behind-proxy",
            "--http",
            dest="behind_proxy",
            action="store_true",
            help="Bind plain HTTP locally for an external TLS-terminating reverse proxy (Nginx/Caddy/Traefik)",
        )
        p.add_argument(
            "--letsencrypt-domain",
            default=None,
            help="Use Let's Encrypt certificate for <domain> (/etc/letsencrypt/live/<domain>)",
        )
        if include_proxy:
            p.add_argument(
                "--forwarded-allow-ips",
                default=None,
                help="Trusted reverse-proxy IPs/CIDRs for X-Forwarded-* headers (default: 127.0.0.1,::1)",
            )
            p.add_argument(
                "--no-proxy-headers",
                action="store_true",
                help="Ignore X-Forwarded-* proxy headers",
            )

    p_up = sub.add_parser("up", help="Start local agent + router + dashboard in one command")
    p_up.add_argument(
        "--host",
        default="127.0.0.1",
        help="Router bind address (default: 127.0.0.1; pass 0.0.0.0 to expose on LAN)",
    )
    p_up.add_argument("--port", type=int, default=8080)
    p_up.add_argument("--agent-port", type=int, default=8090)
    p_up.add_argument("--engine-url", default=None, help="Inference backend URL (auto-detected if omitted)")
    p_up.add_argument("--config", default=None, help="Optional splitch.toml path")
    p_up.add_argument("--workspace", default=None, help="Workspace root for Agent Chat tools")
    p_up.add_argument("--enable-tools", action="store_true", help="Opt-in to sandboxed workspace tools")
    p_up.add_argument(
        "--allow-unauthenticated",
        action="store_true",
        help="Explicitly allow binding a non-loopback address without SPLITCH_API_KEY / SPLITCH_API_KEY_HASH",
    )
    _add_tls_flags(p_up, include_proxy=True)
    p_up.set_defaults(func=_cmd_up)

    p_router = sub.add_parser("router", help="Run the Splitch router + dashboard")
    p_router.add_argument("--config", default=None, help="Path to splitch.toml")
    p_router.add_argument(
        "--host",
        default="127.0.0.1",
        help="Router bind address (default: 127.0.0.1; pass 0.0.0.0 with SPLITCH_API_KEY_HASH for LAN)",
    )
    p_router.add_argument("--port", type=int, default=8080)
    p_router.add_argument(
        "--allow-unauthenticated",
        action="store_true",
        help="Explicitly allow binding a non-loopback address without SPLITCH_API_KEY / SPLITCH_API_KEY_HASH",
    )
    _add_tls_flags(p_router, include_proxy=True)
    p_router.set_defaults(func=_cmd_router)

    p_agent = sub.add_parser("agent", help="Run the Splitch node telemetry & sync agent")
    p_agent.add_argument("--id", default=None, help="Node ID slug (defaults to hostname)")
    p_agent.add_argument("--name", default=None, help="Human-friendly display name")
    p_agent.add_argument("--role", choices=["gpu", "unified", "cpu"], default=None)
    p_agent.add_argument("--yield-on-gaming", action="store_true", help="Yield this node when Gaming Mode is active")
    p_agent.add_argument("--yield-gpus", default=None, help="Comma-separated GPU indices to monitor for Auto-Yield (empty = all GPUs)")
    p_agent.add_argument(
        "--host",
        default="127.0.0.1",
        help="Agent bind address (default: 127.0.0.1; pass 0.0.0.0 with SPLITCH_ROUTER_PUBLIC_KEY for LAN)",
    )
    p_agent.add_argument("--port", type=int, default=8090)
    p_agent.add_argument(
        "--allow-unauthenticated",
        action="store_true",
        help="Explicitly allow binding a non-loopback address without SPLITCH_ROUTER_PUBLIC_KEY / SPLITCH_AGENT_TOKEN",
    )
    p_agent.add_argument("--advertise-host", default=None, help="LAN/Tailscale IP advertised to router when using --join")
    p_agent.add_argument("--engine-url", default=None, help="Local llama-server/Ollama/LM Studio/vLLM URL")
    p_agent.add_argument("--media-url", default=None, help="Local sd-server (:8082) or ComfyUI (:8188) URL")
    p_agent.add_argument("--storage-path", default=None, help="Directory for managed GGUF files")
    p_agent.add_argument("--workspace", default=None, help="Allowed root for Agent Chat workspace tools")
    p_agent.add_argument("--enable-tools", action="store_true", help="Opt-in to sandboxed workspace tools")
    p_agent.add_argument("--join", default=None, help="Router URL to auto-register with (e.g. http://192.168.1.10:8080)")
    p_agent.add_argument("--join-token", default=None, help="Single-use join token minted by the router")
    p_agent.add_argument("--ca-sha256", default=None, help="Expected SHA-256 hex digest of target router's Cluster CA cert")
    p_agent.add_argument("--join-only", action="store_true", help="Register with router and exit (used by installers)")
    _add_tls_flags(p_agent, include_proxy=False)
    p_agent.set_defaults(func=_cmd_agent)

    p_tls = sub.add_parser("tls", help="Manage native HTTPS certificates (self-signed or Let's Encrypt)")
    tls_sub = p_tls.add_subparsers(dest="tls_cmd", required=True)

    p_tls_init = tls_sub.add_parser("init", help="Generate a SAN-equipped ECDSA self-signed TLS certificate")
    p_tls_init.add_argument("--domain", action="append", help="Additional DNS SAN (repeatable)")
    p_tls_init.add_argument("--ip", action="append", help="Additional IP SAN (repeatable)")
    p_tls_init.add_argument("--days", type=int, default=825, help="Validity period in days (default: 825)")
    p_tls_init.add_argument("--out-dir", default=None, help="Output directory for cert & key")
    p_tls_init.add_argument("--force", action="store_true", help="Overwrite existing self-signed cert")
    p_tls_init.set_defaults(func=_cmd_tls)

    p_tls_trust = tls_sub.add_parser(
        "trust",
        help="Install Splitch's local Cluster Root CA into your user OS trust store (Windows/macOS)",
    )
    p_tls_trust.add_argument("--out-dir", default=None, help="Directory containing cluster-ca.pem")
    p_tls_trust.set_defaults(func=_cmd_tls)

    p_tls_le = tls_sub.add_parser("letsencrypt", help="Issue a Let's Encrypt certificate via certbot")
    p_tls_le.add_argument("domain", help="Public domain name (e.g. ai.example.com)")
    p_tls_le.add_argument("--email", required=True, help="Contact email for Let's Encrypt ACME")
    p_tls_le.add_argument("--method", choices=["standalone", "webroot"], default="standalone")
    p_tls_le.add_argument("--webroot", default=None, help="Webroot directory when --method=webroot")
    p_tls_le.add_argument("--staging", action="store_true", help="Use Let's Encrypt staging server")
    p_tls_le.add_argument("--dry-run", action="store_true", help="Print certbot command without running")
    p_tls_le.set_defaults(func=_cmd_tls)

    p_tls_st = tls_sub.add_parser("status", help="Inspect active or self-signed TLS certificate")
    p_tls_st.add_argument("--cert", default=None, help="Certificate path to inspect")
    p_tls_st.add_argument("--json", action="store_true")
    p_tls_st.set_defaults(func=_cmd_tls)

    p_tls_en = tls_sub.add_parser(
        "enroll",
        help="Generate local agent key + CSR, get signed by router's Cluster CA, and restart agent",
    )
    p_tls_en.add_argument("router_url", help="Cluster router URL (e.g. https://192.168.1.10:8080)")
    p_tls_en.add_argument("--api-key", default="", help="Router API key (falls back to SPLITCH_API_KEY / desktop vault)")
    p_tls_en.add_argument("--node-id", default="", help="Node ID slug for certificate CN")
    p_tls_en.add_argument("--advertise-host", default="", help="Additional LAN IP SAN for CSR")
    p_tls_en.add_argument("--ca-bundle", default="", help="Optional CA bundle path for router HTTPS verification")
    p_tls_en.add_argument("--insecure", action="store_true", help="Disable TLS verification during initial enrollment")
    p_tls_en.add_argument("--no-restart", action="store_true", help="Skip restarting splitch-agent after enrollment")
    p_tls_en.set_defaults(func=_cmd_tls)

    p_sec = sub.add_parser(
        "secret",
        help="Salt/hash API keys, manage AES-256-GCM vault secrets, and generate Ed25519 agent keys",
    )
    sec_sub = p_sec.add_subparsers(dest="secret_cmd", required=True)

    p_sec_hash = sec_sub.add_parser("hash", help="Generate a salted hash for SPLITCH_API_KEY_HASH")
    p_sec_hash.add_argument("--algo", choices=["scrypt", "sha256"], default="scrypt")
    p_sec_hash.add_argument("--value", default=None, help="Optional value (prompts securely if omitted)")
    p_sec_hash.set_defaults(func=_cmd_secret)

    p_sec_set = sec_sub.add_parser("set", help="Store an encrypted secret in the local AES-256-GCM vault")
    p_sec_set.add_argument("name", help="Secret identifier (referenced as vault:<name>)")
    p_sec_set.add_argument("--value", default=None, help="Optional value (prompts securely if omitted)")
    p_sec_set.add_argument(
        "--allowed-host",
        action="append",
        default=None,
        help="Bind secret to an allowed hostname or host:port (repeatable; required for Second Opinion)",
    )
    p_sec_set.set_defaults(func=_cmd_secret)

    p_sec_list = sec_sub.add_parser("list", help="List secret names stored in the encrypted vault")
    p_sec_list.set_defaults(func=_cmd_secret)

    p_sec_del = sec_sub.add_parser("delete", help="Delete a secret from the encrypted vault")
    p_sec_del.add_argument("name", help="Secret identifier to delete")
    p_sec_del.set_defaults(func=_cmd_secret)

    p_sec_init = sec_sub.add_parser(
        "init-keys",
        help="Ensure router API key (0600 scrypt hash) and Ed25519 agent keypair exist",
    )
    p_sec_init.add_argument("--force", action="store_true", help="Regenerate Ed25519 keypair if present")
    p_sec_init.set_defaults(func=_cmd_secret)

    p_sec_show = sec_sub.add_parser(
        "show-key",
        help="Print the locally auto-generated router API key",
    )
    p_sec_show.set_defaults(func=_cmd_secret)

    p_sec_rot = sec_sub.add_parser(
        "rotate-key",
        help="Generate and persist a new router API key (invalidates prior auto-generated key)",
    )
    p_sec_rot.set_defaults(func=_cmd_secret)

    p_sec_keys = sec_sub.add_parser(
        "init-agent-keys",
        help="Generate Ed25519 keypair so router signs requests/tool approvals and agents verify with public key only",
    )
    p_sec_keys.add_argument("--out-dir", default=None, help="Output directory (defaults to SPLITCH_DATA_DIR)")
    p_sec_keys.add_argument("--force", action="store_true", help="Regenerate and overwrite existing keypair")
    p_sec_keys.set_defaults(func=_cmd_secret)

    p_init = sub.add_parser("init", help="Generate a starter splitch.toml for this machine")
    p_init.add_argument("--output", default="splitch.toml")
    p_init.add_argument("--engine-url", default=None)
    p_init.add_argument("--force", action="store_true")
    p_init.set_defaults(func=_cmd_init)

    p_doc = sub.add_parser("doctor", help="Diagnose Python, uv, Node, GPU, engines & config")
    p_doc.add_argument("--json", action="store_true", help="Emit JSON output")
    p_doc.add_argument(
        "--check-updates",
        action="store_true",
        help="Also query GitHub for upstream llama.cpp engine updates",
    )
    p_doc.add_argument(
        "--fix",
        action="store_true",
        help="Auto-install/update missing inference engine and rebuild missing dashboard UI",
    )
    p_doc.add_argument(
        "--engine", choices=["llama.cpp", "ollama", "sd.cpp", "mlx-lm", "strata"], default="llama.cpp"
    )
    p_doc.add_argument(
        "--with-media",
        action="store_true",
        help="With --fix, also install or update the managed sd.cpp image/video engine",
    )
    p_doc.add_argument(
        "--backend", choices=["auto", "cuda", "rocm", "vulkan", "sycl", "metal", "cpu"], default="auto"
    )
    p_doc.set_defaults(func=_cmd_doctor)

    p_eng = sub.add_parser(
        "engine",
        help="Inspect, install, or update local inference engines (llama.cpp / ollama)",
    )
    eng_sub = p_eng.add_subparsers(dest="engine_cmd", required=True)

    p_eng_st = eng_sub.add_parser("status", help="Show detected GPU backend and installed engines")
    p_eng_st.add_argument("--json", action="store_true")
    p_eng_st.add_argument("--check-remote", action="store_true", help="Check latest llama.cpp release")
    p_eng_st.add_argument(
        "--backend", choices=["auto", "cuda", "rocm", "vulkan", "sycl", "metal", "cpu"], default="auto"
    )
    p_eng_st.set_defaults(func=_cmd_engine)

    p_eng_in = eng_sub.add_parser(
        "install", help="Install managed llama.cpp, sd.cpp, mlx-lm, strata, or ollama backend"
    )
    p_eng_in.add_argument(
        "target", nargs="?", choices=["llama.cpp", "ollama", "sd.cpp", "mlx-lm", "strata"], default="llama.cpp"
    )
    p_eng_in.add_argument(
        "--backend", choices=["auto", "cuda", "rocm", "vulkan", "sycl", "metal", "cpu"], default="auto"
    )
    p_eng_in.add_argument(
        "--version", default="auto", help="Release tag (auto=channel default, latest, or e.g. b13581)"
    )
    p_eng_in.add_argument(
        "--channel", choices=["tested", "latest"], default=None, help="Engine update channel (default: tested)"
    )
    p_eng_in.add_argument("--bin-dir", default=None, help="Directory for engine shims")
    p_eng_in.add_argument("--force", action="store_true", help="Reinstall even if already at tag")
    p_eng_in.add_argument("--dry-run", action="store_true", help="Show resolved asset without downloading")
    p_eng_in.set_defaults(func=_cmd_engine)

    p_eng_up = eng_sub.add_parser(
        "update", help="Update managed llama.cpp, sd.cpp, mlx-lm, strata, or ollama backend"
    )
    p_eng_up.add_argument(
        "target", nargs="?", choices=["llama.cpp", "ollama", "sd.cpp", "mlx-lm", "strata"], default="llama.cpp"
    )
    p_eng_up.add_argument(
        "--backend", choices=["auto", "cuda", "rocm", "vulkan", "sycl", "metal", "cpu"], default="auto"
    )
    p_eng_up.add_argument(
        "--channel", choices=["tested", "latest"], default=None, help="Engine update channel (default: tested)"
    )
    p_eng_up.add_argument("--bin-dir", default=None, help="Directory for llama-server shim")
    p_eng_up.add_argument("--force", action="store_true", help="Force reinstall even if up to date")
    p_eng_up.add_argument("--dry-run", action="store_true", help="Show resolved update without downloading")
    p_eng_up.set_defaults(func=_cmd_engine)

    p_eng_svc = eng_sub.add_parser(
        "install-service",
        help="Install/update persistent llama-server user service (systemd on Linux, LaunchAgent on macOS)",
    )
    p_eng_svc.add_argument("--models-dir", default="", help="Override model storage directory")
    p_eng_svc.add_argument("--host", default="127.0.0.1")
    p_eng_svc.add_argument("--port", type=int, default=8081)
    p_eng_svc.add_argument("--ctx-size", type=int, default=32768)
    p_eng_svc.add_argument("--models-max", type=int, default=1)
    p_eng_svc.add_argument("--sleep-idle-seconds", type=int, default=600)
    p_eng_svc.add_argument("--no-flash-attn", action="store_true")
    p_eng_svc.add_argument("--bin-dir", default=None, help="Directory containing llama-server shim")
    p_eng_svc.add_argument("--no-start", action="store_true", help="Write unit/plist without starting")
    p_eng_svc.set_defaults(func=_cmd_engine)

    p_upd = sub.add_parser(
        "update",
        help="Self-update Splitch from git, sync Python/UI/engine deps & restart active services",
    )
    p_upd.add_argument("--check", action="store_true", help="Check for updates without modifying files")
    p_upd.add_argument("--branch", default=None, help="Override git branch to update from")
    p_upd.add_argument("--agent-only", action="store_true", help="Skip Node.js / dashboard rebuild")
    p_upd.add_argument("--rebuild-ui", action="store_true", help="Force dashboard UI rebuild")
    p_upd.add_argument(
        "--with-engine",
        action="store_true",
        help="Also install or update the managed inference engine (llama.cpp / ollama)",
    )
    p_upd.add_argument(
        "--engine-backend",
        choices=["auto", "cuda", "rocm", "vulkan", "sycl", "metal", "cpu"],
        default="auto",
    )
    p_upd.add_argument(
        "--engine-channel",
        choices=["tested", "latest"],
        default=None,
        help="Engine update channel: tested (CI-verified ceiling, default) or latest (bleeding edge)",
    )
    p_upd.add_argument("--no-restart", action="store_true", help="Do not restart active OS services")
    p_upd.add_argument("--force", action="store_true", help="Proceed even if working tree is dirty")
    p_upd.set_defaults(func=_cmd_update)

    p_rb = sub.add_parser(
        "rollback",
        help="Roll back Splitch to the previously recorded working git commit (or --to <sha>)",
    )
    p_rb.add_argument("--to", default=None, help="Explicit git commit SHA or tag to roll back to")
    p_rb.add_argument("--agent-only", action="store_true", help="Skip Node.js / dashboard rebuild")
    p_rb.add_argument("--rebuild-ui", action="store_true", help="Force dashboard UI rebuild")
    p_rb.add_argument("--no-restart", action="store_true", help="Do not restart active OS services")
    p_rb.add_argument("--force", action="store_true", help="Discard uncommitted working tree changes during rollback")
    p_rb.set_defaults(func=_cmd_rollback)

    p_ver = sub.add_parser("version", help="Print installed Splitch version")
    p_ver.set_defaults(func=_cmd_version)

    p_bench = sub.add_parser(
        "bench",
        help="Run TTFT, PP/TG t/s, concurrency, tool-calling & JSON eval benchmark across models/nodes",
    )
    p_bench.add_argument(
        "--router",
        default=os.getenv("SPLITCH_ROUTER_URL", "https://127.0.0.1:8080"),
        help="Target Splitch router or OpenAI-compatible base URL (default: https://127.0.0.1:8080)",
    )
    p_bench.add_argument(
        "--model",
        "-m",
        action="append",
        help="Target model or alias to benchmark (repeatable or comma-separated; default: auto)",
    )
    p_bench.add_argument("--max-tokens", type=int, default=96, help="Max completion tokens per run")
    p_bench.add_argument(
        "--concurrency",
        "-c",
        type=int,
        default=1,
        help="Parallel requests per model to measure aggregate throughput",
    )
    p_bench.add_argument("--no-tools", action="store_true", help="Skip native tool-calling accuracy probe")
    p_bench.add_argument("--no-json-eval", action="store_true", help="Skip structured JSON adherence probe")
    p_bench.add_argument("--prompt", default="", help="Custom benchmark prompt text")
    p_bench.add_argument("--api-key", default="", help="Optional SPLITCH_API_KEY bearer token")
    p_bench.add_argument("--json", action="store_true", help="Emit JSON benchmark report")
    p_bench.set_defaults(func=_cmd_bench)

    p_bkv = sub.add_parser(
        "bench-kv",
        help="Run long-context (8k-1M), KV compression shootout & anti-cheat NVMe KV resume benchmark",
    )
    p_bkv.add_argument(
        "--router",
        default=os.getenv("SPLITCH_ROUTER_URL", "https://127.0.0.1:8080"),
        help="Splitch router base URL",
    )
    p_bkv.add_argument("--node", required=True, help="Target cluster node ID (e.g. pc, mac)")
    p_bkv.add_argument("--model", "-m", action="append", help="Model ID(s) to benchmark")
    p_bkv.add_argument(
        "--preset",
        choices=["ceiling", "compression-shootout", "multi-model"],
        default="ceiling",
        help="Benchmark preset",
    )
    p_bkv.add_argument(
        "--contexts",
        default="8k,32k,64k,128k,256k",
        help="Comma-separated context ladder (e.g. 8k,32k,64k,128k,256k,512k,1M)",
    )
    p_bkv.add_argument("--no-cold-disk", action="store_true", help="Skip Linux POSIX_FADV_DONTNEED cold-NVMe flush")
    p_bkv.add_argument("--reconfigure-engine", action="store_true", help="Allow temporary engine restart to sweep KV quants / ctx")
    p_bkv.add_argument("--keep-snapshots", action="store_true", help="Retain temporary bench_kv_* NVMe snapshots")
    p_bkv.add_argument("--needles", type=int, default=3, help="Number of depth needles per rung (1..5)")
    p_bkv.add_argument("--layout", choices=["live", "matrix", "plain"], default="live", help="CLI TUI layout")
    p_bkv.add_argument("--out", default="", help="Write full KvBenchReport JSON receipt to path")
    p_bkv.add_argument("--emit-timeline", default="", help="Write phase timeline JSON for video rendering")
    p_bkv.add_argument("--ca-bundle", default="", help="Path to Cluster Root CA PEM")
    p_bkv.add_argument("--insecure", action="store_true", help="Skip TLS verification (dev only)")
    p_bkv.add_argument("--api-key", default="", help="Router API key (or SPLITCH_API_KEY env)")
    p_bkv.set_defaults(func=_cmd_bench_kv)

    p_launch = sub.add_parser("launch", help="Start Splitch if stopped, launch tray, and open Web UI")
    p_launch.add_argument("--url", default=None, help="Target Splitch router URL override")
    p_launch.add_argument("--no-tray", action="store_true", help="Do not launch system tray icon")
    p_launch.add_argument("--no-browser", action="store_true", help="Start services/tray without opening browser")
    p_launch_mode = p_launch.add_mutually_exclusive_group()
    p_launch_mode.add_argument("--app", action="store_true", help="Open in chromeless PWA/app window (default)")
    p_launch_mode.add_argument("--browser", action="store_true", help="Open in a standard browser tab")
    p_launch.set_defaults(func=_cmd_launch)

    p_tray = sub.add_parser("tray", help="Run Splitch cross-compositor system tray icon")
    p_tray.add_argument("--url", default=None, help="Target Splitch router URL override")
    p_tray.add_argument("--api-key", default=None, help="Optional SPLITCH_API_KEY override")
    p_tray.set_defaults(func=_cmd_tray)

    p_stop = sub.add_parser("stop", help="Gracefully stop managed local Splitch services and tray")
    p_stop.add_argument("--keep-tray", action="store_true", help="Leave system tray running")
    p_stop.set_defaults(func=_cmd_stop)

    p_join = sub.add_parser(
        "join",
        help="Convert a standalone Splitch install into a worker node joined to an existing router",
    )
    p_join.add_argument("router_url", help="Target cluster router URL (e.g. https://192.168.1.10:8080)")
    p_join.add_argument("--join-token", default="", help="One-time join token from target router")
    p_join.add_argument("--api-key", default="", help="Target router API key (if not using join token)")
    p_join.add_argument("--node-id", default="", help="Node ID slug override")
    p_join.add_argument("--name", default="", help="Display name override")
    p_join.add_argument("--role", choices=["gpu", "unified", "cpu"], default="gpu")
    p_join.add_argument("--advertise-host", default="", help="Advertised LAN IP/hostname")
    p_join.add_argument(
        "--purge-router-data",
        action="store_true",
        help="Delete unused standalone router DBs instead of archiving (models/ is always preserved)",
    )
    p_join.add_argument("--ca-sha256", default="", help="Expected SHA-256 hex digest of target router's Cluster CA cert")
    p_join.add_argument("--install-service", action="store_true", help="Register OS persistent agent service/task after joining")
    p_join.add_argument("--no-start", dest="start_agent", action="store_false", help="Do not start/restart splitch-agent after joining")
    p_join.add_argument("--dry-run", action="store_true", help="Validate without modifying local state")
    p_join.set_defaults(func=_cmd_join)

    p_desk = sub.add_parser("desktop", help="Manage OS desktop icon, application menu & tray autostart")
    desk_sub = p_desk.add_subparsers(dest="desktop_cmd", required=True)

    p_di = desk_sub.add_parser("install", help="Install App Menu / Start Menu shortcut, Desktop icon & icons")
    p_di.add_argument("--no-desktop-icon", action="store_true", help="Install App/Start Menu entry only")
    p_di.add_argument("--autostart", action="store_true", help="Start system tray automatically on login")
    p_di.add_argument("--url", default=None, help="Router URL for desktop launcher & tray")
    p_di.add_argument("--mode", choices=["local", "remote"], default=None)
    p_di.add_argument("--service", default=None, help="Local systemd user service to manage in remote mode")
    p_di.add_argument(
        "--api-key",
        default=None,
        help="Store router SPLITCH_API_KEY in local encrypted vault for tray & icon sync",
    )
    p_di.add_argument("--force", action="store_true", help="Install even if no desktop session env detected")
    p_di.set_defaults(func=_cmd_desktop)

    p_dak = desk_sub.add_parser(
        "set-api-key",
        help="Store (or clear) the router SPLITCH_API_KEY in local encrypted vault for tray & desktop sync",
    )
    p_dak.add_argument("--value", default=None, help="API key value (prompts securely if omitted)")
    p_dak.add_argument("--clear", action="store_true", help="Remove stored desktop API key from vault")
    p_dak.set_defaults(func=_cmd_desktop)

    p_du = desk_sub.add_parser("uninstall", help="Remove Splitch desktop shortcuts, icons & autostart")
    p_du.set_defaults(func=_cmd_desktop)

    p_ds = desk_sub.add_parser("status", help="Inspect installed shortcuts and running tray status")
    p_ds.add_argument("--json", action="store_true")
    p_ds.set_defaults(func=_cmd_desktop)

    p_dc = desk_sub.add_parser("check-updates", help="Check Splitch & engine updates and show desktop notification")
    p_dc.set_defaults(func=_cmd_desktop)

    p_dsi = desk_sub.add_parser(
        "sync-icon",
        help="Sync desktop, app menu/Start Menu & tray icon colors from router theme or flags",
    )
    p_dsi.add_argument("--url", default=None, help="Router URL to pull active theme from")
    p_dsi.add_argument("--accent", default=None, help="Accent hex color override (e.g. #22d3ee, or '' for default)")
    p_dsi.add_argument("--scheme", choices=["system", "dark", "light"], default=None)
    p_dsi.add_argument("--surface", choices=["default", "oled", "slate", "charcoal"], default=None)
    p_dsi.set_defaults(func=_cmd_desktop)

    p_svc = sub.add_parser(
        "service",
        help="Manage persistent background services (systemd / launchd / Windows Task Scheduler)",
    )
    svc_sub = p_svc.add_subparsers(dest="service_cmd", required=True)
    for scmd in ("install", "uninstall", "status", "restart"):
        ps = svc_sub.add_parser(scmd, help=f"{scmd.capitalize()} Splitch background service(s)")
        ps.add_argument("target", nargs="?", choices=["all", "router", "agent", "llama"], default="all")
        ps.set_defaults(func=_cmd_service)

    p_logs = sub.add_parser("logs", help="View recent router, agent, llama, or tray logs")
    p_logs.add_argument("target", nargs="?", choices=["router", "agent", "llama", "tray"], default="agent")
    p_logs.add_argument("-n", "--tail", type=int, default=80, help="Number of trailing lines")
    p_logs.add_argument("-f", "--follow", action="store_true", help="Stream new log lines")
    p_logs.set_defaults(func=_cmd_logs)

    args = parser.parse_args()
    sys.exit(args.func(args))


if __name__ == "__main__":
    main()
