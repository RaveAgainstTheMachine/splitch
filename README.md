<h1 align="center">
  <img src="docs/assets/splitch-banner.svg" alt="Splitch" width="284" height="72" />
</h1>

<p align="center">
  Splitch routes local AI requests across your home machines (NVIDIA, AMD, Apple Silicon, CPU) with automatic GPU yielding when you launch a game and KV-cache save/restore for long chats.<br />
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
  <a href="#benchmarks">Benchmarks</a> •
  <a href="#screenshots">Screenshots</a> •
  <a href="#security">Security</a> •
  <a href="docs/wiki/Home.md">Wiki</a>
</p>

---

## Why Splitch

- **Game on your AI box without killing your chat:** Live GPU telemetry detects 3D workloads, unloads models if needed, and routes new requests (and pre-first-chunk errors) to your standby node.
- **One endpoint for everything:** Serves OpenAI (`/v1/chat/completions`, `/v1/responses`, `/v1/embeddings`), Anthropic (`/v1/messages`), FIM (`/infill`), and image/video endpoints over `llama-server`, Apple Silicon `mlx-lm`, Strata, Ollama, LM Studio, vLLM, `sd-server`, and ComfyUI.
- **Built-in IDE & cluster UI:** Includes a 3-column Agent Chat with workspace file tree, Git review, MCP/Skills management, HF GGUF/MLX pulls with hardware-fit checks, and one-click cluster updates/rollbacks.

---

<a id="status"></a>

## What Works Today

Full OS × GPU × Engine compatibility table: [Support Matrix](docs/wiki/Support-Matrix.md).

| Maturity | Capabilities |
| :--- | :--- |
| **Core** | OpenAI & Anthropic APIs, Gaming-Mode GPU auto-yield & failover, auto-aliases with recency + non-abliterated tie-breaking, concurrent `llama-server` + Apple Silicon `mlx-lm` sidecar, HF Xet/HTTP downloads, Router-as-Cluster-CA HTTPS, sandboxed Agent Chat tools, AES-GCM secret vault |
| **Beta / Experimental** | Multi-node Swarm orchestration, Strata Sparse MoE sidecar, Media Studio (`sd-server` / ComfyUI / Jeveration), MCP/Skills auto-discovery, cross-OS tray icon & live accent sync |

---

<a id="benchmarks"></a>

## Benchmarks (`v0.63.0`)

Measured live on a 2-node cluster (**RTX 4090 24 GB** running `Qwen3.8-27B-UD-Q4_K_XL` + **Apple M4 12 GB** running 9B `Q4_K_M`, `llama.cpp b13547`, CA-verified HTTPS):

| Metric | Measured Result |
| :--- | :--- |
| **`heavy` (RTX 4090, 27B)** | **49.13 tok/s** avg, **778.5 ms** avg TTFT, Tool & JSON eval **PASS** |
| **Gaming-Mode Yield / Recover** | **40.4 ms** yield → Node B (**327.6 ms** TTFT) / **27.9 ms** recover |
| **Cold Prefill (RTX 4090, 27B)** | **4.87 s** at 8k tok / **16.36 s** at 32k tok *(enable `--slot-save-path` for disk KV restore)* |
| **Same-GPU Scaling (`v0.38.0` baseline)** | 1 stream: 39.27 tok/s → 2 streams: 72.34 tok/s (1.84x) → **4 streams: 125.22 tok/s (3.19x)** |

Methodology, raw tables, and reproduction scripts: [Benchmarks](docs/wiki/Benchmarks.md).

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
curl -fsSLO https://raw.githubusercontent.com/RaveAgainstTheMachine/splitch/v0.64.0/install.sh
SPLITCH_REF=v0.64.0 sh install.sh

# Windows (PowerShell — works on fresh Windows 11)
irm https://raw.githubusercontent.com/RaveAgainstTheMachine/splitch/v0.64.0/install.ps1 | iex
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
- **Secrets & sessions:** Admin keys use salted `scrypt`, MCP/search keys are AES-256-GCM encrypted at rest, and sessions use `HttpOnly`, `SameSite=Strict`, CSRF-guarded cookies.
- **Sandboxed tools:** Workspace tools are opt-in and fail closed behind Linux `bwrap` or macOS `seatbelt` (`SPLITCH_CMD_SANDBOX=required`).
- **Supply chain & privacy:** Pinned SHA-256 digests in installers, traversal-safe archive extraction, zero telemetry. Details: [Security & Troubleshooting](docs/wiki/Security-and-Troubleshooting.md).

---

## Docs & Contributing

Start at the [Wiki Home](docs/wiki/Home.md) ([API Reference](docs/wiki/API-Reference.md), [CLI & Updater](docs/wiki/CLI-and-Updater-Reference.md), [Configuration](docs/wiki/Configuration-and-Routing.md), [Support Matrix](docs/wiki/Support-Matrix.md)).

```bash
./scripts/preflight.sh   # leak scan, SemVer parity, ruff, Vitest, tsc/vite build, pytest
```

Questions or ideas: [GitHub Discussions](https://github.com/RaveAgainstTheMachine/splitch/discussions) · [Contributing](CONTRIBUTING.md) · [Changelog](CHANGELOG.md) · [MIT License](LICENSE)
