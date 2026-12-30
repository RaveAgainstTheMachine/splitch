# Splitch Wiki

Welcome to the **Splitch** documentation hub. Splitch is a hardware-aware multi-node local AI router, Gaming-Mode GPU yielder, and unified Model / MCP / Skills / Agent Chat control plane.

> **GitHub Wiki Tip:** Every page in `docs/wiki/` (including `_Sidebar.md`) follows standard GitHub Wiki naming so this folder can be browsed directly in the repository **or** pushed straight to a GitHub Wiki repository.

---

## Documentation Map

1. **[Installation & Deployment](Installation-and-Deployment.md)** — 1-command installer (`install.sh` / `install.ps1` with upfront consent gate & transactional rollback), self-updater, multi-node LAN & Tailscale clusters, inference engines (`llama-server`, Ollama, LM Studio, vLLM), Docker Compose, `systemd`, macOS `launchd`, and Windows Task Scheduler.
2. **[CLI, Installer & Updater](CLI-and-Updater-Reference.md)** — Complete flag-by-flag reference for `splitch up|router|agent|init|doctor|engine|desktop|tls|secret|update|version`, `install.sh`, and `install.ps1`.
3. **[Configuration & Routing](Configuration-and-Routing.md)** — Complete `splitch.toml` specification, environment variables, routing policy decision tree, Gaming-Mode automatic VRAM preemption, and manual overrides.
4. **[Agent Chat Guide](Agent-Chat-Guide.md)** — Full walkthrough of Agent Chat: pre-prompt settings, Workspace Folder Browser, HITL tool approvals, Harness Resilience (multi-pass `edit_file`, tool-arg JSON repair, parallel read fan-out, ephemeral Git Undo Turn, Walkthroughs), Scheduled & Repeating Tasks, Web Search toggle, Context Progress Ring, Non-Destructive Auto-Compact & Manual Compact, Inline Sandboxed HTML/JS/SVG Previews, Pinned Chats, Multi-Select Bulk Delete, Trash Bin recovery, and Themes.
5. **[Models, MCP & Skills](Models-MCP-and-Skills.md)** — Hugging Face GGUF search with per-node VRAM/RAM fit badges, direct streaming pulls, hot-reloadable aliases, Official MCP Registry & npm search, Paste JSON import, Guided Python MCP Builder, OpenCode/Zed client sync, and `SKILL.md` management.
6. **[Clients & Integrations](Clients-and-Integrations.md)** — Ready-to-use configs and compatibility matrix for Hermes Agent, Claude Code (`/v1/messages`), Codex CLI (`/v1/responses`), OpenCode, Aider, Goose, OpenHands, Zed, Cline, Roo Code, Continue, Cursor, Open WebUI, LiteLLM, Python/Node/Anthropic SDKs, LangChain, and `curl`.
7. **[HTTPS & Reverse Proxies](HTTPS-and-Reverse-Proxies.md)** — Native HTTPS with and without Let's Encrypt (`splitch tls init`, `splitch tls letsencrypt`, custom CA/`mkcert`) plus production configs for Nginx, Nginx Proxy Manager, Caddy, Apache, HAProxy, Traefik, and Tailscale Serve.
8. **[API Reference](API-Reference.md)** — Complete OpenAI `/v1`, Responses `/v1/responses`, Anthropic `/v1/messages`, FIM `/infill`, Media `/v1/images` & `/v1/videos`, Control Plane, System Doctor/Update, Chat/SSE, Models, MCP, Skills, WebSocket, and Node Agent REST reference.
9. **[Live Benchmarks](Benchmarks.md)** — Empirical `v0.89.0` multi-node benchmarks: direct raw-engine vs Splitch overhead (`-1.14%`), KV-prefix resume (`13.2×`–`22.7×`), Gaming-Mode auto-yield/recovery (`23.6 ms`), concurrency, and tool/JSON evals.
10. **[Security & Troubleshooting](Security-and-Troubleshooting.md)** — Sandboxing guarantees, optional Bearer token auth, rate limiting, strict CSP/HSTS, SSRF & iframe isolation, `splitch doctor` diagnostics, and practical fixes for common setup issues.

---

## Quick CLI Cheat Sheet

