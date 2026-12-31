<h1 align="center">
  <img src="docs/assets/splitch-banner.svg" alt="Splitch" width="284" height="72" />
</h1>

<p align="center">
  <strong>An intelligent control plane for your local AI infrastructure.</strong><br />
  Splitch routes local AI requests across your home machines (hand-tested on Linux NVIDIA, Windows 11 NVIDIA CUDA, macOS Apple Silicon, and Windows 11 Intel iGPU; Linux discrete AMD ROCm in preview) with automatic GPU yielding when you launch a game and KV-cache save/restore for long chats.<br />
  Unlike <code>llama-swap</code>, LiteLLM, GPUStack, LocalAI, or Ollama, it monitors live GPU usage to step out of the way for 3D apps and moves new requests to a standby node automatically.
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg?style=flat-square" alt="MIT License" /></a>
  <img src="https://img.shields.io/badge/python-3.11%2B-3776ab.svg?style=flat-square" alt="Python 3.11+" />
  <a href="docs/wiki/Home.md"><img src="https://img.shields.io/badge/docs-Wiki-10b981.svg?style=flat-square" alt="Wiki" /></a>
  <a href="https://github.com/RaveAgainstTheMachine/splitch/discussions"><img src="https://img.shields.io/badge/community-Discussions-6366f1.svg?style=flat-square" alt="Discussions" /></a>
</p>

<p align="center">
  <a href="#quickstart">Quickstart</a> •
  <a href="#status">What Works</a> •
  <a href="#demos">Live Demos</a> •
  <a href="#benchmarks">Benchmarks</a> •
  <a href="#screenshots">Screenshots</a> •
  <a href="#security">Security</a> •
  <a href="docs/wiki/Home.md">Wiki</a>
</p>

---

## Why Splitch

- **Game on your AI box without killing your chat:** Live GPU telemetry detects 3D workloads, unloads models if needed, and routes new requests (and pre-first-chunk errors) to your standby node.
- **One endpoint for everything:** Serves OpenAI (`/v1/chat/completions`, `/v1/responses`, `/v1/embeddings`), Anthropic (`/v1/messages`), FIM (`/infill`), and image/video endpoints over `llama-server`, Apple Silicon `mlx-lm`, Strata, Ollama, LM Studio, vLLM, `sd-server`, and ComfyUI.
- **Built-in IDE, Schedules & cluster UI:** Includes a 3-column Agent Chat with workspace file tree, Git review + 1-click Undo Turn checkpoints, Scheduled/Repeating Tasks (Gaming-Mode & idle-GPU aware), MCP/Skills management, HF GGUF/MLX pulls with hardware-fit checks, universal engine backend switching, and one-click cluster updates/rollbacks.

---

<a id="status"></a>

## What Works Today

Full OS × GPU × Engine compatibility table: [Support Matrix](docs/wiki/Support-Matrix.md).

| Maturity | Capabilities |
| :--- | :--- |
| **Core** | OpenAI & Anthropic APIs, Gaming-Mode GPU auto-yield & failover, KV-aware routing & cross-node KV migration, auto-aliases with recency + non-abliterated tie-breaking, concurrent `llama-server` + Apple Silicon `mlx-lm` sidecar, universal engine backend mismatch detection & 1-click switcher, HF Xet/HTTP downloads, Router-as-Cluster-CA HTTPS + loopback-only signed `/engine/proxy/*`, sandboxed Agent Chat tools with Harness Resilience, AES-GCM secret vault, Windows 11 parity (Win32 PDH live GPU telemetry, managed engine runtime config, Job Objects, NTFS secret ACLs) |
| **Beta / Experimental (Opt-In)** | Scheduled & Repeating Tasks (`once` / `interval` / 5-field `cron`, read-only default), Markdown Knowledge Vault, Automatic Vision Relay, HITL Visual Capture/Annotation, Multi-node Swarm orchestration, Strata Sparse MoE sidecar, Media Studio (`sd-server` / ComfyUI / Jeveration), MCP/Skills auto-discovery, cross-OS tray icon & live accent sync |

---

<a id="benchmarks"></a>

## Benchmarks (`v0.89.0`)

Measured live on a warmed-up 2-node cluster (**RTX 4090 24 GB** running `Qwen3.8-27B-UD-Q4_K_XL` via loopback `llama-server` + signed `/engine/proxy/*` + **Apple M4 12 GB** running `Qwen3.5-9B-MLX-8bit` via concurrent `mlx-lm` sidecar, CA-verified HTTPS):

