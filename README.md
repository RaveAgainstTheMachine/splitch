<h1 align="center">
  <img src="docs/assets/splitch-banner.svg" alt="Splitch" width="284" height="72" />
</h1>

<p align="center">
  <strong>Your hardware. One AI cluster.</strong><br />
  Hardware-aware multi-node local AI router, Gaming-Mode GPU auto-yielder, Agent Chat IDE, and Media Studio.<br />
  <em>One cluster. Any hardware. Your AI.</em>
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg?style=for-the-badge" height="30" alt="MIT License" /></a>
  <img src="https://img.shields.io/badge/python-3.11%2B-3776ab.svg?style=for-the-badge" height="30" alt="Python 3.11+" />
  <img src="https://img.shields.io/badge/stack-FastAPI%20%2B%20React%20%2B%20SQLite-6366f1.svg?style=for-the-badge" height="30" alt="FastAPI + React + SQLite" />
  <a href="docs/wiki/Home.md"><img src="https://img.shields.io/badge/docs-Wiki-10b981.svg?style=for-the-badge" height="30" alt="Documentation Wiki" /></a>
  <a href="CONTRIBUTING.md"><img src="https://img.shields.io/badge/PRs-welcome-f59e0b.svg?style=for-the-badge" height="30" alt="PRs Welcome" /></a>
</p>

<p align="center">
  <a href="#core-pillars">Core Pillars</a> •
  <a href="#benchmarks">Benchmarks</a> •
  <a href="#screenshots">Screenshots</a> •
  <a href="#quickstart">Quickstart</a> •
  <a href="#security">Security</a> •
  <a href="docs/wiki/Home.md">Full Wiki</a> •
  <a href="docs/wiki/API-Reference.md">API Reference</a>
</p>

---

<a id="core-pillars"></a>

## Core Pillars

1. **Multiple Computers, One Local AI Cluster:** Pool an NVIDIA gaming PC, an AMD/Intel compute box, an Apple Silicon Mac, and an always-on Linux server behind a single hardware-aware router. Start on one machine (`splitch up`) and add nodes without changing client URLs.
2. **Automatic GPU Yielding When Gaming:** Live GPU telemetry (`nvidia-smi pmon`, ROCm, Vulkan, Apple Silicon) detects 3D games or creative workloads, yields the busy GPU, and automatically fails over new requests and pre-first-chunk stream errors to your standby node (active mid-stream failures terminate cleanly rather than migrating tokens mid-generation).
3. **One Unified Endpoint for Every Tool:** Exposes OpenAI Chat (`/v1/chat/completions`), OpenAI Responses (`/v1/responses`), Anthropic Messages (`/v1/messages`), Embeddings (`/v1/embeddings`), FIM (`/infill`), and Images/Videos (`/v1/images/generations`) over **`llama-server`**, **Apple Silicon `mlx-lm`**, **Strata (Sparse MoE)**, **Ollama**, **LM Studio**, **vLLM**, **`sd-server`**, **ComfyUI**, and **Jeveration (1-pass)** — plus a built-in **Agent Chat IDE** (with **Workspace File Tree**, **Git Review & AI Commit**, and **Artifact Preview**), **Media Studio**, **MCP/Skills control plane**, **UI Cluster Update & Rollback**, **Vault-Backed Cross-OS Tray/Desktop Icon Sync**, and **Benchmark harness**.

### Feature Maturity (What Works Today)

| Status | Capabilities |
| :--- | :--- |
| **Core / Stable** | OpenAI `/v1/chat/completions` & `/v1/responses`, Anthropic `/v1/messages`, GPU Auto-Yield & failover, metadata-first model discovery (GGUF KV / `config.json` / Ollama `/api/show`), empirical `TraceStore` auto-aliases, `llama-server` & `mlx-lm` management, `hf_xet` + HTTP model pulls, Agent Chat with `bwrap`/Seatbelt sandboxed tools, AES-GCM vault & Ed25519 signing |
| **Beta / Experimental** | Multi-node Swarm orchestration, Strata Sparse MoE streaming, Media Studio (`sd-server` / ComfyUI / Jeveration 1-pass), MCP/Skills auto-discovery (`suggest_mcp` / `suggest_skill`), cross-OS tray & live theme icon sync |

<a id="benchmarks"></a>

### Historical Cluster Benchmarks (`v0.38.0` Baseline)