| Command | What It Does |
| --- | --- |
| `splitch up` | Auto-detect local engine and start agent + router + UI on `:8080` |
| `splitch doctor --check-updates` | Audit Python, `uv`, Node.js, GPU telemetry, LLM & media engines (`--fix --with-media` auto-remediates) |
| `splitch engine install \| update` | Install or atomically update hardware-matched `llama.cpp`, `strata`, `mlx-lm`, `sd.cpp`, or `ollama` |
| `splitch desktop set-api-key` | Store router `SPLITCH_API_KEY` in encrypted `SecretVault` for tray & desktop icon sync |
| `splitch update --with-engine` | Pull latest Splitch commits, sync Python/UI deps, update managed LLM & media engines, and restart active OS services |
| `splitch update --check` | Check upstream update status without modifying files |
| `splitch init` | Generate a starter `splitch.toml` for this machine |
| `splitch router` | Run the router & dashboard server (`:8080`) |
| `splitch agent --join <url>` | Run a node agent (`:8090`) and register with an existing router |
| `splitch version` | Print installed Splitch version |

---

## System Architecture

```mermaid
flowchart TB
    subgraph Consumers["Consumers"]
        Browser["Splitch Web UI (:8080)"]
        IDE["Hermes / Claude Code / Codex / OpenCode / Zed / Aider"]
        SDK["OpenAI & Anthropic SDKs / LangChain / curl"]
    end

    subgraph Router["splitch-router (:8080)"]
        Auth["Auto-Generated API Key + Cookie / Bearer / X-API-Key Auth"]
        Gateway["/v1/chat/completions • /v1/responses • /v1/messages • /v1/embeddings • /v1/images • /v1/videos • /infill"]
        Policy["Policy Engine<br/>(GPU Auto-Yield + VRAM Eviction • Aliases • Auto)"]
        Chat["Agent Chat Engine<br/>(SQLite WAL • Compaction • Web Search • HITL • Global/Project Scopes)"]
        Media["Unified Media Studio<br/>(sd-server • ComfyUI • Auto-VRAM Eviction • Gallery)"]
        Control["Models / MCP (Local-First) / Skills Control Plane"]
        Poller["Async Telemetry Poller + /ws/status"]
    end

    subgraph Nodes["Compute Nodes (1..N)"]
        direction LR
        N1["GPU Node<br/>splitch-agent (:8090) + LLM (:8081) + Media (:8082/:8188)<br/>NVIDIA CUDA / AMD ROCm • Auto-Yield + VRAM Eviction"]
        N2["Always-On Node<br/>splitch-agent (:8090) + Engine (:8081)<br/>Apple Silicon / Mini-PC / Server"]
    end

    Consumers --> Auth
    Auth --> Gateway & Chat & Media & Control
    Gateway --> Policy
    Chat --> Policy & Media
    Media --> Poller
    Policy --> Poller
    Poller <-->|"Metrics & Health (Bearer token optional)"| Nodes
    Gateway -->|"Stream /v1 Inference"| Nodes
    Chat -->|"Sandboxed Tools (Opt-in)"| Nodes
    Control -->|"GGUF/Checkpoint Pulls, Engine Setup, Sync"| Nodes
```

### Plane Responsibility Boundaries

| Plane | Authoritative Modules | Primary Responsibilities |
| --- | --- | --- |
| **Cluster Control Plane** | `backend/router/app.py`, `backend/router/policy.py`, `backend/router/gpu_lease.py`, `backend/router/provision_api.py`, `backend/router/trace_store.py`, `backend/router/metrics.py` | Node registry, health/telemetry polling, `GpuSlotLease` VRAM admission control, circuit breakers, gaming-mode yield, SQLite WAL trace/event durability, Prometheus `/metrics`, cluster updates/rollback |
| **Inference Data Plane** | `backend/router/proxy.py`, `backend/router/anthropic_api.py`, `backend/router/media_api.py`, `backend/agent/main.py` | OpenAI `/v1/*`, Anthropic `/v1/messages`, `/infill`, `/v1/images`, `/v1/videos` streaming/failover, upstream adapter translation, node GPU/process telemetry |
| **Agent Execution Plane** | `backend/router/chat_api.py`, `backend/router/chat_context.py`, `backend/router/schedule_runner.py`, `backend/router/swarm.py`, `backend/agent/tools.py`, `backend/agent/win_sandbox.py`, `backend/router/mcp_api.py`, `backend/router/skills_api.py` | Multi-turn Agent Chat, SQLite WAL persistence, Harness Resilience (multi-pass edits, parallel read fan-out, output decay, Git Undo Turn, Walkthroughs), Scheduled Tasks, context compaction & LTM, HITL tool approvals, sandboxed workspace tools, multi-agent Swarm, MCP/Skills orchestration |
| **User Interface** | `dashboard/src/App.tsx`, `dashboard/src/components/*`, `backend/desktop/tray.py` | 3-column Agent Chat IDE, Schedules, Media Studio, Overview & Explainable Scheduling Traces, Models/MCP/Skills management, Universal Engine Backend Switcher, OS tray & desktop integration |

---

## Hardware & Backend Support Matrix