| Metric | Measured Result |
| :--- | :--- |
| **Router Overhead vs Direct Engine** | Direct `127.0.0.1:8081`: **44.56 tok/s** vs Splitch `heavy` (CA-HTTPS + Ed25519 `req3:`): **44.05 tok/s** (**-1.14%**) |
| **KV-Prefix Resume (RTX 4090, 27B)** | **~7k tok:** 2,712.6 ms → **205.1 ms** (**13.2×**) · **~27k tok:** 5,753.3 ms → **253.2 ms** (**22.7×**, 1.66 GB disk restore in 150.9 ms) |
| **Gaming-Mode Yield / Recover** | **23.6 ms** yield → Apple M4 MLX (**473.9 ms** TTFT) / **78.2 ms** recover |
| **Tool & JSON Eval (`heavy`, 27B)** | Tool-calling **PASS**, Structured JSON **PASS** |

Methodology, raw tables, and reproduction scripts: [Benchmarks](docs/wiki/Benchmarks.md).

---

<a id="demos"></a>

## Live Demos (`v0.90.0`)

Captured live against a 2-node cluster (**RTX 4090 24 GB** + **Apple M4 12 GB**) with `scripts/record-demos.py`:

| Demo | What It Shows | Video |
| :--- | :--- | :--- |
| **1. Real Gaming-Mode Auto-Yield (Dual-Screen)** | Launching **Crimson Desert Enhanced** automatically evicts 20 GB LLM from RTX 4090 (`GPU YIELDED` at 99% game util) → live `/v1/chat/completions` auto-routes to Apple M4 → VRAM freed on exit | [MP4](docs/assets/demos/demo-1-gaming-yield.mp4) |
| **2. KV-Prefix Resume** | Cold `~6k`-token prefill (`4,182 ms` TTFT) vs disk KV save/restore (`242 ms`) → warm resume (`476 ms`, **`8.8×` faster**) | [MP4](docs/assets/demos/demo-2-kv-resume.mp4) |
| **3. One API for Every Tool** | Live Routing Traces for Claude Code (`/v1/messages`), Codex CLI (`/v1/responses`), and OpenCode (`/v1/chat/completions`) | [MP4](docs/assets/demos/demo-3-unified-api.mp4) |

<details open>
<summary>Watch inline previews (Gaming-Mode Yield · KV-Prefix Resume · Unified API Traces)</summary>
<p align="center">
  <img src="docs/assets/demos/demo-1-gaming-yield.webp" alt="Gaming-Mode Auto-Yield and Failover Demo" width="100%" loading="lazy" />
</p>
<p align="center">
  <img src="docs/assets/demos/demo-2-kv-resume.webp" alt="KV-Prefix Resume Speedup Demo" width="100%" loading="lazy" />
</p>
<p align="center">
  <img src="docs/assets/demos/demo-3-unified-api.webp" alt="Unified OpenAI and Anthropic API Live Traces Demo" width="100%" loading="lazy" />
</p>
</details>

---

<a id="screenshots"></a>

## Screenshots

<p align="center">
  <a href="docs/assets/screenshots/chat-preview.png">
    <img src="docs/assets/screenshots/chat-preview.png" alt="Splitch Agent Chat IDE" width="100%" />
  </a>
</p>

<details>
<summary>More screenshots (Overview, Media Studio, Models, Workspace, MCP, Skills, Settings)</summary>
<table>
  <tr>
    <td width="50%"><img src="docs/assets/screenshots/overview.webp" alt="Cluster Overview" width="100%" loading="lazy" /></td>
    <td width="50%"><img src="docs/assets/screenshots/models.png" alt="Models & Aliases" width="100%" loading="lazy" /></td>
  </tr>
  <tr>
    <td width="50%"><img src="docs/assets/screenshots/media-studio.png" alt="Media Studio" width="100%" loading="lazy" /></td>
    <td width="50%"><img src="docs/assets/screenshots/workspace-git.png" alt="Workspace & Git Review" width="100%" loading="lazy" /></td>
  </tr>
  <tr>
    <td width="50%"><img src="docs/assets/screenshots/mcp-servers.png" alt="MCP Servers" width="100%" loading="lazy" /></td>
    <td width="50%"><img src="docs/assets/screenshots/skills.png" alt="Skills Library" width="100%" loading="lazy" /></td>
  </tr>
  <tr>
    <td width="50%"><img src="docs/assets/screenshots/settings.png" alt="Settings & Client Setup" width="100%" loading="lazy" /></td>
    <td width="50%"><img src="docs/assets/screenshots/appearance.png" alt="Appearance & Theme" width="100%" loading="lazy" /></td>
  </tr>
</table>
</details>

---

<a id="quickstart"></a>

