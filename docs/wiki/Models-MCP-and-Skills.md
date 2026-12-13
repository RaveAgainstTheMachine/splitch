# Models, MCP & Skills Control Plane

Beyond routing and Agent Chat, Splitch provides a unified management plane across every machine in your cluster for GGUF models, routing aliases, MCP servers, and reusable `SKILL.md` agent skills.

---

## 1. Models & Logical Aliases

![Splitch Models and Aliases](../assets/screenshots/models.png)

### 1. Pick a Format (`GGUF`, `MLX`, or `Strata Sparse MoE`)
1. Pick a **Format** (`GGUF (Universal Quantized)`, `MLX (Apple Silicon)`, or `Strata (Sparse MoE)` — auto-selects `MLX` when targeting an `mlx-lm` node), **Target Node** (and specific **GPU** on multi-GPU nodes, or `All GPUs`) in the **Models & Aliases** tab.
2. Toggle **`Only show models that fit (≤ XX.X GB)`** (`<input type="checkbox" switch>`) to filter both search result repositories and expanded GGUF files to those that fit within the selected GPU or node memory budget.
3. Search Hugging Face (e.g., `Qwen3-Coder`, `Llama-3.3`, `Gemma-3`) — results render as **full-width horizontal slices** displaying parameter count, estimated minimum GGUF size, fit badge, context length, capabilities, downloads, likes, and recency.
4. Click any repository slice to expand an inline drawer showing the cleaned **Hugging Face Model Description** (`README.md` excerpt + `Base`, `Arch`, `Context`, `Params` metadata pills) above **full-width horizontal GGUF quantization slices** with single-GPU vs `Multi-GPU` fit badges.
5. Click **Pull → `<node>`** for immediate `Starting…` / `Downloading XX%` feedback. Active downloads track inside the **pinned floating Downloads Dock** at the bottom-right of the viewport (stays visible regardless of search result length), with live GB/%, `Clear done`, and a 1-click **Load on `<node>`** button once ready.

### On-Disk Inventory, Metadata Probing & Manage Mode
- **Unified Multi-Node Inventory:** **Node Models** aggregates models across all online nodes (with **All Nodes** / per-node filter pills), merging managed storage (`--models-dir` / `-ModelsDir`), Hugging Face caches (`HF_HUB_CACHE`, `HF_HOME`, `XDG_CACHE_HOME`), and live engine indexes (`llama-server`, `Ollama`, `MLX`, `Strata`, `vLLM` / OpenAI-compatible).
- **Metadata-First Classification:** `splitch-agent` inspects GGUF v2/v3 binary KV headers, `config.json`, `model_index.json`, and Ollama `/api/show` capabilities to badge `vision`, `coder`, `reasoning`, `moe`, `embed`, `image-gen`, `video-gen`, `audio`, and `uncen`. Non-runnable sidecars (`mmproj`, `t5`, `clip`, `vae`, `imatrix`) are marked `Component` and excluded from LLM routing.
- **Clean Default + Cog Manage Mode:** By default, **Node Models** shows only status and 1-click **Load / Unload**. Click the header **Manage** cog button to reveal multi-select checkboxes, **Delete Selected** bulk delete, per-row **Delete**, and **Aliases** pinning.
- When a `.gguf` finishes downloading or is deleted on a `llama-server --models-dir` node, `splitch-agent` automatically refreshes the `llama-server` model index (via `SPLITCH_ENGINE_RELOAD_CMD`, Linux `systemctl --user restart splitch-llama.service`, or macOS `launchctl kickstart`) so the new model is immediately loadable without manual restarts.