> *Historical baseline measured on `v0.38.0` prior to `v0.39`–`v0.46` GPU admission control, circuit breakers, and empirical auto-alias updates. Fresh `v0.46+` cluster benchmarks are tracked in [Benchmarks](docs/wiki/Benchmarks.md).*

Measured empirically on a live 2-node cluster (**RTX 4090 24 GB** running 27B `Q4_K_M` + **Apple M4 12 GB** running 9B `Q4_K_M` via `llama-server`):

| Benchmark | Measured Result |
| :--- | :--- |
| **Same-GPU Concurrency (RTX 4090, 27B)** | **1 stream:** 39.27 tok/s (191.1 ms TTFT) → **2 streams:** 72.34 tok/s (1.84x) → **4 streams:** **125.22 tok/s** (**3.19x**, 331.9 ms avg TTFT) |
| **Unified Memory (Apple M4 12 GB, 9B)** | **1 stream:** 15.28 tok/s → **2 streams:** **21.28 tok/s** (1.39x) |
| **Gaming-Mode Auto-Yield & Recovery** | **28.3 ms** yield → seamless spillover to standby node (435.0 ms TTFT) → **18.3 ms** recovery (70.0 ms warm TTFT) |
| **Tool-Calling & JSON Eval (`/api/bench/run`)** | **100% pass** on both 27B (RTX 4090) and 9B (Apple M4) |

Full methodology, multi-node split tables, and reproduction commands: **[Live Benchmarks](docs/wiki/Benchmarks.md)**.

---

<a id="screenshots"></a>

## Screenshots

<p align="center">
  <a href="docs/assets/screenshots/chat-preview.png">
    <img src="docs/assets/screenshots/chat-preview.png" alt="Splitch Agent Chat IDE (Multi-Pane Split, Role Presets, Plan Mode)" width="100%" />
  </a>
  <br />
  <strong>Agent Chat IDE &amp; Multi-Pane Split</strong> — <sub>Independent Split/Tile panes with Role presets, same-GPU slot admission, `@` mentions, `/` skills, Plan/Approve gate &amp; live inspector · <em>click for full resolution</em></sub>
</p>

<details>
<summary><strong>Screenshots Gallery (10 Views)</strong> — Overview, Media Studio, Models &amp; Aliases, Workspace &amp; Git, MCP, Skills &amp; Settings</summary>

<br />

<table>
  <tr>
    <td width="50%" valign="top">
      <a href="docs/assets/screenshots/overview.webp">
        <img src="docs/assets/screenshots/overview.webp" alt="Cluster Overview" width="100%" loading="lazy" />
      </a>
      <br />
      <strong>Cluster Overview</strong> — <sub>Multi-GPU &amp; Apple Silicon MLX telemetry, Gaming Auto-Yield &amp; explainable live traces</sub>
    </td>
    <td width="50%" valign="top">
      <a href="docs/assets/screenshots/media-studio.png">
        <img src="docs/assets/screenshots/media-studio.png" alt="Media Studio" width="100%" loading="lazy" />
      </a>
      <br />
      <strong>Media Studio</strong> — <sub>Managed <code>sd-server</code> &amp; ComfyUI with auto-LLM VRAM eviction</sub>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <a href="docs/assets/screenshots/models.png">
        <img src="docs/assets/screenshots/models.png" alt="Models & Aliases" width="100%" loading="lazy" />
      </a>
      <br />
      <strong>Models &amp; Aliases</strong> — <sub>Hugging Face GGUF &amp; MLX pulls, hardware-fit checks &amp; aliases</sub>
    </td>
    <td width="50%" valign="top">
      <a href="docs/assets/screenshots/workspace-git.png">
        <img src="docs/assets/screenshots/workspace-git.png" alt="Workspace File Tree, Source Control Git Graph & Artifact Approval" width="100%" loading="lazy" />
      </a>
      <br />
      <strong>Workspace &amp; Git Review</strong> — <sub>IDE file tree, live diff staging &amp; AI commit generator</sub>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <a href="docs/assets/screenshots/mcp-servers.png">
        <img src="docs/assets/screenshots/mcp-servers.png" alt="MCP Servers" width="100%" loading="lazy" />
      </a>
      <br />
      <strong>MCP Servers</strong> — <sub>Local-first MCP registry, encrypted env vault &amp; node sync</sub>
    </td>
    <td width="50%" valign="top">
      <a href="docs/assets/screenshots/skills.png">
        <img src="docs/assets/screenshots/skills.png" alt="Skills Library" width="100%" loading="lazy" />
      </a>
      <br />
      <strong>Skills Library</strong> — <sub><code>skills.sh</code> discovery, GitHub <code>SKILL.md</code> import &amp; per-chat toggles</sub>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <a href="docs/assets/screenshots/settings.png">
        <img src="docs/assets/screenshots/settings.png" alt="Settings & Client Setup" width="100%" loading="lazy" />
      </a>
      <br />
      <strong>Settings &amp; Client Setup</strong> — <sub>One-click configs for OpenAI &amp; Anthropic-compatible clients &amp; live protocol probes</sub>
    </td>
    <td width="50%" valign="top">
      <a href="docs/assets/screenshots/settings-agent.png">
        <img src="docs/assets/screenshots/settings-agent.png" alt="Agent & Chat Settings (Long-Term Memory & Shell Guard)" width="100%" loading="lazy" />
      </a>
      <br />
      <strong>Agent &amp; Chat Settings</strong> — <sub>Web search (Open Web / Tavily / Brave), context compaction &amp; max-round guardrails</sub>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <a href="docs/assets/screenshots/settings-routing.png">
        <img src="docs/assets/screenshots/settings-routing.png" alt="Routing & GPU Yield Guards" width="100%" loading="lazy" />
      </a>
      <br />
      <strong>Routing &amp; GPU Yield Guards</strong> — <sub>Auto-heavy thresholds, Gaming-Mode VRAM limits &amp; fallback rules</sub>
    </td>
    <td width="50%" valign="top">
      <a href="docs/assets/screenshots/appearance.png">
        <img src="docs/assets/screenshots/appearance.png" alt="Appearance & Theme Settings" width="100%" loading="lazy" />
      </a>
      <br />
      <strong>Appearance &amp; Theme</strong> — <sub>System/Dark/Light, 4 surface presets &amp; live favicon/tray accent sync</sub>
    </td>
  </tr>