## Quickstart

No preinstalled Git, Python, Node.js, VC++ Redistributable, or inference engine required. Both installers fetch missing prerequisites (SHA-256-verified `uv` and `Node.js 22`, Python 3.12, and a hardware-matched `llama.cpp` binary) and track them for 3-tier uninstall (keep models + data, keep models only, or purge all).

```bash
# macOS & Linux (pinned release tag)
curl -fsSLO https://raw.githubusercontent.com/RaveAgainstTheMachine/splitch/v0.91.0/install.sh
SPLITCH_REF=v0.91.0 sh install.sh

# Windows (PowerShell — works on fresh Windows 11)
irm https://raw.githubusercontent.com/RaveAgainstTheMachine/splitch/v0.91.0/install.ps1 | iex
```

Windows GUI installer (`Splitch-Setup-vX.Y.Z-win-x64.exe`) and portable zip are on [GitHub Releases](https://github.com/RaveAgainstTheMachine/splitch/releases/latest) (currently unsigned; verify against `SHA256SUMS-win-x64.txt`).

```bash
# Start single-node router + agent + dashboard (native HTTPS)
splitch up

# Join a second GPU node to an existing router (auto-enrolls Cluster CA cert)
splitch agent --host 0.0.0.0 --id gpu-rig --role gpu --yield-on-gaming --join https://<ROUTER_IP>:8080
```

Connect any OpenAI or Anthropic client:

```bash
# OpenAI-compatible Chat
curl --cacert ~/.local/share/splitch/certs/cluster-ca.pem \
  https://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer $SPLITCH_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model":"auto","messages":[{"role":"user","content":"Hello"}]}'

# Claude Code
ANTHROPIC_BASE_URL="https://127.0.0.1:8080" ANTHROPIC_AUTH_TOKEN="$SPLITCH_API_KEY" ANTHROPIC_MODEL="heavy" claude
```

See [Installation & Deployment](docs/wiki/Installation-and-Deployment.md) and [Clients & Integrations](docs/wiki/Clients-and-Integrations.md) for Docker, `systemd`, `launchd`, and 18 client configs.

---

<a id="security"></a>

## Security

- **HTTPS + Auth by default:** Router acts as a pure-Python Cluster Root CA (`cluster-ca.pem`), signs worker CSRs (`agent.crt`), requires auth on non-loopback binds, and signs router-to-agent requests + tool approvals with Ed25519.
- **Secrets & sessions:** Auto-generated 256-bit router API keys use salted SHA-256 (user passphrases use salted `scrypt` off the event loop with per-IP rate limiting), MCP/search keys are AES-256-GCM encrypted at rest with `0600` POSIX / NTFS owner-only ACLs, WebSockets use single-use tickets (no `?token=`), and sessions use `HttpOnly`, `SameSite=Strict`, CSRF-guarded cookies.
- **Sandboxed tools:** Workspace tools are opt-in and fail closed behind Linux `bwrap`, macOS `seatbelt`, or Windows Win32 `AppContainer` + Job Object (`SPLITCH_CMD_SANDBOX=required`).
- **Supply chain & privacy:** Pinned SHA-256 digests in installers, traversal-safe archive extraction, zero telemetry. Details: [Security & Troubleshooting](docs/wiki/Security-and-Troubleshooting.md).

---

## How Splitch Is Built

Splitch is developed with AI coding agents — including dogfooding Splitch itself for local diff reviews, log triage, and doc parity checks across a 3-node Linux/macOS/Windows cluster. Every change is gated by a 6-stage pre-flight harness (`1,020+` zero-internal-mock tests, headless Chromium E2E, cross-OS CI), independent adversarial security verification, and hand-tested live hardware validation — see [AGENTS.md](AGENTS.md) and [SECURITY-INVARIANTS.md](docs/SECURITY-INVARIANTS.md).

---

## Docs & Contributing

Start at the [Wiki Home](docs/wiki/Home.md) ([API Reference](docs/wiki/API-Reference.md), [CLI & Updater](docs/wiki/CLI-and-Updater-Reference.md), [Configuration](docs/wiki/Configuration-and-Routing.md), [Support Matrix](docs/wiki/Support-Matrix.md)).

```bash
./scripts/preflight.sh   # leak scan, SemVer parity, ruff, Vitest, tsc/vite build, pytest
```

Questions or ideas: [GitHub Discussions](https://github.com/RaveAgainstTheMachine/splitch/discussions) · [Roadmap](ROADMAP.md) · [Contributing](CONTRIBUTING.md) · [Changelog](CHANGELOG.md) · [MIT License](LICENSE)