### Media Studio: Multi-File DiT Bundles, Native Video Gen & HF Media Browser
- **1-Click Starter Bundles:** Inside **Media Studio → Engine & Models**, pull verified ungated Image & Video bundles (**Z-Image-Turbo Q4**, **FLUX.1-schnell Q4**, **SDXL Turbo FP16**, **Wan 2.1 T2V 1.3B**, **Wan 2.1 T2V 14B Q4**). Splitch pulls only missing companion files (reusing shared `ae.safetensors`, `umt5_xxl`, and `wan_2.1_vae`) and auto-wires `--diffusion-model`, `--vae`, `--t5xxl`, `--clip_l`, `--llm`, and `--flash-attn` on launch.
- **Native `sd-cli -M vid_gen` Video Generation:** Video requests on `sd.cpp` nodes run natively via `sd-cli -M vid_gen` (Wan 2.1/2.2) without requiring ComfyUI, temporarily yielding `sd-server` VRAM during render and returning WebM video. ComfyUI (`:8188`) remains supported for custom node graphs.
- **Inline Hugging Face Image & Video Browser:** Search Hugging Face directly inside Media Studio (`Image` or `Video` mode, plus quick-pick chips for `Z-Image`, `FLUX`, `SDXL`, `Wan 2.1`, `LTX-Video`), inspect `.gguf`/`.safetensors` file sizes, and click **Pull → `<node>`**.
- **Jeveration (System One 1-Pass, `512×512` CUDA Sidecar):** On NVIDIA CUDA nodes, install the isolated Python 3.12 Jeveration sidecar (`:8084`) and pull `linlinlinlinsdada/Jeveration` (6.5 GB) in 1 click to run single-forward-pass Text-to-Image (`t2i`), Image-to-Image (`hed`, `depth`, `colorize`, `anime`, `ghibli`, `watercolor`), and Dense Prediction (`dense` → 3-up `Segmentation`, `Depth`, `Normals` outputs) — also callable from Agent Chat via `generate_image(engine="jeveration", jeveration_task=...)`.

### Strata (Sparse MoE) — VRAM + Host RAM + SSD Tiering & 1-Click Quick Tune
Switch **Format** to **`Strata (Sparse MoE)`** inside **Models** to manage large MoE models (`Qwen3.8-Flash-Next`, `Qwen3.6-35B-A3B`, `DeepSeek-V4.1-Flash`, `Tencent Hy4-Flash`, `Inkling-2-Mini`) as a coexisting loopback sidecar (`:8085`):
- **1-Click SHA-256 Install:** Click **Install Strata CLI** (or `splitch engine install strata`) to download the verified `strata-control` bundle for your OS/architecture.
- **4-Tier Fit Badges:** Automatically evaluates **Hot VRAM + Host RAM (or Apple Unified Memory) + NVMe/SSD free space** (`Optimal Fit`, `Low-RAM Split`, `Tight Fit`, `Insufficient`).
- **Launch, Preview & Quick Tune:** Pick Context (`32k`–`256k`), KV (`int8`/`q4_0`/`k8v4`), Vision (`auto`/`cpu`/`gpu`/`off`), and Drafting (`auto`/`dflash2`/`mtp`/`off`), click **Preview Plan** (`--plan`), **Quick Tune (~20m)** (exclusive-GPU `--tune quick` benchmark), or **Launch / Switch Model**. Active Strata models appear on `/v1/models` and auto-stop on Gaming-Mode GPU Yield.

### Capability-Based Auto Aliases & Manual Overrides
Splitch automatically scores models across all online nodes to keep canonical aliases (`fast`, `heavy`, `coder`, `vision`, `reasoning`, `embed`) updated with primary + cross-node fallback targets using metadata capabilities, parameter size, quantization, memory headroom, and empirical `TraceStore` throughput (`tok/s` + TTFT). Editing any alias locks it to `Manual` (never overwritten); click **Reset** on a canonical alias or **Recompute Auto** to refresh automated assignments. Changes persist to `SPLITCH_DATA_DIR` and apply immediately to `/v1/models` and all routing decisions without restarting the router.

---

## 2. MCP Servers

![Splitch MCP Servers](../assets/screenshots/mcp-servers.png)

Splitch acts as your single source of truth for **Model Context Protocol (MCP)** servers across both built-in Agent Chat and external IDE clients:

