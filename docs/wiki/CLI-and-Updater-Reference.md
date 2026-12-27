# CLI, Installer & Updater Reference

Splitch provides a unified CLI (`splitch`) and cross-platform 1-line installers ([install.sh](../../install.sh) and [install.ps1](../../install.ps1)) that handle dependency bootstrapping, environment diagnostics, and safe in-place updates.

---

## 1. Universal Installers (`install.sh` & `install.ps1`)

Re-running the installer on an existing machine updates Splitch in place without touching your `splitch.toml`, SQLite chat history, skills, MCP registry, or downloaded GGUF models.

### What the Installer Bootstraps Automatically
1. **Hardware, OS & System Prerequisites Probe:** Detects Linux/macOS/WSL/Windows, CPU architecture (`x64`/`arm64`), GPU (`nvidia-smi` + driver CUDA version, `rocm-smi`, Apple Silicon Metal, Vulkan, or CPU), and existing `llama-server` / `ollama` binaries. On fresh Windows 10/11 machines, `install.ps1` automatically installs missing **Visual C++ 2015–2022 Redistributable** and **Git** via `winget` (with a zero-git GitHub `.zip` archive fallback if `winget` is unavailable) and records every component it installed in `install_meta.json` for clean uninstallation.
2. **`uv` + Isolated Python 3.12:** Installs SHA-256-verified [`uv`](https://docs.astral.sh/uv/) if missing and provisions an isolated `.venv` without requiring system Python upgrades or `sudo`.
3. **Standalone Node.js 22 LTS (Router Installs Only):** If `node >= 20` is missing and `--agent-only` is not set, downloads a SHA-256-verified standalone Node.js runtime into `~/.local/share/splitch/node` (or `%LOCALAPPDATA%\splitch\node` on Windows) with zero system-wide modifications.
4. **Hardware-Matched Inference Engine (`--engine auto|llama.cpp|ollama|none`):** Automatically downloads & atomically installs the optimal prebuilt `ggml-org/llama.cpp` release (`llama-server` + matching `cudart` runtime on CUDA, ROCm, Metal, Vulkan, or CPU) into `<data_root>/engines/llama.cpp` with a library-safe shim (`~/.local/bin/llama-server`) if no engine is present — or updates your Splitch-managed engine on re-run. Pass `--engine ollama` to install/update Ollama or `--engine none` to skip.
5. **Dashboard Build, Global Shim & Uninstaller Registration:** Builds `dashboard/dist`, installs `~/.local/bin/splitch` (or `%LOCALAPPDATA%\splitch\bin\splitch.cmd` + User `PATH`), writes `install_meta.json` + `engine_meta.json`, and on Windows writes `%LOCALAPPDATA%\splitch\uninstall.ps1` + registers **Splitch AI Orchestrator** in **Settings → Installed Apps**.

### Installer Flags & Environment Overrides

| POSIX Flag (`install.sh`) | PowerShell Flag (`install.ps1`) | Env Override | Default | Purpose |
| --- | --- | --- | --- | --- |
| `--local` | `-Local` | `SPLITCH_LOCAL=1` | `0` | Install/update in place using the current git checkout |
| `--agent-only` | `-AgentOnly` | `SPLITCH_AGENT_ONLY=1` | `0` | Skip Node.js & dashboard UI build (ideal for GPU workers) |
| `--no-ui-build` | `-NoUiBuild` | `SPLITCH_NO_UI_BUILD=1` | `0` | Skip Vite dashboard rebuild |
| `--engine <target>` | `-Engine <target>` | `SPLITCH_ENGINE` | `auto` | Inference backend: `auto`, `llama.cpp`, `ollama`, or `none` |
| `--backend <accel>` | `-Backend` / `-EngineBackend <accel>` | `SPLITCH_ENGINE_BACKEND` | `auto` | Accelerator override: `auto`, `cuda`, `rocm`, `vulkan`, `metal`, `cpu` |
| `--with-media` | `-WithMedia` | `SPLITCH_WITH_MEDIA=1` | `0` | Also install/update managed `stable-diffusion.cpp` (`sd-server`) for Media Studio |
| `--dir <path>` | `-Dir <path>` | `SPLITCH_HOME` | `<data_root>/app` | Target managed installation directory |
| `--bin-dir <path>` | `-BinDir <path>` | `SPLITCH_BIN_DIR` | `~/.local/bin` / `<data_root>\bin` | Global `splitch` & `llama-server` shim directory |
| `--models-dir <path>` | `-ModelsDir <path>` | `SPLITCH_STORAGE_PATH` | `<data_root>/models` | Custom GGUF/media model storage directory |
| `--yes` | `-Yes` | `SPLITCH_YES=1` | `0` | Accept upfront disk-space & dependency consent plan non-interactively |
| `--agent-port <port>` | `-AgentPort <port>` | — | `8090` | Worker agent listen port when using `--join` / `-Join` |
| `--engine-port <port>` | `-EnginePort <port>` | — | `8081` | Local engine port advertised by worker when using `--join` / `-Join` |
| `--install-service` | `-InstallService` | — | `0` | Register persistent `systemd --user` unit (Linux) or Windows logon Scheduled Task (`SplitchAgent`) |
| `--repo <url>` | `-Repo <url>` | `SPLITCH_REPO` | GitHub repo URL | Source git repository URL |
| `--branch <name>` | `-Branch <name>` | `SPLITCH_BRANCH` | `main` | Git branch or ref to track |
| `--python <ver>` | `-Python <ver>` | `SPLITCH_PYTHON` | `3.12` | Python version managed by `uv` |
| `--no-desktop` | `-NoDesktop` | `SPLITCH_NO_DESKTOP=1` | `0` | Skip Desktop / Application Menu shortcuts and system tray dependencies |
| `--join <url>` | `-Join <url>` | `SPLITCH_JOIN_URL` | *(none)* | Auto-register installed agent with a cluster router |
| `--join-token <tok>` | `-JoinToken <tok>` | `SPLITCH_JOIN_TOKEN` | *(none)* | Single-use `spj_*` join token for `--join` |
| `--uninstall` | `-Uninstall` | — | — | Stop services/tray and remove CLI shims, shortcuts, PATH entry, managed app & engines (interactive 3-tier prompt on Windows TTY) |
| *(default)* | `-KeepAll` | — | — | With `-Uninstall`, preserve both downloaded models and user data (configs, chats, skills) |
| — | `-KeepModels` | — | — | With `-Uninstall`, erase configs/chats/app data while preserving downloaded models |
| `--purge` | `-Purge` | — | — | With uninstall, erase everything (app, user data, models & Splitch-managed runtimes) |
| — | `-UninstallPrereqs` | — | — | With `-Uninstall -Purge`, also `winget uninstall` prerequisites installed by Splitch (`Git.Git`, `VC++ Redistributable`) |

---

## 2. `splitch` CLI Subcommands

### `splitch up` — Single-Machine Zero-Config Launch
Launches both a local `splitch-agent` and `splitch-router` + Web UI in one command:

```bash
splitch up [options]
```

| Flag | Default | Description |
| --- | --- | --- |
| `--host` | `127.0.0.1` | Router bind address (non-loopback requires `SPLITCH_API_KEY`/`SPLITCH_API_KEY_HASH` unless `--allow-unauthenticated`) |
| `--port` | `8080` | Router HTTP & dashboard port |
| `--agent-port` | `8090` | Local agent port |
| `--engine-url` | auto-detect | Inference engine URL (`:8081`, `:11434`, `:1234`, `:8000`) |
| `--config` | auto-discover | Explicit `splitch.toml` path |
| `--enable-tools` | off | Opt in to sandboxed Agent Chat workspace tools |
| `--workspace` | `$HOME` | Allowed root directory for workspace tools |
| `--http` / `--behind-proxy` | off (HTTPS default) | Serve plain HTTP locally only when behind an external TLS-terminating reverse proxy |

### `splitch router` — Run Router & Dashboard Only

```bash
splitch router [--config splitch.toml] [--host 127.0.0.1] [--port 8080] [--allow-unauthenticated]
```

### `splitch desktop` — Desktop Shortcuts, Tray & Theme Icon Sync

```bash
splitch desktop install [--router-url http://127.0.0.1:8080]   # install app menu, desktop & autostart tray
splitch desktop sync-icon [--router-url http://127.0.0.1:8080] # sync OS/tray/menu icons with active UI accent color
splitch tray [--url http://127.0.0.1:8080]                     # run live system tray (auto-reconnects & syncs theme)
```

### `splitch agent` — Run Node Telemetry, Pull & Tools Agent

```bash
splitch agent \
  --id gpu-rig \
  --name "GPU Workstation" \
  --role gpu \
  --yield-on-gaming \
  --engine-url http://127.0.0.1:8081 \
  --storage-path /srv/models \
  --enable-tools \
  --workspace ~/projects \
  --advertise-host 192.168.1.50 \
  --join http://192.168.1.10:8080
```

| Flag | Default | Description |
| --- | --- | --- |
| `--id` | `SPLITCH_NODE_ID` or hostname | Lowercase node slug |
| `--name` | hostname | Human-friendly node display name |
| `--role` | `SPLITCH_NODE_ROLE` or auto | `gpu`, `unified`, or `cpu` |
| `--yield-on-gaming` | off | Yield this node whenever Gaming Mode or VRAM guards trigger |
| `--host` / `--port` | `127.0.0.1` / `8090` | Agent listen address & port (non-loopback requires `SPLITCH_ROUTER_PUBLIC_KEY`/`SPLITCH_AGENT_TOKEN` unless `--allow-unauthenticated`) |
| `--engine-url` | `SPLITCH_ENGINE_URL` or auto | Local inference backend URL |
| `--media-url` | `SPLITCH_MEDIA_URL` or auto | Optional local `sd-server` (`:8082`) or `ComfyUI` (`:8188`) URL |
| `--storage-path` | `~/.local/share/splitch/models` | Managed GGUF storage directory |
| `--enable-tools` | off | Opt in to sandboxed workspace tools (`SPLITCH_ENABLE_TOOLS=1`) |
| `--workspace` | `$HOME` | Workspace sandbox root (`SPLITCH_WORKSPACE_ROOT`) |
| `--join` | *(none)* | Router URL to register this node with on startup |
| `--advertise-host` | auto LAN IP | Explicit LAN or Tailscale IP advertised when using `--join` |

### `splitch init` — Generate Starter `splitch.toml`

```bash
splitch init [--output splitch.toml] [--engine-url http://127.0.0.1:8081] [--force]
```

### `splitch doctor` — Environment, Hardware & Engine Diagnostics

```bash
splitch doctor                       # human-readable table with fix hints
splitch doctor --check-updates       # also compare installed llama-server build against GitHub releases
splitch doctor --fix                 # auto-install/update missing LLM engine and rebuild missing dashboard
splitch doctor --fix --with-media    # also install/update managed stable-diffusion.cpp (`sd-server`)
splitch doctor --json                # structured JSON (same schema as GET /api/system/doctor)
```

Audits 12 dimensions:
1. **python** — Python `>= 3.11` runtime path
2. **uv** — `uv` CLI version & path
3. **git** — Branch, short SHA, clean/dirty tree state
4. **nodejs** — System or managed standalone Node.js `>= 20` (`22.24.0 LTS`) & `npm`
5. **dashboard_dist** — Built `dashboard/dist/index.html` presence
6. **accelerator** — NVIDIA CUDA (`nvidia-smi`), AMD ROCm (`rocm-smi`), Apple Silicon Metal, Vulkan / Intel iGPU, or CPU-only
7. **engine_binary** — Managed & system `llama-server` / `ollama` / `sd-server` binaries, parsed build tags, and upstream update status
8. **engine_backend** — Detects suboptimal installed backends (e.g. `cpu` installed on a `vulkan`/`cuda`/`rocm`/`metal` host); auto-upgraded by `splitch doctor --fix` or 1-click **Switch Backend** in Settings → Security & System (`POST /api/system/engine/install`)
9. **local_engine** — Reachability probe across `:8081`, `:11434`, `:1234`, `:8000` (uses `listening_loopback_ports()` to skip closed ports with zero Windows latency)
10. **media_engine** — Reachability probe across `:8082` (`sd-server`) and `:8188` (`ComfyUI`) + managed binary status
11. **data_dir** — Write permissions & SQLite conversation count
12. **security** — Active status of `SPLITCH_API_KEY`, `SPLITCH_AGENT_TOKEN`, TLS, and `SPLITCH_ENABLE_TOOLS`

### `splitch engine` — Install, Inspect & Update Inference & Media Engines

```bash
# Inspect detected GPU backend, installed engines, and latest upstream llama.cpp asset
splitch engine status --check-remote

# Dry-run: preview exact prebuilt archive + CUDA runtime asset without downloading
splitch engine install llama.cpp --dry-run
splitch engine install sd.cpp --dry-run

# Atomically install or upgrade managed llama.cpp, stable-diffusion.cpp (`sd-server`), Apple Silicon MLX (`mlx-lm`), or Strata (`Niko1221/Strata`)
# Default `--channel tested` caps updates at CI-verified releases; pass `--channel latest` for bleeding edge.
# All swaps run post-swap binary/flag smoke checks and auto-rollback to the previous version on failure.
splitch engine install llama.cpp --backend auto [--channel tested|latest]
splitch engine install sd.cpp --backend auto [--channel tested|latest]
splitch engine install mlx-lm          # macOS arm64 only: isolated uv venv + splitch-mlx-server
splitch engine install strata          # SHA-256-verified Strata CLI for Linux/macOS arm64/Windows x64
splitch engine update llama.cpp [--channel tested|latest]
splitch engine update sd.cpp [--channel tested|latest]
splitch engine update mlx-lm [--channel tested|latest]
splitch engine update strata [--channel tested|latest]

# Install or update Ollama via official installer / Homebrew / winget
splitch engine install ollama
```

### `splitch update` — Safe Self-Updater

```mermaid
flowchart LR
    Start["splitch update"] --> Fetch["git fetch origin"]
    Fetch --> Dirty{"Dirty tree &<br/>not --force?"}
    Dirty -->|Yes| Abort["Abort safely<br/>(preserve local edits)"]
    Dirty -->|No| Pull["git pull --ff-only"]
    Pull --> Py["uv sync"]
    Py --> UI{"dashboard/ changed<br/>or --rebuild-ui?"}
    UI -->|Yes| Build["npm ci && npm run build"]
    UI -->|No| Eng
    Build --> Eng{"--with-engine?"}
    Eng -->|Yes| EngUp["Update managed<br/>llama.cpp / ollama"]
    Eng -->|No| Restart
    EngUp --> Restart["Restart active systemd /<br/>launchd user services"]
```

```bash
splitch update --check                   # dry-run: show Splitch, engine & managed runtime updates without modifying files
splitch update                           # pull + uv sync + conditional UI rebuild + service restart
splitch update --with-engine             # also update managed runtimes (uv, Node.js via SHA-256) + installed engines (tested channel)
splitch update --with-engine --engine-channel latest  # opt into bleeding-edge upstream engine releases (with smoke-check auto-rollback)
splitch update --agent-only              # skip UI rebuild on headless worker nodes
splitch update --rebuild-ui              # force dashboard rebuild even if unchanged
splitch update --no-restart              # skip automatic systemd / launchd restart
splitch update --branch main --force     # override branch or bypass dirty-tree guard
```

> **UI Cluster Update, Engine Channel & Rollback:** `splitch-router` checks upstream every 6 hours (`SPLITCH_UPDATE_CHECK_INTERVAL_S=21600`, `0` to disable), surfaces an **Update** pill in the topbar & system tray, and lets authenticated/localhost users choose the **Engine channel** (`Tested` default vs `Latest` bleeding edge, also configurable via `SPLITCH_ENGINE_CHANNEL`), toggle **Include installed engines & runtimes (llama.cpp, sd.cpp, strata, mlx-lm, uv, Node.js)**, and run **Update All Nodes** or **Rollback Cluster** from **Settings → Security & System**.

### `splitch launch`, `splitch tray`, `splitch stop` & `splitch desktop` — Desktop Launcher & Universal System Tray

Splitch includes native OS desktop integration and a zero-polling (`/ws/status` WebSocket) system tray across Linux (StatusNotifierItem + `com.canonical.dbusmenu` for Wayland/X11 compositors + `pystray` XEmbed fallback), macOS (`NSStatusBar`), and Windows (`Shell_NotifyIcon`). The dashboard also ships a Web App Manifest (`/manifest.webmanifest`), pass-through service worker (`/sw.js`), and chromeless app-mode launcher (`firefoxpwa` if configured on Linux/macOS, Chromium/Chrome/Brave/Edge `--app=` with `StartupWMClass=splitch`, or standard browser fallback via `--browser`; Windows Firefox 143+ supports native Taskbar Tabs install directly):

```bash
# Start Splitch if offline (systemd user service or detached router), start system tray, and open Web UI (chromeless PWA/app window by default)
splitch launch [--url http://localhost:8080] [--no-tray] [--no-browser] [--app | --browser]

# Run the system tray icon daemon (accepts optional --api-key)
splitch tray [--url http://localhost:8080] [--api-key KEY]

# Store or clear router SPLITCH_API_KEY in encrypted SecretVault for tray & desktop icon sync
splitch desktop set-api-key [--value KEY | --clear]

# Gracefully stop managed Splitch router/agent processes and system tray
splitch stop [--keep-tray]

# Install, inspect, sync, or remove Application Menu / Start Menu / Desktop shortcuts & login autostart
splitch desktop install [--autostart] [--no-desktop-icon] [--url http://localhost:8080] [--mode local|remote] [--service splitch-agent.service] [--api-key KEY]
splitch desktop sync-icon [--url URL] [--accent HEX] [--scheme system|dark|light] [--surface default|oled|slate|charcoal]
splitch desktop status [--json]
splitch desktop check-updates
splitch desktop uninstall
```

### `splitch version`

```bash
splitch version
```

---

Next: **[Configuration & Routing →](Configuration-and-Routing.md)**