| Hardware / OS | Telemetry Source | Gaming-Mode Auto-Yield | Supported Engines |
| --- | --- | --- | --- |
| **Linux + NVIDIA GPU** | `nvidia-smi` + `nvidia-smi pmon` (per-PID LLM vs non-LLM VRAM) | Automatic (`non_llm_vram_mb`) + Manual | `llama-server`, **Strata (Sparse MoE)**, Ollama, vLLM, LM Studio, OpenAI-compatible |
| **Linux + AMD GPU** *(untested inference — see [Support Matrix](Support-Matrix.md))* | `rocm-smi` / `amd-smi` (VRAM, GPU util, temperature) | Automatic (util/VRAM) + Manual | `llama-server`, **Strata (Sparse MoE)**, Ollama, vLLM, OpenAI-compatible |
| **macOS Apple Silicon** *(hand-tested)* | `sysctl` + `vm_stat` + unified GPU cap (`max_recommended_working_set`) | Manual (typically `yield_on_gaming = false`) | `llama-server`, **Managed `mlx-lm`**, **Strata (Sparse MoE)**, Ollama, LM Studio |
| **Windows 11** *(Intel iGPU/CPU hand-tested; NVIDIA CUDA CI-tested — see [Support Matrix](Support-Matrix.md))* | `nvidia-smi` + Win32 `pdh.dll` (live GPU util & dedicated/shared VRAM) + `CurrentControlSet` CIM + `psutil` | Automatic (NVIDIA + PDH) + Manual | `llama-server` (managed runtime config + VRAM auto-fit), **Strata (Sparse MoE)**, `sd-server`, Ollama, LM Studio |
| **CPU-Only / Mini-PC / VM** | `psutil` (CPU %, RAM, disk storage) | Manual (`role = "cpu"`) | `llama-server`, Ollama, any `/v1` backend |

---

## Core Design Philosophy

1. **Zero external infrastructure:** One Python process (`splitch-router`) and one tiny agent per node (`splitch-agent`). State lives in SQLite WAL and plain JSON/TOML files under `~/.local/share/splitch`.
2. **Hardware reality over static config:** Routing decisions inspect live VRAM, active non-LLM GPU processes, mounted model storage, and in-flight requests every few seconds.
3. **Non-destructive by default:** Deleting chats moves them to a recoverable Trash bin; compacting context summarizes older turns for the LLM without deleting a single message from your thread; syncing IDE configs merges into existing JSON without clobbering unrelated settings.
4. **Opt-in trust boundaries:** Workspace tools are disabled until explicitly turned on per node, mutating tools require inline approval, and HTML/JS previews run inside a strictly isolated opaque-origin sandbox.

---

## Acknowledgments & Upstream Credits

- **𝔍𝔞𝔠𝔨𝔞𝔩𝔬𝔭𝔢 𝔐𝔬𝔬𝔫 (Jackalope Moon)** — UI/UX architecture and 3-column IDE layout improvements.

Splitch also thanks the maintainers and contributors of the open-source projects it integrates with:

- **[`ggml-org/llama.cpp`](https://github.com/ggml-org/llama.cpp)** — GGUF inference engine and prebuilt binary releases.
- **[`leejet/stable-diffusion.cpp`](https://github.com/leejet/stable-diffusion.cpp)** — lightweight C/C++ GGUF/safetensors image & video diffusion engine (`sd-server`) managed by `splitch engine install sd.cpp` and Media Studio.
- **[`ComfyUI`](https://github.com/comfyanonymous/ComfyUI)** — optional node-graph local image & video backend (`:8188`) auto-detected by `splitch-agent`.
- **[`Ollama`](https://github.com/ollama/ollama)** — local LLM runtime backend.
- **[`Graphify` (`graphifyy`)](https://pypi.org/project/graphifyy/)** — local tree-sitter AST knowledge graph MCP server.
- **[`Model Context Protocol (MCP)`](https://modelcontextprotocol.io/)** & **[`Official MCP Registry`](https://registry.modelcontextprotocol.io/)** — open tool protocol and registry catalogs.
- **[`skills.sh` / `agentskills.io`](https://skills.sh/)** — open `SKILL.md` agent skills ecosystem.
- **[`Unsloth`](https://github.com/unslothai/unsloth)** & **[`Hugging Face`](https://huggingface.co/)** — GGUF quantizations, model discovery, and installer ergonomics.
- **[`Astral uv`](https://github.com/astral-sh/uv)**, **[`FastAPI`](https://fastapi.tiangolo.com/)**, **[`Pydantic`](https://docs.pydantic.dev/)**, **[`React`](https://react.dev/)**, **[`Vite`](https://vite.dev/)**, and **[`Lucide`](https://lucide.dev/)**.