### 4 Ways to Add an MCP Server (Local `stdio` Prioritized Over Remote)
1. **Official MCP Registry & npm Live Search:** Search the Official MCP Registry or npm directly from the top bar — local installable `stdio` packages (`uvx` / `npx`) are automatically prioritized ahead of remote HTTP/SSE endpoints, with explicit **LOCAL STDIO**, **EXTERNAL API**, and **REMOTE MCP** privacy badges.
2. **Built-In Presets (Including Graphify AST Graph):** Instant templates starting with **Graphify AST Graph** (local tree-sitter knowledge graph via `uvx --from "graphifyy[mcp]"`, 0 cloud tokens), **Web Fetch**, **Filesystem**, **Git Repo**, **GitHub**, **Context7 Docs**, **Playwright Browser**, **Memory Graph**, **SQLite DB**, and **Remote HTTP MCP**.
3. **Paste JSON Import:** Paste standard `mcpServers` JSON snippets from Claude Desktop, Cursor, or OpenCode docs to bulk-import multiple servers at once.
4. **Guided Zero-Dependency Python MCP Builder:** Click **Build Python MCP** to generate a standalone, zero-external-dependency stdio JSON-RPC Python MCP script (stored under `SPLITCH_MCP_SCRIPTS_DIR`), sync it to nodes, and test it immediately.

### External Data Egress Advisories & HITL Protection
- Every MCP server is automatically classified as **`local`** (runs on-device or LAN), **`external_api`** (local `stdio` process configured with cloud API credentials), or **`remote_mcp`** (non-LAN HTTP/SSE endpoint).
- Whenever you configure or attach an `external_api` or `remote_mcp` server, Splitch displays an explicit **External Data Egress Advisory** warning which external domain or service receives tool arguments.
- In Agent Chat, tool calls to external/remote MCP servers automatically pause for explicit **Allow / Deny** HITL confirmation unless Auto-Approve is enabled.

### Global & Per-Project (Workspace) Scoping
- Check **Global Chat** on any row in the **MCP Servers** or **Skills Library** table to activate that MCP server or Skill globally across **every** conversation.
- Or open **Agent Chat → Context** and switch the scope target between **This Chat**, **Project (`<workspace_subpath>`)**, and **Global (All Chats)** to bind specific Skills and MCPs (such as Graphify or project-specific linters) to a specific project workspace folder.

### Live Protocol Probe (`Test`)
Click **Test** on any registered MCP server to spawn a real `initialize` + `tools/list` JSON-RPC handshake over stdio or HTTP and inspect the exact list of discovered tools and latency.

### Non-Destructive Client Config Sync (OpenCode & Zed)
Select any online node and target client (**OpenCode `opencode.json`** or **Zed `settings.json`**) to preview the generated config combining Splitch's `/v1` provider models and all enabled MCP servers, then click **Sync** to safely merge into the remote node's config file without clobbering unrelated editor settings.

---

## 3. Skills Library

![Splitch Skills Library](../assets/screenshots/skills.png)

Manage portable `SKILL.md` prompt instructions (YAML frontmatter + Markdown body) in one canonical directory (`SPLITCH_SKILLS_DIR`):

### Authoring & Importing Skills
- **Live `skills.sh` Search:** Search and install community skills with one click.
- **GitHub URL Import:** Paste any GitHub blob/raw URL pointing to a `SKILL.md` file.
- **Inline Editor:** Create or edit skills directly in the browser using standard frontmatter:

```markdown
---
name: Code Reviewer
description: Strict security, concurrency, and test-coverage reviewer for pull requests.
---

# Code Reviewer

1. Check for race conditions and blocking I/O on async event loops.
2. Verify input validation, auth boundaries, and path sandboxing.
3. Require focused unit tests for every behavioral change.
```

### Multi-Node Manifest Sync & Agent Chat Injection
- Click **Sync All Nodes** to push enabled skills across every online node (manifest-tracked so removed/disabled skills are cleanly pruned without touching unmanaged files).
- Inside **Agent Chat → Settings**, check any skills to inject their instructions directly into that conversation's system prompt.

### Dynamic Hugging Face Search (GGUF, MLX & Strata) + Safe Cache Cleanup
- Switch Format between **GGUF**, **MLX**, and **Strata (Sparse MoE)** in **Models & Aliases** to dynamically query Hugging Face (`filter=gguf|mlx|strata`), sort by downloads/likes/recency, filter by per-node VRAM/RAM/SSD fit, and pull `.gguf`, MLX, or `.strata` files directly to any node (gated repos use vaulted `HF_TOKEN` from **Settings → Routing & Guards**).
- Manage per-node `llama-server` runtime flags (`--ctx-size`, KV quant, `--flash-attn`, `--parallel`) and clean incomplete `.part`/cache files safely in **Settings → Install Nodes → Engine & Cache**.

---

Next: **[API Reference →](API-Reference.md)**