</table>

</details>

---

<a id="quickstart"></a>

## Quickstart

### Single Machine (Localhost)

> **Prerequisites — Zero Manual Setup Required:** You do **not** need Git, Python, Node.js, Visual C++ Redistributable, or a local inference engine preinstalled. Splitch's installers automatically detect and install every missing prerequisite (`Git`, `VC++ 2015–2022 Redistributable`, SHA-256-verified `uv` & `Node.js 22`, isolated `Python 3.12`, and a hardware-matched `llama.cpp` binary), and cleanly track what they installed for 3-tier uninstallation (keep models + data, keep models only, or purge everything).

```bash
# macOS & Linux (quick install from main)
curl -fsSL https://raw.githubusercontent.com/RaveAgainstTheMachine/splitch/main/install.sh | sh

# Inspect-first & pinned release tag (recommended for production/shared hosts)
curl -fsSLO https://raw.githubusercontent.com/RaveAgainstTheMachine/splitch/v0.56.0/install.sh
less install.sh
SPLITCH_REF=v0.56.0 sh install.sh

# Windows (PowerShell — works on fresh Windows 11 with zero prerequisites)
irm https://raw.githubusercontent.com/RaveAgainstTheMachine/splitch/v0.56.0/install.ps1 | iex
```

**Windows GUI Installer (`.exe`):** Prefer a native Windows wizard? Download **`Splitch-Setup-vX.Y.Z-win-x64.exe`** (or the portable `splitch-vX.Y.Z-win-x64.zip`) from [GitHub Releases](https://github.com/RaveAgainstTheMachine/splitch/releases/latest) — it bundles Python + the pre-built dashboard, checks VC++ Redistributable, installs `llama.cpp`, registers `splitch` on `PATH`, and adds a 3-tier uninstaller in **Windows Settings → Installed Apps**.

> **Supply-chain note:** Set `SPLITCH_REQUIRE_SIGNED_UPDATES=1` to require `git verify-commit` signature verification before `splitch update` fast-forwards any node.

Start the local router + agent + dashboard on `http://127.0.0.1:8080` (auto-mints an ephemeral Ed25519 keypair for local router ↔ agent signing):

```bash
splitch up
# Optional: opt in to workspace-sandboxed agent tools
splitch up --enable-tools --workspace ~/projects
```

### Multi-Node LAN / Tailscale Cluster

Non-loopback binds (`0.0.0.0`) require authentication by default:

```bash
# 1. On the router host — generate salted API key hash + Ed25519 agent signing keys
export SPLITCH_API_KEY_HASH="$(splitch secret hash)"
splitch secret init-agent-keys
splitch router --host 0.0.0.0 --port 8080

# 2. On each GPU / compute node — configure ONLY the router's public key (zero shared secrets)
export SPLITCH_ROUTER_PUBLIC_KEY="ed25519:<printed-by-init-agent-keys>"
splitch agent --host 0.0.0.0 --id gpu-rig --role gpu --yield-on-gaming --join http://<ROUTER_IP>:8080
```

> Pass `--allow-unauthenticated` (or `SPLITCH_ALLOW_UNAUTH_LAN=1`) only if you intentionally run an open router on an isolated private LAN. See [Installation & Deployment](docs/wiki/Installation-and-Deployment.md) for Docker Compose, `systemd`, `launchd`, and SSH push provisioning.

### Connect Any Client

```bash
# OpenAI Chat / SDK (base_url="http://127.0.0.1:8080/v1")
curl http://127.0.0.1:8080/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"auto","messages":[{"role":"user","content":"Hello Splitch"}]}'

# Claude Code (native Anthropic /v1/messages)
ANTHROPIC_BASE_URL="http://127.0.0.1:8080" ANTHROPIC_AUTH_TOKEN="splitch-local" ANTHROPIC_MODEL="heavy" claude

# Benchmark models & nodes (or open Settings -> Benchmarks in the UI)
splitch bench --model auto,heavy
```

See [Clients & Integrations](docs/wiki/Clients-and-Integrations.md) for Hermes, Codex CLI, OpenCode, Aider, Goose, Zed, Cline, Continue, and Python/JS SDKs.

---

<a id="security"></a>

## Security Model

- **Loopback by Default & Auth-Enforced LAN Binds:** `splitch up`, `splitch router`, and `splitch agent` bind `127.0.0.1` by default and refuse non-loopback binds without `SPLITCH_API_KEY_HASH`/`SPLITCH_API_KEY` (router) or `SPLITCH_ROUTER_PUBLIC_KEY`/`SPLITCH_AGENT_TOKEN` (agent), unless `--allow-unauthenticated` is explicitly passed.
- **Salted Hashing, Independent Sessions & Encrypted Vault:** Admin API keys verify against salted `scrypt` (`SPLITCH_API_KEY_HASH`), join tokens are stored hashed in RAM, session cookies (`HttpOnly`, `SameSite=Strict`, CSRF `Origin`-checked) sign with an independent `0600` secret, and UI-entered MCP/search secrets are encrypted at rest with AES-256-GCM (`data/secrets.enc`) and masked (`••••••••`) in API responses. Config/env values support `env:`, `file:` (with `0600` permission checks), and `vault:` indirection.
- **Asymmetric Ed25519 Agent & Tool Approvals:** The router signs requests (bound to HTTP method + path + 60s window) and HITL tool approvals with its `0600` Ed25519 private key; worker agents hold only the public key.
- **Opt-In Workspace Tools & Fail-Closed OS Command Sandbox:** Workspace tools are **OFF by default**. File tools enforce `Path.is_relative_to` confinement. `run_command` executes in an isolated process group (64 KB RAM cap, 20 s timeout) with **`SPLITCH_CMD_SANDBOX=required`** by default: Linux **Bubblewrap (`bwrap`)** (read-only `/`, masked `$HOME`/secrets/vault, writable workspace bind, `--unshare-net`) or macOS **Seatbelt (`sandbox-exec`)** (workspace-only writes, denied reads on `~/.ssh`/`Keychains`/Splitch data, denied outbound net). The HITL approval card displays the active sandbox status (`bwrap`/`seatbelt` vs `UNSANDBOXED HOST SHELL`) before you click Allow. If no OS sandbox is available (e.g., restricted containers or Windows), `run_command` fails closed unless you explicitly opt out (`SPLITCH_CMD_SANDBOX=none` or `auto`).
- **Pinned-Hash Installers & Hardened Archive Extraction:** [install.sh](install.sh) and [install.ps1](install.ps1) verify pinned `uv` (`0.13.5`) and Node.js (`22.14.0`) archives against SHA-256 digests hardcoded directly inside the scripts (no piped remote installer scripts). Managed engine and Strata archive extraction shares [backend/shared/archive.py](backend/shared/archive.py) (`safe_extract_archive`), rejecting path traversal, escaping symlinks/hardlinks, special files, and zip bombs above `16 GiB` during streaming decompression.
- **Native HTTPS & Reverse Proxies:** Supports `splitch tls init` (ECDSA SAN self-signed), Let's Encrypt, trusted-proxy-gated `X-Forwarded-*`, DNS-resolved SSRF checks on node registration, and ready-to-use configs in [infra/proxies/](infra/proxies/).

Full environment variable reference and hardening guide: [Security & Troubleshooting](docs/wiki/Security-and-Troubleshooting.md).

---

## Documentation Wiki

| Guide | Topics Covered |
| --- | --- |
| [Home](docs/wiki/Home.md) | Architecture, CLI cheat sheet, hardware matrix & feature overview |
| [Installation & Deployment](docs/wiki/Installation-and-Deployment.md) | Installer, `splitch update` / `rollback`, multi-node LAN/Tailscale, Docker, `systemd`, `launchd` |
| [CLI, Installer & Updater](docs/wiki/CLI-and-Updater-Reference.md) | `up`, `router`, `agent`, `secret`, `tls`, `bench`, `doctor`, `engine`, `update`, `rollback` |
| [Configuration & Routing](docs/wiki/Configuration-and-Routing.md) | `splitch.toml`, routing policy precedence, Gaming Mode & VRAM guards |
| [Agent Chat Guide](docs/wiki/Agent-Chat-Guide.md) | Context Ring, Auto-Compact, artifact split pane, tools/HITL, Trash & scopes |
| [Models, MCP & Skills](docs/wiki/Models-MCP-and-Skills.md) | HF GGUF pulls, aliases, MCP vault/registry/builder, Skills sync |
| [Clients & Integrations](docs/wiki/Clients-and-Integrations.md) | 18 CLI agents, editors, Web UIs & SDKs |
| [HTTPS & Reverse Proxies](docs/wiki/HTTPS-and-Reverse-Proxies.md) | Native TLS + Nginx, NPM, Caddy, Apache, HAProxy, Traefik |
| [API Reference](docs/wiki/API-Reference.md) | OpenAI, Responses, Anthropic, Media, Control Plane, Chat, SSE & WebSocket APIs |
| [Security & Troubleshooting](docs/wiki/Security-and-Troubleshooting.md) | Threat model, env vars, sandboxing & diagnostics |

---

## Development & Contributing

```bash
./scripts/preflight.sh   # leak scan, SemVer parity, shell syntax, ruff, tsc/vite build & pytest (incl. Chromium E2E)
```

See [CONTRIBUTING.md](CONTRIBUTING.md) and [CHANGELOG.md](CHANGELOG.md).

## Windows Release & Verification Policy

- **Build provenance:** Windows GUI setup installers (`Splitch-Setup-vX.Y.Z-win-x64.exe`) and standalone portable bundles (`splitch-vX.Y.Z-win-x64.zip`) are built exclusively from this public repository via automated GitHub Actions workflows (`.github/workflows/release-windows.yml`) on tagged releases.
- **Current signing status:** Release binaries are currently **unsigned** (verify downloads against the accompanying `SHA256SUMS-win-x64.txt`). On Windows 11 with **Smart App Control** enabled, `install.ps1` uses Authenticode-signed `python.exe -m backend.cli` and guides users to signed Ollama or WSL2 rather than unsigned executables.
- **Governance & Privacy:** Maintainer accounts enforce multi-factor authentication (MFA), all PRs require passing CI before merge, and Splitch sends zero telemetry or analytics to external servers.

## Acknowledgments

- **𝔍𝔞𝔠𝔨𝔞𝔩𝔬𝔭𝔢 𝔐𝔬𝔬𝔫 (Jackalope Moon)** — UI/UX architecture and 3-column IDE layout improvements.
- Upstream open-source projects: [`llama.cpp`](https://github.com/ggml-org/llama.cpp), [`Strata`](https://github.com/Niko1221/Strata), [`mlx-lm`](https://github.com/ml-explore/mlx-lm), [`stable-diffusion.cpp`](https://github.com/leejet/stable-diffusion.cpp), [`ComfyUI`](https://github.com/comfyanonymous/ComfyUI), [`Ollama`](https://github.com/ollama/ollama), [`Graphify`](https://pypi.org/project/graphifyy/), [`MCP`](https://modelcontextprotocol.io/), [`skills.sh`](https://skills.sh/), [`Unsloth`](https://github.com/unslothai/unsloth), [`Hugging Face`](https://huggingface.co/), [`uv`](https://github.com/astral-sh/uv), [`FastAPI`](https://fastapi.tiangolo.com/), [`React`](https://react.dev/), and [`Vite`](https://vite.dev/).

## License

[MIT](LICENSE)
