# Changelog

All notable changes to **Splitch** are documented in this file.
This project adheres to [Semantic Versioning 2.0.0](https://semver.org/spec/v2.0.0.html), enforced automatically across `backend/version.py`, `pyproject.toml`, and `dashboard/package.json` by `./scripts/preflight.sh` and GitHub Actions CI.

## [0.46.0] - 2026-12-13

### Universal Metadata-First Discovery, Engine-Agnostic Inventory & Empirical Auto-Routing
- **Metadata-First Model Probing (`backend/shared/model_metadata.py`, `model_capabilities.py`, `backend/agent/main.py`, `telemetry_poller.py`):**
  - Added pure-Python GGUF v2/v3 binary KV header reader (`read_gguf_metadata()`) and HF/MLX/Diffusers directory inspector (`read_dir_metadata()`) extracting architecture, `expert_count`, `context_length`, `size_label`/`parameter_count`, `file_type`, and `vision_config`/`model_index.json` without relying on filename hints.
  - Added `model_kind` (`llm`, `embed`, `image-gen`, `video-gen`, `audio`, `component`) and `is_component` across `LoadedModel` / `LocalModelFile` (`telemetry.py`, `types.ts`), tagging `mmproj`, `t5`, `clip`, `vae`, and `imatrix` sidecars as components and excluding them from runnable LLM routing.
  - Honored `HF_HUB_CACHE`, `HF_HOME`, and `XDG_CACHE_HOME` with `refs/main` snapshot resolution across all engines; enriched Ollama polling with `size_bytes`, `details`, and cached `/api/show` `capabilities`; added Linux `/mnt`/`/media` `ismount` checks.
- **Engine-Agnostic Inventory & Cross-OS Hygiene (`backend/router/models_api.py`, `engines.py`, `cli.py`):**
  - Propagated `size_bytes`, `params_b`, `quant`, `model_kind`, `is_component`, and engine-derived `source_label` in `GET /api/models/inventory`.
  - Fixed Windows `.cmd` shim encoding (`utf-8`) in `engines.py` and replaced hardcoded POSIX `~/.local/share/splitch/models` in `cli.py` with `default_data_root() / "models"`.
- **Empirical `TraceStore` Auto-Aliases & Routing Safety (`trace_store.py`, `auto_aliases.py`, `telemetry.py`, `policy.py`, `anthropic_api.py`):**
  - Added `TraceStore.node_model_stats()` (`median_tps`, `ttft_p50_ms`, `error_rate`) and wired it into `auto_aliases.py` so `fast` ranks by measured throughput and penalizes error-prone pairs.
  - Gave unified-memory/APU nodes equal accelerator & `ram_total_mb` capacity parity, included `strata_models`, and guarded `policy.py` fallback #4 against selecting `component`, `image-gen`, `video-gen`, `audio`, or endpoint-mismatched `embed` models.
- **Universal Dashboard UI (`dashboard/src/utils/paths.ts`, `ModelsTab.tsx`, `HfCatalogPane.tsx`, `DownloadsDock.tsx`, `App.tsx`, `ChatTab.tsx`, `ChatToolbar.tsx`):**
  - Added cross-OS `pathBasename()`/`trimPathSlashes()`, engine-derived labels (`Ollama`, `MLX`, `Strata`, `OpenAI-Compatible`, `llama.cpp`), `Component` badges, role-adaptive `NodeCard` memory display, and `Auto`/`Manual` + score/reason visibility in Aliases tables.

## [0.45.2] - 2026-12-13

### Multi-Node Inventory Parity & Image-Gen Capability Tags
- **All-Nodes Inventory Merge (`backend/router/models_api.py`, `backend/agent/main.py`):**
  - Updated `GET /api/models/inventory` to retain every online node and merge live `node.telemetry.models` (e.g. `mlx-lm` / Ollama / HF cache models) into `NodeModelInventory.files` when not already present on disk under `STORAGE_PATH`.
  - Updated `_scan_local_mlx_models()` to also index read-only HuggingFace Hub cached MLX snapshots (`~/.cache/huggingface/hub/models--*`) when `ENGINE == "mlx-lm"`.
- **Image-Gen Capability Tag & `encoder` Fix (`backend/shared/model_capabilities.py`, `backend/router/auto_aliases.py`):**
  - Added `image-gen` capability detection (`flux`, `z-image`, `sdxl`, `sd3`, `stable-diffusion`, `qwen-image`, `hidream`, `chroma`, `t5-v1_1-xxl-encoder`) and excluded `image-gen` models from LLM auto-alias scoring.
  - Added boundary anchor to `_CODER_RE` so `t5-v1_1-xxl-encoder` is no longer misclassified as `coder`.

## [0.45.1] - 2026-12-13

### Header Status Pill Normalization & Windows Release Auto-Create
- **Normalized Header `LIVE` Pill (`dashboard/src/styles/base.css`):** Replaced `font: inherit` on `.endpoint-pill--btn` with `font-family: inherit` so `.status-pill` keeps its compact `0.72rem` typography, and aligned `.status-pill` and `.topbar__icon-btn` to a uniform `1.75rem` height.
- **Windows Release Workflow (`release-windows.yml`):** Auto-creates the GitHub Release via `gh release create` if not already present when a `v*` tag is pushed, preventing `release not found` upload failures.

## [0.45.0] - 2026-12-13

### Capability-Based Auto Aliases & Models Manage Mode
- **Automated Multi-Node Alias Scoring (`backend/router/auto_aliases.py`, `telemetry.py`, `models_api.py`, `model_capabilities.py`):**
  - Added deterministic capability, parameter-count, quantization, VRAM, and loaded-state scoring across all online nodes to automatically maintain canonical aliases (`fast`, `heavy`, `coder`, `vision`, `reasoning`, `embed`) with cross-node fallbacks and 5-point anti-flap hysteresis.
  - Added `managed_by: "auto" | "manual"`, `auto_score`, and `auto_reason` to `AliasConfig`. Manual edits via `PUT /api/aliases/{alias_name}` automatically lock to `manual`, while `POST /api/aliases/{alias_name}/reset` and `POST /api/aliases/recompute` restore/refresh auto-managed aliases.
- **Capability-Aware `auto` Routing (`backend/router/policy.py`, `chat_stream_runner.py`, `ChatTab.tsx`):**
  - Upgraded `_select_auto_alias()` to route multimodal image turns to `vision`, explicit `reasoning_effort` turns to `reasoning`, tool turns to `coder` (or `heavy`), and short turns to `fast`.
  - Updated Chat sticky auto-routing so image turns route to `vision` instead of staying pinned to `heavy`, and aggregated alias capabilities onto the `auto` selector option.
- **Clean Models UI & Manage Mode (`ModelsTab.tsx`, `AliasDialogs.tsx`):**
  - Hid selection checkboxes, bulk delete bar, and per-row `Delete` / `Aliases` actions behind a header **Manage** cog toggle (`manageMode`, off by default), and added `All Nodes` / per-node filter pills to manage all nodes from one unified table.
  - Added `Auto` / `Manual` mode badges, `Recompute Auto` and per-row `Reset` buttons, and live create-vs-override feedback in `AliasEditorDialog`.

## [0.44.0] - 2026-12-13

### Agent Grounding, Model Capability Badges & Model Organization
- **Chat Agent Harness & Local-Model Grounding (`backend/router/chat_context.py`, `chat_stream_runner.py`, `chat_tool_schemas.py`, `backend/agent/main.py`):**
  - Always inject `<workspace_environment>` with exact `cwd` (`workspace_root/workspace_subpath`), relative-path guidance, sandbox/network state, `timeout_s` note, and strict non-fabrication grounding.
  - Removed `Installed-but-Inactive MCP Servers` and `Installed-but-Inactive Skills` lists from system prompts so local models stop hallucinating unavailable tools, and added progressive skill budgeting (`load_selected_skills()` caps invoked skills at 6,000 chars and background skills at 1,200 chars each / 6,000 chars total).
  - Hardened loop protection (`total_loop_guard_rounds >= 2` trips `disable_tools_next_round` even across alternating tool calls), injected a no-`<tool_call>` wrap-up system instruction, and stripped leaked `<tool_call>...</tool_call>` XML from final responses.
  - Added bounded optional `timeout_s` (`1–180s`, default `20s`) to `run_command`.
- **Local Model Capability Badges & Chat Vision Indicator (`backend/shared/model_capabilities.py`, `backend/agent/main.py`, `telemetry_poller.py`, `ModelsTab.tsx`, `ChatToolbar.tsx`, `ChatComposer.tsx`):**
  - Added `infer_model_capabilities()` (`vision` including companion `mmproj*.gguf` / MLX preprocessor detection, `coder`, `reasoning`, `moe`, `embed`, `uncen`), surfaced badges on installed models in `ModelsTab` and the Chat toolbar, and added a non-blocking Chat warning when attaching images to a non-vision model.
- **Model Storage Organization & Multi-Select Bulk Delete (`install.sh`, `install.ps1`, `backend/agent/main.py`, `models_api.py`, `ModelsTab.tsx`):**
  - Added `--models-dir <path>` (`install.sh`) and `-ModelsDir <path>` (`install.ps1`) persisted in `install_meta.json` (`storage_path`) and `SPLITCH_STORAGE_PATH` shims.
  - Added `POST /api/models/{node_id}/bulk-delete` (`POST /files/models/bulk-delete`) and multi-select checkboxes + bulk `Delete Selected` action bar in `ModelsTab`.

## [0.43.1] - 2026-12-13

### Subprocess Timeout Precision & Windows Release Policy Cleanup
- **Fractional Timeout Diagnostics & Test Robustness (`backend/agent/tools.py`, `strata_routes.py`, `tests/test_security.py`):**
  - Formatted subprocess timeout diagnostics with `{timeout_s:g}s` instead of truncating fractional seconds via `int(timeout_s)`.
  - Isolated the `100 KB` stdout output-cap test (`_CMD_TIMEOUT_S = 5.0`) from the separate `0.6s` POSIX process-group timeout kill test (`"0.6s"` asserted in output).
- **Windows Release Policy & Workflow Cleanup (`README.md`, `.github/workflows/release-windows.yml`, `tests/test_installer.py`):**
  - Removed the unused SignPath Foundation CI hook and updated `README.md` (`Windows Release & Verification Policy`) to accurately document unsigned SHA-256-verified releases and Smart App Control guidance.

## [0.43.0] - 2026-12-13

### Security Closure, Chat Overlay UI Polish & Explainable Scheduling
- **Strict CSRF Origin Allowlist (`backend/router/app.py`):**
  - Removed the blanket `is_loopback_host()` exemption from `_is_origin_allowed()` so cookie-authenticated mutations block (`403`) unconfigured loopback ports (`127.0.0.1:<port>`, `localhost:<port>`, `[::1]:<port>`), matching CORS and WebSocket origin checks while preserving configured `public_url`, `allowed_origins`, and `SPLITCH_DEV_CORS`.
- **Opaque Chat `@` / `/` Overlay Popover (`dashboard/src/styles/base.css`, `chat.css`):**
  - Defined missing `--bg-card` (`var(--surface)`) and `--bg-elevated` (`var(--surface-2)`) CSS theme tokens and wired explicit opaque fallbacks on `.composer-popover` and `.composer-popover__head` so the Chat `@` mention and `/` command overlay menus render with solid backgrounds across all themes.
- **Explainable Scheduling Traces UI (`dashboard/src/App.tsx`):**
  - Added an expandable **Why / Hide** decision breakdown on every row in the Overview Traces table showing selected node, routing attempts, failover state, route latency, estimated VRAM, token counts, and rejected candidate `skip_reasons`.
- **CI, Supply-Chain & Documentation Hardening (`.github/workflows/release-windows.yml`, `tests/test_security.py`, `docs/wiki/Home.md`):**
  - Pinned `signpath/github-action-submit-signing-request` to commit SHA `ced31329c0317e779dad2eec2a7c3bb46ea1343e` (`v1`).
  - Increased `_CMD_TIMEOUT_S` from `0.6s` to `1.5s` in `test_run_command_process_group_kill_and_output_cap` to eliminate cold-Python startup flakiness under load.
  - Documented Splitch's 4-Plane Responsibility Boundaries (Cluster Control, Inference Data, Agent Execution, User Interface) in `docs/wiki/Home.md`.

## [0.42.1] - 2026-12-08

### CI & Release Pipeline Fix
- **Windows Release Smoke-Test (`.github/workflows/release-windows.yml`):**
  - Invoked `splitch.exe version` (positional subcommand) instead of `--version` in the post-PyInstaller smoke-test step so `splitch-vX.Y.Z-win-x64.zip` and `SHA256SUMS-win-x64.txt` attach cleanly to GitHub Releases.

## [0.42.0] - 2026-12-08

### Windows Release Bundle & Smart App Control Hardening
- **Windows CI Release Pipeline (`.github/workflows/release-windows.yml`, `backend/router/app.py`, `provision_api.py`):**
  - Added automated `windows-latest` PyInstaller standalone bundle workflow (`splitch-vX.Y.Z-win-x64.zip` + `SHA256SUMS-win-x64.txt`) with `sys._MEIPASS` bundle-root resolution for `dashboard/dist`, `install.sh`, and `install.ps1`, plus pre-wired SignPath Foundation signing hook.
- **Windows 11 Smart App Control Compatibility (`install.ps1`):**
  - Replaced unsigned `.venv\Scripts\splitch.exe` shim invocations with `python.exe -m backend.cli` across `install.ps1` and `splitch.cmd` (covering both standalone installs and UI **Add Node** provisioning).
  - Added `Test-SmartAppControlEnabled` (`VerifiedAndReputablePolicyState == 1`) detection to skip unsigned upstream `llama-server.exe` downloads when Smart App Control is active and guide users to Authenticode-signed Ollama or WSL2.
- **Code Signing Policy (`README.md`):**
  - Added public Code Signing Policy documenting CI-only build provenance, upstream binary scope, MFA governance, and zero-telemetry privacy.

## [0.41.1] - 2026-12-07

### Observability, Explainable Scheduling & Durable Tracking
- **Explainable Scheduling & Live Admission (`backend/shared/models/telemetry.py`, `proxy.py`, `anthropic_api.py`, `dashboard/src/App.tsx`):**
  - Extended `TraceEntry` with `prompt_tokens`, `attempts`, `est_vram_mb`, `route_latency_ms`, and `skip_reasons`, displayed directly in the Traces table.
  - Populated live per-node `reserved_vram_mb` and `active_model_slots` in `DashboardSnapshot` and surfaced `Reserved` VRAM on Overview node cards.
- **Durable SQLite WAL Trace & Event Store (`backend/router/trace_store.py`, `telemetry.py`, `app.py`):**
  - Added `TraceStore` (`data/traces.db`, WAL mode, `0600` perms, `asyncio.to_thread` non-blocking I/O, bounded 7-day / 10,000-row retention) persisting request traces and cluster events (`gaming_yield`, `circuit_open`, `node_offline`, `node_online`), warm-loaded on router startup.
  - Added `GET /api/traces/summary?window=24h` returning request/error/failover rates, p50/p95 TTFT, avg TPS, per-node & per-model rollups, and recent cluster events.
- **Native Prometheus `/metrics` Endpoint (`backend/router/metrics.py`, `app.py`):**
  - Added auth-protected `GET /metrics` (`text/plain; version=0.0.4`) exporting live node/GPU/VRAM/reservation gauges and request/failover/yield/circuit-break/token counters.

## [0.41.0] - 2026-12-07

### Stability & Hot-Path Performance
- **Anthropic `/v1/messages` Multi-Node Failover (`backend/router/anthropic_api.py`):**
  - Added bounded pre-first-chunk multi-node failover across unique nodes for both streaming and non-streaming `/v1/messages` requests (matching `proxy.py`), with atomic `GpuSlotLease` release/re-acquisition per attempt.
- **Per-Node Failure Circuit Breaker (`backend/router/telemetry.py`, `policy.py`, `proxy.py`, `anthropic_api.py`, `dashboard/src/App.tsx`):**
  - Added `consecutive_failures` and `circuit_open_until` tracking on `NodeStatus` (3 consecutive upstream 5xx/connect failures quarantine the node for 15s; cleared automatically on healthy poll or successful request) with `CIRCUIT OPEN` pill in Overview.
- **Non-Blocking Coalesced WebSocket Broadcast (`backend/router/telemetry.py`):**
  - Switched `broadcast_snapshot()` to single-pass Pydantic `model_dump_json()` + concurrent `asyncio.gather` with 2s per-socket timeout and slow-client eviction, plus 100ms debounce coalescing (`schedule_broadcast()`) on rapid `record_trace()` bursts.
- **Exact SSE Usage Accounting (`backend/router/proxy.py`):**
  - Fixed `_extract_sse_token_update()` so exact upstream `usage.completion_tokens` replaces approximated chunk counts instead of double-counting.

## [0.40.12] - 2026-12-07

### Unified GPU Slot Lease, Archive Resource Limits & Python CI Matrix
- **Unified GPU Admission & Lease (`backend/router/telemetry.py`, `backend/router/proxy.py`, `backend/router/anthropic_api.py`):**
  - Added idempotent `GpuSlotLease`, `ClusterState.acquire_gpu_lease()`, and `ClusterState.gpu_lease()` context manager.
  - Wired OpenAI (`/v1/*`, `/infill`) and Anthropic (`/v1/messages`) gateways to pass `reserved_vram_mb` and `active_model_slots` into `resolve_route()`, preventing concurrent unloaded-model oversubscription and ensuring clean slot/VRAM release across retries, errors, and streams.
- **Archive Resource Ceilings & Strata Atomic Promotion (`backend/shared/archive.py`, `backend/shared/strata_manager.py`):**
  - Added `max_members` (`10,000`), `max_file_bytes` (`16 GiB`), `max_archive_bytes` (`16 GiB`), and normalized case-insensitive path collision rejection (`_track_unique_file`) to `safe_extract_archive()`.
  - Updated `install_or_update_strata()` to validate `_find_extracted_entry(stage_dir)` before modifying the existing version directory and promote via backup-swap rollback.
- **Failover Documentation & Python Matrix (`.github/workflows/ci.yml`, `README.md`):**
  - Added `verify-python-matrix` (`3.11`, `3.13`) to GitHub Actions CI and clarified pre-first-chunk failover vs mid-stream termination semantics in `README.md`.

## [0.40.11] - 2026-12-07

### Archive Extraction Hardening
- **Shared Hardened Extractor (`backend/shared/archive.py`, `backend/shared/engines.py`, `backend/shared/strata_manager.py`):**
  - Unified engine and Strata installer archive extraction onto `safe_extract_archive()` (fixing bare `zipfile.ZipFile.extractall()` in `strata_manager.py`).
  - Enforces path-traversal and link-escape checks, rejects special files (FIFOs/devices/zip symlinks), scopes `external_attr` POSIX mode checks to `create_system == 3`, preserves executable bits on Unix binaries, and enforces `max_total_bytes` (`16 GiB` default) on both declared header sizes and actual streamed decompressed bytes (preventing spoofed-header zip bombs).
- **Adversarial Test Coverage (`tests/test_archive_safety.py`):**
  - Added real-archive tests (no mocks) covering tar/zip traversal, symlink/hardlink escapes, special files, absolute paths, internal symlinks, non-Unix `external_attr`, and streaming spoofed-header zip-bomb enforcement.

## [0.40.10] - 2026-12-07

### Frontend Tab Component Decomposition (Phase 3)
- **`ModelsTab.tsx` Decomposition (`dashboard/src/components/models/`):**
  - Extracted pure formatters (`modelFormatters.ts`, `117` LOC), Hugging Face catalog & repository inspector (`HfCatalogPane.tsx`, `791` LOC), active downloads dock (`DownloadsDock.tsx`, `192` LOC), and alias dialogs (`AliasDialogs.tsx`, `218` LOC), reducing `ModelsTab.tsx` from `1,942` to `936` LOC.
- **`MediaTab.tsx` Decomposition (`dashboard/src/components/media/`):**
  - Extracted presets/constants (`mediaConstants.ts`, `106` LOC), engine & model manager drawer (`MediaEngineDrawer.tsx`, `622` LOC), and gallery/lightbox viewer (`MediaGalleryPane.tsx`, `256` LOC), reducing `MediaTab.tsx` from `1,847` to `1,021` LOC.
- **`McpTab.tsx` Decomposition (`dashboard/src/components/mcp/`):**
  - Extracted built-in presets (`mcpPresets.ts`, `172` LOC), MCP catalog/registry search pane (`McpRegistryPane.tsx`, `217` LOC), and multi-mode config dialog (`McpConfigDialog.tsx`, `505` LOC), reducing `McpTab.tsx` from `1,489` to `730` LOC.

## [0.40.9] - 2026-12-07

### Frontend `ChatTab.tsx` & `chat.css` Decomposition (Phase 2)
- **`ChatTab.tsx` Custom Hooks (`dashboard/src/hooks/useConversations.ts`, `dashboard/src/hooks/useWorkspaceDrawer.ts`):**
  - Extracted conversation list/trash CRUD, bulk multi-select, and compaction handlers into `useConversations` (`466` LOC), and workspace git status/diff/file viewer state into `useWorkspaceDrawer` (`119` LOC), reducing `ChatTab.tsx` from `2,127` to `1,711` LOC.
- **Modular Chat Stylesheets (`dashboard/src/styles/chat-swarm.css`, `dashboard/src/styles/chat-workspace.css`, `dashboard/src/index.css`):**
  - Split `chat.css` (`2,839` → `1,641` LOC) by extracting `chat-swarm.css` (`569` LOC) and `chat-workspace.css` (`634` LOC) in exact cascade order.

## [0.40.8] - 2026-12-07

### Backend Chat Decomposition (Phase 1)
- **Chat Tool Schemas Extraction (`backend/router/chat_tool_schemas.py`, `chat_store.py`):**
  - Extracted native OpenAI tool JSON schemas (`MEDIA_TOOLS_SCHEMA`, `WORKSPACE_TOOLS_SCHEMA`, `MCP_DISCOVERY_TOOLS_SCHEMA`, `SKILL_DISCOVERY_TOOLS_SCHEMA`, `SWARM_TOOLS_SCHEMA`, `APPROVAL_REQUIRED_TOOLS`) into `backend/router/chat_tool_schemas.py`, re-exported on `chat_store.py` with zero import breakage (`chat_store.py` reduced from `1,473` to `1,171` LOC).
- **Built-In Tool Executor Extraction (`backend/router/chat_builtin_tools.py`, `chat_stream_runner.py`):**
  - Extracted `_handle_remember_shortcut()`, `_execute_media_tool()`, `_execute_workspace_agent_tool()`, and `execute_chat_tool_call()` (`ToolExecOutcome`) into `backend/router/chat_builtin_tools.py` (`chat_stream_runner.py` reduced from `1,271` to `903` LOC).

## [0.40.7] - 2026-12-07

### Performance Optimizations & Code Cleanups
- **Frontend Streaming Render Coalescing (`dashboard/src/hooks/useChatStream.ts`, `dashboard/src/components/chat/ChatMessageList.tsx`):**
  - Coalesced SSE `token` and `reasoning` draft updates via `requestAnimationFrame` (flushed synchronously on `meta`, `tool_call`, `done`, and unmount), capping UI commits at `<= 60 Hz`.
  - Wrapped message rows in `ChatMessageRow = memo(...)` with custom prop comparator so historical messages skip re-renders and Markdown AST re-parsing during active streaming.
- **Router → Agent HTTP Keep-Alive Pooling (`backend/router/telemetry.py`, `workspace_api.py`, `strata_api.py`, `chat_stream_runner.py`, `app.py`):**
  - Added persistent `ClusterState._agent_client` keep-alive pool (`max_connections=64`, `max_keepalive_connections=16`) initialized in `start()`, closed in `stop()`, and exposed via `ClusterState.agent_http()`.
- **SQLite `ChatStore` Tuning (`backend/router/chat_store.py`):**
  - Moved `mkdir` and `PRAGMA journal_mode=WAL` to `_init_db()`, set `synchronous=NORMAL`, `temp_store=MEMORY`, and `cache_size=-16000` in `_connect()`, and added `idx_conversations_list(deleted_at, pinned DESC, updated_at DESC)`.
- **Ruff `PERF` / `FURB` Cleanups:**
  - Applied `FURB110`, `FURB171`, and `PERF401` simplifications across `backend/`.

## [0.40.6] - 2026-12-07

### Codebase Cleanup, Deduplication & Complexity Refactor
- **Deduplication (`backend/shared/updater.py`, `backend/router/http_utils.py`):**
  - Consolidated 3 duplicated dashboard `npm ci/install --ignore-scripts` + `npm run build` blocks in `backend/shared/updater.py` into `_rebuild_dashboard_bundle()`.
  - Consolidated 7 duplicated agent-proxy HTTP error unwrapping blocks across `app.py`, `strata_api.py`, `workspace_api.py`, and `media_api.py` into `raise_for_agent_error()` / `extract_agent_error_detail()` in `backend/router/http_utils.py`.
- **Dead Code Removal & Mechanical Simplification (`dashboard/src/components/ThemeDialog.tsx`, `backend/agent/main.py`):**
  - Removed unused `ThemeSettingsButton` component, unused `_clean_storage_cache()` wrapper on `backend/agent/main.py`, and applied 10 Ruff `SIM105`/`SIM108`/`SIM300` cleanups.
- **Complexity & DI Refactor (`backend/router/chat_stream_runner.py`, `backend/router/app.py`):**
  - Extracted `_handle_remember_shortcut()`, `_execute_media_tool()`, and `_execute_workspace_agent_tool()` from `stream_chat_events()`.
  - Added `bind_router_state()` / `create_router_app()` in `backend/router/app.py` binding `config`, `cluster`, `join_tokens`, `session_tokens`, and `login_failures` to `app.state`.

## [0.40.5] - 2026-12-07

### Code-Review Hardening & Hook Lifecycle Fixes
- **Supervised Background Tasks (`backend/agent/`, `backend/router/`, `tests/test_task_supervisor_and_async_io.py`):**
  - Migrated all remaining 25 bare fire-and-forget `asyncio.create_task(...)` sites across `backend/agent/` and `backend/router/` to `spawn_bg(...)` and added an AST regression gate (`test_no_untracked_bare_create_task`).
- **Router Auth Memory Cap (`backend/router/app.py`):**
  - Pruned stale IP buckets and capped `_LOGIN_FAILURES` at `_MAX_LOGIN_TRACKED_IPS = 4096` to prevent unbounded memory growth under distributed brute-force scans.
- **React Hook Lifecycle Fixes (`dashboard/src/hooks/useSwarmSession.ts`, `dashboard/src/hooks/useChatStream.ts`):**
  - Fixed stale `swarmRuns` closure in `useSwarmSession` WebSocket `board_post` handler via `swarmRunsRef` and cleared pending pulse timers on cleanup.
  - Added unmount `abortRef.current?.abort()` cleanup and single-timer `noticeTimerRef` management in `useChatStream`.

## [0.40.4] - 2026-12-07

### Supply-Chain Hardening, Lazy Chunk Cleanup & Further Decomposition (Batch 4)
- **Updater Supply-Chain Hardening (`backend/shared/updater.py`):**
  - Added `--ignore-scripts` to `npm ci` / `npm install` during self-updates so third-party lifecycle scripts never run on cluster nodes.
- **Clean Lazy Chunks & `ChatTab.tsx` Decomposition (`dashboard/src/utils/`, `dashboard/src/hooks/useSwarmSession.ts`):**
  - Moved `useDialogLightDismiss` (`utils/dialog.ts`) and `classifyClientMcpEgress` (`utils/mcp.ts`) out of `ModelsTab.tsx` and `McpTab.tsx`, allowing all secondary tabs to split cleanly with zero static+dynamic warnings and reducing entry JS to `~220.8 kB` (`61.3 kB` gzip).
  - Extracted Swarm WebSocket, worktree, board, and agent handlers into `useSwarmSession` (`ChatTab.tsx` reduced to `2,127` LOC).
- **Agent Telemetry Poller Extraction (`backend/agent/telemetry_poller.py`):**
  - Extracted storage, LLM engine, Strata sidecar, and media engine probing helpers from `backend/agent/main.py` into `backend/agent/telemetry_poller.py`.

## [0.40.3] - 2026-12-07

### Backend Structural Modularity (Batch 3)
- **Modular Schemas Package (`backend/shared/models/`):**
  - Split monolithic `backend/shared/models.py` (`1,663` LOC) into domain sub-modules (`telemetry.py`, `chat.py`, `media.py`, `strata.py`, `platform.py`) re-exported in `__init__.py` with zero import breakage.
- **Agent & Chat Router Decomposition (`backend/agent/engine_config_routes.py`, `backend/router/chat_stream_runner.py`):**
  - Extracted engine runtime config & storage routes (`GET/POST /engine/runtime-config`, `GET /files/storage/usage`, `POST /files/storage/clean-cache`) into `backend/agent/engine_config_routes.py`.
  - Extracted SSE chat streaming, tool-round orchestration, and HITL approval runner into `backend/router/chat_stream_runner.py` (`chat_api.py` reduced from `1,738` to `602` LOC).

## [0.40.2] - 2026-12-06

### Frontend Bundle Code-Splitting & ChatTab Decomposition (Batch 2)
- **Code-Splitting & Vendor Chunking (`dashboard/vite.config.ts`, `dashboard/src/App.tsx`):**
  - Added `React.lazy` + `<Suspense>` lazy-loading for `MediaTab`, `ModelsTab`, `McpTab`, `SkillsTab`, and `SettingsDialog`, plus `manualChunks` (`vendor-react`, `vendor-markdown`, `vendor-icons`) reducing the initial entry JS chunk from `860.40 kB` to `~292 kB` (`< 80 kB` gzip) with zero `> 500 kB` Vite warnings.
- **`ChatTab.tsx` Decomposition (`dashboard/src/hooks/useChatStream.ts`, `dashboard/src/components/chat/ChatToolbar.tsx`):**
  - Extracted SSE chat streaming, slash-command routing, approval resolution, and abort handling into `useChatStream`, and extracted the chat workspace header/controls into `ChatToolbar`, reducing `ChatTab.tsx` from `3,019` to `2,351` LOC.

## [0.40.1] - 2026-12-06

### CI Hardening, Task Supervision & Non-Blocking Async
- **Frontend Unit Suite & Isolated Chromium E2E (`dashboard/`, `tests/test_ui_e2e.py`, `.github/workflows/ci.yml`):**
  - Added Vitest + `jsdom` unit tests (`npm test`, wired into `preflight.sh` and CI) and split the monolithic Chromium E2E test into 3 isolated tests using `_chromium_session()`.
- **Tracked Background Task Supervision (`backend/shared/tasks.py`):**
  - Added `TaskSupervisor` (`default_supervisor` / `spawn_bg`) retaining strong task references, logging unhandled background exceptions, and draining pending tasks cleanly during router & agent lifespan shutdown.
- **Non-Blocking Async & Container Hardening (`backend/router/settings_api.py`, `backend/agent/jeveration_routes.py`, `Dockerfile`):**
  - Offloaded remaining direct `read_text`/`write_text` calls inside `async def` to `asyncio.to_thread` (enforced by AST test) and hardened `Dockerfile` with non-root `USER splitch`, pinned `uv:0.6.14`, `npm ci --ignore-scripts`, and `HEALTHCHECK`.

## [0.40.0] - 2026-12-06

### Deterministic Rules Loaded & Runtime Guardrails Proof
- **Prompt Rule Discovery & Audit (`backend/shared/models.py`, `backend/router/chat_context.py`, `backend/router/chat_api.py`):**
  - Auto-discovers and injects workspace `AGENTS.md` / `.splitch/rules.md` alongside Global User Rules and Session System Prompt, computing token estimates and short SHA-256 hashes.
  - Added `GET /api/chat/rules/audit` (`RulesAuditSnapshot`) and emitted `rules_audit` in turn SSE `meta` + persisted `assistant_meta` with live `blocked_count` and `verified_edits` runtime enforcement counters.
- **Chat UI (`dashboard/src/components/chat/RulesGuardPopover.tsx`, `ChatTab.tsx`, `ChatMessageList.tsx`, `chat.css`):**
  - Added a calm `ShieldCheck` **`Rules (N)`** toolbar button & popover showing exact injected rule sources (`#sha256`, tokens, preview) and deterministic runtime guardrails (`Workspace Sandbox`, `Plan Mode Read-Only`, `HITL Approvals`, `Shell Guard`, `Post-Edit Verification`), plus a compact assistant footer audit badge.

## [0.39.2] - 2026-12-06

### Security Hardening Batch
- **`.git` Sandbox Escape & Host Git Isolation (`backend/agent/tools.py`, `backend/agent/workspace_git.py`):**
  - Mounted `.git/` read-only (`--ro-bind`) inside Linux `bwrap`, blocked `write_file`/`edit_file` writes into `.git/**`, and hardened host `_run_git` with `-c core.fsmonitor=false -c core.hooksPath=/dev/null` and `/dev/null` global/system git config env vars.
- **`bwrap` PID / IPC / UTS Namespace & Capability Drop (`backend/agent/tools.py`):**
  - Added `--unshare-pid --unshare-ipc --unshare-uts --cap-drop ALL` to `bwrap` execution and probe commands.
- **Zero-Click Exfiltration & SSRF Hardening (`backend/agent/tools.py`, `backend/router/web_search.py`, `backend/router/chat_context.py`, `backend/router/chat_api.py`):**
  - Added sensitive-file denylist (`.env*`, `*.pem`, `*.key`, `id_rsa*`, `id_ed25519*`, `.master.key`, `secrets.enc`, etc.) and 4 MiB streaming line-slice cap to `read_file`.
  - Replaced `follow_redirects=True` in `execute_web_fetch` with manual per-hop redirect SSRF validation + 200 KB streaming byte cap, and taint-gated `web_fetch` approval after local file reads or when URLs contain query strings.
- **`turbo_safe` & Denylist Hardening (`backend/router/chat_context.py`):**
  - Rejected shell metacharacters (`;`, `&&`, `||`, `|`, `$(`, `` ` ``, redirections) and dangerous flags (`rg --pre`, `pytest -p`, `git -c`, `find -exec`, `python -c`) in `turbo_safe`, and normalized whitespace/flag-order (`rm -fr`) in denylist matching.
- **WebSocket Guards, Right-to-Left `X-Forwarded-For` & Dead Wildcard Removal (`backend/router/app.py`, `backend/shared/secrets.py`):**
  - Enforced `is_allowed_host_header` and `Origin` checks on `/ws/status` and `/ws/swarm/{run_id}`, walked `X-Forwarded-For` right-to-left skipping `trusted_proxies`, and removed unused `ANY:*` signature verification.

## [0.39.1] - 2026-12-06

### Antigravity-Style Live Execution Steps Checklist
- **`AgentStepsBar` Visual & Ergonomic Polish (`dashboard/src/components/chat/AgentStepsBar.tsx`, `dashboard/src/styles/chat.css`):**
  - Auto-expands the live checklist card whenever an `in_progress` step is active (while remaining collapsible via the header toggle).
  - Styled completed (`done`) steps with dimmed typography, active (`in_progress`) steps with bright primary text and an animated 2×2 pulsing SVG dot-grid indicator (`prefers-reduced-motion` aware), and removed redundant right-hand status text labels.

## [0.39.0] - 2026-12-06

### Benchmarking, KV-Cache Persistence, Model Compare & Wiki Sync
- **True-Streaming `/api/bench/run` (`backend/shared/bench.py`, `backend/router/app.py`):**
  - Added `StreamingASGITransport` to stream ASGI SSE chunks incrementally instead of buffering the full response, fixing the `duration_ms - ttft_ms = 1 ms` artifact (`96000.0 tok/s`) and separating `usage.completion_tokens` from streamed chunk counting.
  - Added `1x | 2x | 4x` concurrency presets and a `Multi-Node (coder + fast)` quick-select button in `BenchmarksPane.tsx`.
- **KV-Cache Prefix Persistence (`backend/router/chat_api.py`):**
  - Lowered default auto-save threshold to `1024` prompt tokens (configurable via `SPLITCH_KV_SAVE_MIN_TOKENS`) and recorded `kv_save_scheduled: true` in assistant message metadata.
- **1-Click Split-Pane Model Compare (`dashboard/src/components/ChatTab.tsx`):**
  - Added a **Compare** action beside `Single | Split | Tile` that switches to Split mode with two distinct models/nodes (`coder` vs `fast`) and enables `Broadcast` in one click.
- **Documentation & Distribution (`docs/wiki/Benchmarks.md`, `scripts/sync-wiki.sh`):**
  - Published live `v0.38.0` multi-node cluster benchmarks in `docs/wiki/Benchmarks.md` and `README.md`, and added `scripts/sync-wiki.sh` for GitHub Wiki synchronization.

## [0.38.0] - 2026-12-06

### UI/UX & Ergonomics Overhaul
- **Single-Row Toolbar & `Controls` Popover (`dashboard/src/components/ChatTab.tsx`, `dashboard/src/styles/chat.css`):**
  - Consolidated `Tools`, `Swarm`, `Auto-Approve`, and `Export Markdown` into a compact **`Controls`** popover so `.chat-toolbar` stays single-row and uncluttered.
  - Auto-collapses the left sidebar on viewports `< 1500px` when switching to `Split` or `Tile` so every pane retains comfortable reading width.
- **Symmetrical Peer Split/Tile Panes & Markdown Rendering (`dashboard/src/components/chat/SecondaryChatPane.tsx`, `ChatTab.tsx`):**
  - Added `ReactMarkdown` + `remarkGfm` rendering to `SecondaryChatPane`, upgraded its header to a clean 2-row layout (eliminating truncated dropdowns), and added a matching `.chat-pane-primary__head` on Pane 0 when `Split` or `Tile` is active.
- **Artifact Drawer Proportions, 3-Tier Surfaces & Calm Status Pill (`ArtifactPane.tsx`, `App.tsx`, `chat.css`):**
  - Fixed `.artifact-approval-bar` flex-wrap + `minWidth: 0` so `Request Changes` never clips, constrained `ArtifactPane` default width to `400px` with refined markdown heading scale (`1.15rem` h1), centered `780px` reading canvas in `Single` mode, and added a 2.5s `CONNECTING` WebSocket grace period before showing `RECONNECTING`.
- **Flagship Screenshot Refresh (`scripts/capture-screenshots.py`, `docs/assets/screenshots/`):**
  - Added `/ws/status` WebSocket support in `capture-screenshots.py` and refreshed `chat-preview.png`, `workspace-git.png`, and `settings-agent.png` at `1440×900`.

## [0.37.4] - 2026-12-06

### Security & Polish
- **MCP `env` Signing & Dangerous Env Denylist (`backend/router/chat_mcp.py`, `backend/agent/main.py`, `backend/shared/mcp_stdio.py`):**
  - Included `env` in the signed `/mcp/execute` approval payload and filtered dangerous loader/runtime variables (`LD_*`, `DYLD_*`, `PYTHON*`, `BASH_FUNC_*`, `PATH`, `NODE_OPTIONS`, `ENV`, `BASH_ENV`, `SPLITCH_AGENT_TOKEN`, `SPLITCH_API_KEY`) in `build_stdio_mcp_env()`.
- **Oldest-Only `NonceReplayCache` Eviction & Sliding Session TTL (`backend/shared/security.py`, `backend/router/app.py`):**
  - Fixed `NonceReplayCache.seen_or_record()` to check existing keys first and evict only the oldest entry at capacity instead of `.clear()`, preventing burst approvals from wiping active nonces.
  - Added sliding 24h TTL refresh on valid UI session reads in `_verify_session_token()`.
- **Role Detection & Container Zombie Check (`dashboard/src/components/chat/chatHelpers.ts`, `tests/test_security.py`):**
  - Updated `inferRolePresetId()` to match exact `systemPrompt` strings instead of label prefix slicing, and added `/proc/<pid>/status` `State: Z` zombie handling in `test_run_command_process_group_kill_and_output_cap`.

## [0.37.3] - 2026-12-06

### Security & Hardening
- **Fail-Closed Approval Nonces (`backend/shared/security.py`, `backend/shared/secrets.py`):**
  - `verify_tool_approval()` and `verify_tool_approval_ed25519()` now reject empty nonces whenever `replay_cache` is active.
- **Signed Approval Gate on `/mcp/execute` (`backend/agent/main.py`, `backend/router/chat_mcp.py`):**
  - Extracted `_require_tool_approval()` and enforced router-signed Ed25519/HMAC approval headers on `/mcp/execute`, matching `/tools/execute`.
- **Random Revocable UI Session Tokens & Tightened CORS (`backend/router/app.py`):**
  - Replaced static HMAC session cookie with random `secrets.token_urlsafe(32)` per-session tokens with 24h TTL and server-side revocation on `/api/auth/logout`.
  - Restricted CORS to explicit router origin(s) (plus `:5173` only when `SPLITCH_DEV_CORS=1`) instead of any `localhost:<port>`.
- **Pytest Host Guard & OpenAPI / Preflight Cleanup (`backend/shared/security.py`, `backend/agent/*_routes.py`, `scripts/preflight.sh`):**
  - `is_loopback_host()` and `is_allowed_host_header()` now require `"pytest" in sys.modules` in addition to `PYTEST_CURRENT_TEST`.
  - Marked internal agent proxy routes `include_in_schema=False` (eliminating duplicate FastAPI `operation_id` warnings) and added duplicate `CHANGELOG.md` release heading detection to `scripts/preflight.sh`.

## [0.37.2] - 2026-12-06

### Features
- **Per-Pane Role Assignment in Split / Tile Chat (`dashboard/src/components/chat/chatHelpers.ts`, `SecondaryChatPane.tsx`, `ChatTab.tsx`):**
  - Added `ROLE_PRESETS` (`Default`, `Architect`, `Coder`, `Reviewer`, `Debugger`, `Researcher`) and per-pane **Role** selectors on both `SecondaryChatPane` and the primary pane when in `Split` or `Tile` mode, persisting each pane's `[Role: ...]` system prompt across Broadcast and independent turns.

## [0.37.1] - 2026-12-06

### Fixes & Hardening
- **Canonical Swarm File-Lock Paths (`backend/router/swarm.py`, `tests/test_swarm.py`):**
  - Updated `SwarmManager._norm_lock_path()` to normalize paths via `posixpath.normpath` (and `Path.resolve()` when `workspace_root` is provided), blocking lock-key bypasses via aliased paths such as `src/../README.md` vs `README.md`.
- **README Release Pin Parity (`README.md`, `scripts/bump-version.sh`, `scripts/preflight.sh`):**
  - Updated pinned `README.md` install snippets from `v0.26.0` to `v0.37.1`, wired `README.md` release pin updates into `scripts/bump-version.sh`, and added a stale-pin check in `scripts/preflight.sh` gate 1b.

## [0.37.0] - 2026-12-06

### Features (Independent Multi-Pane Chat & Same-GPU Multi-Agent Fit)
- **Independent Multi-Pane Chat (`dashboard/src/components/chat/SecondaryChatPane.tsx`, `ChatTab.tsx`, `dashboard/src/styles/chat.css`):**
  - Added an always-visible **`Single | Split | Tile`** layout toggle in the chat header (1, 2 side-by-side, or 2×2 up to 4 independent conversations/models/nodes) even without an active swarm.
  - Added per-pane conversation, model, and node selectors in `SecondaryChatPane` plus a **Broadcast** toggle to dispatch prompts simultaneously across all open panes (including all panes targeting the same model/GPU).
- **Same-GPU Multi-Agent Fit & Slot Admission (`backend/router/telemetry.py`, `backend/router/policy.py`, `backend/router/swarm.py`, `backend/router/chat_api.py`):**
  - Added `ClusterState.acquire_gpu_slot()` / `release_gpu_slot()` tracking `active_model_slots` and `reserved_vram_mb` per `(node_id, model)`.
  - Multiple concurrent chats or swarm workers targeting the same loaded/reserved model co-locate on the same GPU with zero extra VRAM reservation; different unloaded models co-locate on the same GPU when `vram_free_mb - pending_other` fits, spilling to secondary nodes only when VRAM would overflow.

## [0.36.1] - 2026-12-06

### Improvements
- **System Prompt Session State & Commands Awareness (`backend/router/chat_context.py`):**
  - `prepare_chat_turn()` now injects a compact 2-line `Session State` (`mode`, `tools`, `swarm`, `web`, `memory`, `auto_compact`, `node`) and `User Commands & Mentions` (`/plan`, `/build`, `/compact`, `/remember`, `/swarm`, `/web`, `/clear`, `/<skill-id>`, `@file`, `@artifact`, `@git-diff`, `@git-status`, `@worker`) header into the stable system prompt prefix.

## [0.36.0] - 2026-12-06

### Features (@ Mentions, / Actions & Skills, Git Graph & Multi-Agent Split UI)
- **`@` Mentions & `/` Actions / Skills Palette (`dashboard/src/components/chat/ComposerPopover.tsx`, `ChatComposer.tsx`, `ChatTab.tsx`, `backend/router/chat_context.py`):**
  - Added keyboard-navigable `ComposerPopover` for `/` built-in actions (`/plan`, `/build`, `/compact`, `/remember`, `/swarm`, `/web`, `/clear`) and installed `/<skill-id>` one-shot skill invocation (`invoke_skills`).
  - Added `@` inline autocomplete for workspace files (`GET /api/nodes/{node_id}/workspace/files`), conversation artifacts, `@git-diff` / `@git-status`, and active swarm workers, with removable context chips and deduplicated 8 KB/item (24 KB total) server-side injection in `prepare_chat_turn()`.
- **VS Code-Style Source Control Git Graph (`dashboard/src/components/chat/GitGraphSection.tsx`, `WorkspaceExplorer.tsx`, `backend/agent/workspace_git.py`, `backend/router/workspace_api.py`):**
  - Added `GET /api/nodes/{node_id}/git/graph`, `GET /api/nodes/{node_id}/git/commit`, and `POST /api/nodes/{node_id}/git/sync` (`fetch`, `pull`, `push`).
  - Added collapsible **Graph** section with Fetch/Pull/Push/Refresh actions, multi-lane SVG commit rail, `HEAD`/branch/remote/tag badges, and click-to-inspect commit details & diff.
- **Multi-Agent Split UI (`dashboard/src/components/ChatTab.tsx`, `dashboard/src/styles/chat.css`):**
  - Extended `swarmLayout` to `"single" | "split" | "tile"` with a **Single | Split | Tile** header control, docking `SwarmTileGrid` beside the Coordinator thread with a resizable `.chat-splitter` drag handle.

## [0.35.0] - 2026-12-06

### Features (Plans, Artifacts & Step Checklist Phase 2)
- **Read-Only Plan Mode Enforcement (`backend/router/chat_context.py`, `backend/router/chat_api.py`):**
  - When `agent_mode == "plan"`, `prepare_chat_turn()` strips mutating tools (`write_file`, `edit_file`, `run_command`) and injects a read-only planning instruction; `send_chat()` also rejects forced mutating tool calls server-side before HITL approval.
- **Approval & Inline Revision Gate (`backend/router/chat_api.py`, `backend/router/chat_store.py`, `docs/wiki/API-Reference.md`):**
  - Added `POST /api/chat/conversations/{conv_id}/artifacts/{art_id}/approve` (marks artifact `approved`, flips `agent_mode` to `"build"`, publishes approved plan to `swarm_posts` when `swarm_enabled=True`).
  - Added `POST /api/chat/conversations/{conv_id}/artifacts/{art_id}/comment` (formats inline revision feedback while staying in `plan` mode).
- **Plan / Build Toggle & Artifact Approval UI (`dashboard/src/components/chat/ChatComposer.tsx`, `ArtifactPane.tsx`, `ChatTab.tsx`):**
  - Added **Plan | Build** segmented mode switcher in `ChatComposer` + `/plan` slash command shortcut.
  - Added sticky **Awaiting Approval** footer in `ArtifactPane` with **Approve & Execute** and **Request Changes** input.

## [0.34.0] - 2026-12-06

### Features (Plans, Artifacts & Step Checklist Phase 1)
- **Persistent Versioned Artifacts & Step Checklist (`backend/router/chat_store.py`, `backend/shared/models.py`, `dashboard/src/types.ts`):**
  - Added `artifacts` and `artifact_versions` SQLite tables (WAL mode) plus `agent_mode` (`"plan" | "build"`) and `steps_json` on `conversations`.
  - Added `ArtifactRecord`, `ArtifactVersionRecord`, `ArtifactUpdateRequest`, and `AgentStepItem` mirrored across Pydantic and TypeScript.
- **Native Agent Tools, Compaction Anchoring & REST API (`backend/router/chat_context.py`, `backend/router/chat_api.py`, `docs/wiki/API-Reference.md`):**
  - Added `write_artifact` (`artifact_updated` SSE + `request_approval` clean turn pause) and `update_steps` (`steps_updated` SSE).
  - `prepare_chat_turn()` now anchors `<active_plan>` (up to 4,000 chars) and `<current_steps>` across context compaction.
  - Added `GET /api/chat/conversations/{conv_id}/artifacts`, `.../versions`, `PATCH`/`DELETE .../artifacts/{art_id}`, and `GET .../export` (YAML-frontmatter `.md` or `.html`).
- **Rich Artifact Pane & Live Step Checklist UI (`dashboard/src/components/chat/ArtifactPane.tsx`, `AgentStepsBar.tsx`, `ChatTab.tsx`):**
  - Added `ArtifactPane` with kind filtering, version selector (`v1`, `v2`, …), inline line-diff toggle (`Diff v(n-1)→v(n)`), Markdown/HTML/Code/Diagram views, inline edit, Copy, and Export.
  - Added collapsible `AgentStepsBar` pinned directly above `ChatComposer`.

## [0.33.0] - 2026-12-06

### Features (Multi-Agent Swarm Sync & Tiled UI Phase B)
- **Advisory Per-File Write Locks (`backend/router/swarm.py`, `dashboard/src/components/chat/SwarmTile.tsx`):**
  - Added run-scoped `file_locks` in `SwarmManager`: `shared` workers acquire locks before `write_file`/`edit_file`, conflicting peers receive deterministic `[LOCK CONFLICT]` errors, `release_lock` tool unlocks explicitly, and locks auto-release on worker completion/cancellation.
  - Surfaced `held_locks` lock badges and `worktree` badges on `SwarmTile`.
- **Git Worktree Isolation & Aggregated Merge Review (`backend/agent/workspace_git.py`, `backend/agent/main.py`, `backend/router/chat_api.py`, `dashboard/src/components/chat/SwarmMergeBar.tsx`):**
  - Added `workspace_mode="worktree"` on `spawn_agent` / `SwarmManager.spawn_worker()`, creating isolated `.splitch-worktrees/<agent_id>` worktrees via `POST /workspace/worktree/create`, `GET /workspace/worktree/diff`, `POST /workspace/worktree/merge` (with conflict detection & clean abort), and `DELETE /workspace/worktree/{agent_id}`.
  - Added router aggregation `GET /api/chat/swarm/{run_id}/worktrees` (with cross-worker overlap detection), `POST .../merge`, `DELETE .../worktrees/{agent_id}`, and `SwarmMergeBar.tsx` (**Merge Worker** / **Discard Worktree** + per-file diff review).

## [0.32.1] - 2026-12-06

### Bug Fix
- **Swarm `wait_agents` / `steer_agent` Race Fix (`backend/router/swarm.py`):** Transition `waiting` workers to `running` immediately in `steer_agent()` before enqueuing the wake message, and loop `wait_agents()` until all target workers reach a settled state so peer `@mention` wakes are never missed on Linux/macOS CI runners.

## [0.32.0] - 2026-12-06

### Features (Multi-Agent Swarm Sync & Tiled UI Phase A)
- **Persistent Swarm Blackboard & DAG Barrier (`backend/router/chat_store.py`, `backend/router/swarm.py`, `backend/shared/models.py`):**
  - Added `swarm_posts` SQLite table (`update`, `artifact`, `decision`, `blocker`, `handoff`) and `depends_on` / `held_locks` fields on `SwarmAgentRecord`.
  - Workers with `depends_on` start in `blocked` status until dependency peers reach `done`/`waiting`, then automatically receive peers' `artifact`/`handoff`/`decision` board posts on unblock.
  - Added native `board_post` and `board_read` tools, `@mention` wake for `waiting` (`keep_alive`) workers, and per-node concurrency semaphores.
- **Steerable Workers & Multiplexed WebSocket (`backend/router/chat_api.py`, `backend/router/app.py`, `docs/wiki/API-Reference.md`):**
  - Added `POST /api/chat/swarm/{run_id}/agents/{agent_id}/message` for direct worker steering, `GET`/`POST /api/chat/swarm/{run_id}/board`, and authenticated `WS /ws/swarm/{run_id}` (initial `snapshot` + live `token`, `reasoning`, `tool_call`, `tool_result`, `board_post`, `agent_state` frames).
- **Tiled Multi-Agent UI (`dashboard/src/components/chat/SwarmTileGrid.tsx`, `SwarmTile.tsx`, `ChatTab.tsx`):**
  - Added **Tile Grid** switcher in Chat header with responsive multi-tile layout, **Swarm Coordinator** board feed + `@all`/`@role` broadcast composer, DAG dependency chips, per-tile **Maximize / Restore**, live WS stream, and direct per-worker steering composers.

## [0.31.0] - 2026-12-06

### Features (Long-Term Context & Memory Phase 3)
- **Background `fast`-Node Distillation (`backend/router/memory_distiller.py`, `backend/router/chat_context.py`, `backend/router/chat_api.py`):**
  - Added `distill_conversation()` and debounced `MemoryDistillScheduler` (`>= 4` new messages, `>= 45s` idle, plus pre-compaction hook in `run_compaction()`) targeting Splitch's `fast` alias (`memory_extract_model`).
  - Enforces `confidence >= 0.70`, max 3 atomic items per pass, secret redaction (`redact_secrets`), cosine dedupe (`>= 0.88`), and `supersedes_id` contradiction replacement.
- **File-Pinned Institutional Memory (`backend/router/memory_store.py`, `backend/router/chat_api.py`):**
  - Added `MemoryStore.search_by_file_ref()` and automatic `[FILE MEMORY]` footers on `read_file`, `edit_file`, and `write_file` tool results (deduplicated per turn via `seen_file_memories`).
- **Hygiene, Stale Purge & Settings Controls (`backend/router/memory_api.py`, `dashboard/src/components/chat/MemoryDrawer.tsx`, `AgentChatSettingsPane.tsx`, `SettingsDialog.tsx`):**
  - Added `source` (`user | agent | auto_distill`), 60-day unused `auto_distill` decay, `GET /api/memories?stale_only=true`, `DELETE /api/memories/stale`, `POST /api/memories/export-markdown`, and **Unused / Stale** + **Purge Stale** UI controls.
  - Added live `memory_auto_extract`, `memory_extract_model`, and `memory_max_recall_tokens` settings across config, API, and **Settings -> Agent & Chat**.

## [0.30.0] - 2026-12-06

### Features (Long-Term Context & Memory Phase 2)
- **Hybrid Vector + FTS5 Recall & Cosine Deduplication (`backend/router/memory_store.py`, `backend/router/memory_api.py`):**
  - Added `memory_embeddings` table (`float32` packed BLOBs with `ON DELETE CASCADE`) and `compute_embedding()` routing through Splitch's `embed` alias (`/v1/embeddings`) with 2.5s timeout and graceful FTS5-only fallback.
  - Implemented Reciprocal Rank Fusion (`hybrid_search`: `0.45 * rrf_fts + 0.45 * rrf_vec + 0.10 * decay`) and `add_or_merge_memory()` (cosine `>= 0.88` in same scope/kind merges in place).
- **Automatic Pre-Turn Recall & `memory_recalled` SSE (`backend/router/chat_context.py`, `backend/router/chat_api.py`):**
  - `prepare_chat_turn()` now auto-recalls top non-core memories (`<= 3200` chars / ~800 tokens) into `<recalled_memory>` and emits `memory_recalled` SSE events; `memory_search` and `memory_save` tools also use hybrid search and cosine dedupe.
- **Memory Inspector UI & Message Capture (`dashboard/src/components/chat/MemoryDrawer.tsx`, `ChatDialogs.tsx`, `ChatMessageList.tsx`, `ChatTab.tsx`):**
  - Added a **Long-Term Memory** tab inside **Context & Memory** with live hybrid search, scope/kind filters, inline add/edit/delete, 1-click **Promote** (`chat -> project -> global`), `.md` export, and per-chat `memory_mode` selector (`Read + Write | Read-Only | Off`).
  - Added a **Save to Memory** action button on assistant message bubbles and `memory_recalled` status toast.

## [0.29.1] - 2026-12-06

### Bug Fix & CI Parity Gates
- **Agent Model Delete Refresh Lifecycle (`backend/agent/main.py`):** Routed `delete_model_file()`'s background `_refresh_engine_model_index()` through `state.schedule_poll(_refresh_engine_model_index)` so lifespan teardown cancels `state._refresh_task` cleanly on `macos-latest`.
- **Docs, OpenAPI Route & Config Parity Gate (`scripts/preflight.sh`, `.github/workflows/ci.yml`, `docs/wiki/API-Reference.md`, `splitch.example.toml`):** Enforced full OpenAPI route coverage in `docs/wiki/API-Reference.md` and `SplitchConfig` field coverage in `splitch.example.toml` / `Configuration-and-Routing.md` across both local preflight and GitHub CI.

## [0.29.0] - 2026-12-06

### Features (Long-Term Context & Memory Phase 1)
- **SQLite WAL + FTS5 Long-Term Memory Store (`backend/router/memory_store.py`, `backend/router/memory_api.py`, `backend/shared/models.py`, `dashboard/src/types.ts`):**
  - Added `memories` and `memories_fts` (Porter-stemmed FTS5 with `AFTER INSERT/UPDATE/DELETE` triggers) in `chats.db` with automatic secret redaction (`sk-`, `ghp_`, `hf_`, `ed25519:`, `Bearer`, PEM private keys) and safe FTS5 query sanitization.
  - Added `/api/memories` CRUD, FTS5 search, and Markdown export (`GET /api/memories/export`).
- **Core Memory Injection, Native Memory Tools & `/remember` (`backend/router/chat_context.py`, `backend/router/chat_api.py`, `backend/router/chat_store.py`):**
  - Added per-conversation `memory_mode` (`"off" | "read_only" | "read_write"`), `<core_memory>` prompt injection scoped to `global`, `project:<ws_key>`, and `chat:<conv_id>`, and native `memory_search`, `memory_save`, and `memory_forget` tools.
  - Added `/remember <fact>` and `/remember global <fact>` chat shortcuts that persist directly to `core` memory without an upstream LLM round-trip.
- **Structured 5-Section Compaction (`backend/router/chat_context.py`):**
  - Upgraded `run_compaction()` to output `Active Goal`, `Confirmed Facts & Paths`, `Failed Approaches (DO NOT RETRY)`, `Files Modified / Inspected`, and `Open Next Steps`, preserving prior `Failed Approaches` across repeated compactions.

## [0.28.0] - 2026-12-04

### Features & Reliability
- **Multi-Part (Sharded) GGUF Support (`backend/router/models_api.py`, `backend/agent/downloads.py`, `backend/agent/main.py`, `backend/shared/models.py`, `dashboard/src/components/ModelsTab.tsx`, `dashboard/src/types.ts`):**
  - Grouped `*-00001-of-0000N.gguf` split GGUFs into single logical entries in HF search and local node inventory with summed total sizes for accurate VRAM/RAM/Strata fit checks.
  - Pulling any shard now downloads the complete `00001..N` shard set atomically with combined progress tracking, flags incomplete shard sets (`Incomplete (X/N shards)`), disables loading incomplete sets, and deletes all sibling shards together.
- **Exec-Node MCP Proxying (`backend/shared/mcp_stdio.py`, `backend/agent/main.py`, `backend/router/chat_mcp.py`, `backend/router/chat_context.py`, `backend/router/chat_api.py`):**
  - Added authenticated `POST /mcp/execute` on `splitch-agent` and routed local `stdio` MCP servers (such as `graphify`) through `conv.exec_node` so `GRAPHIFY_WORKSPACE` and working directory resolve on the execution node's filesystem rather than the router host.
- **Agent Loop Guard, Sandbox Visibility & Sticky `auto` Routing (`backend/router/chat_api.py`, `backend/router/chat_context.py`, `backend/agent/tools.py`):**
  - Added a per-turn `(tool_name, args)` repetition circuit breaker (`[LOOP GUARD]`) that short-circuits identical repeated calls and strips `tools` after 2 consecutive guard triggers to force a clean text response.
  - Surfaced active `bwrap`/`seatbelt` sandbox constraints (`--unshare-net`, masked `$HOME`) in the Agent Chat system prompt and network-failure shell diagnostics.
  - Added sticky `auto` routing so conversations that escalated to `heavy` stay on `heavy` (with normal failover) across short follow-ups like `"Continue"`.

## [0.27.2] - 2026-12-01

### Bug Fix & CI Hardening
- **Agent Poll Lifecycle Guard (`backend/agent/main.py`):** Added `AgentState.schedule_poll()` and cleared `state._refresh_task`, `state._task`, and `state.client` on lifespan shutdown so `POST /files/storage/clean-cache` and `POST /engine/runtime-config` do not spawn orphaned `poll_once()` tasks when lifespan is inactive (fixing a `faulthandler` teardown hang on `macos-latest`).
- **CI Security Hardening (`.github/workflows/ci.yml`):** Removed the self-hosted macOS runner in favor of GitHub-hosted `macos-latest` (`timeout-minutes: 30`) and pinned third-party GitHub Actions (`checkout`, `setup-uv`, `setup-node`, `setup-chrome`) by commit SHA.

## [0.27.1] - 2026-12-01

### Bug Fix & CI Gate
- **Windows `shlex.quote` Assertion Fix (`tests/test_kv_paging.py`):** Used `shlex.quote(expected_kv_dir)` in `test_strip_llama_managed_flags_and_apply_runtime_config` so backslash paths on `windows-latest` match `_apply_engine_runtime_config()`'s `shlex.quote` output.
- **`dev`-First Cross-Platform CI Gate (`.github/workflows/ci.yml`, `AGENTS.md`):** Triggered `Splitch CI` on `push` to `dev` in addition to `main` and codified the `dev`-first CI verification gate in `AGENTS.md` §1 so all 4 runners (`Linux`, `Headless Chromium`, `macos-latest`, `windows-latest`) must pass on `dev` before fast-forwarding `main` or tagging `vX.Y.Z`.

## [0.27.0] - 2026-12-01

### Features
- **Tiered KV-Prefix Paging & Instant Post-Eviction Resume (`backend/agent/kv_routes.py`, `backend/router/kv_api.py`, `backend/router/chat_api.py`, `backend/router/telemetry.py`, `backend/agent/strata_routes.py`, `dashboard/src/components/settings/NodesProvisionPane.tsx`):**
  - Added `/kv/status`, `/kv/save`, `/kv/restore`, `DELETE /kv/entries/{key}`, and `/kv/clear` on `splitch-agent` (plus router `/api/kv/*` control-plane endpoints) wrapping `llama-server`'s `/slots/{id}?action=save|restore` (`--slot-save-path`) with strict key validation, model-affinity guards, and bounded LRU disk eviction (`SPLITCH_KV_BUDGET_BYTES`, default `16 GiB`).
  - Added automatic pre-eviction slot snapshotting (`evict_<model>_slot0.kv`) before VRAM unload in both `evict_primary_engine_models` (Jeveration/Strata/Media Studio) and `ClusterState._auto_evict_loaded_models` (`yield_on_gaming`).
  - Wired automatic conversation-switch save/restore and post-eviction KV restore into `chat_api.py` (pinning `cache_prompt=True`, `id_slot=0`, emitting `kv_cache` metadata, and background-saving long conversations `>= 2048` prompt tokens).
  - Exposed `--slot-save-path` (`kv_paging_enabled`) and `--cache-ram` (`cache_ram_mib`) controls plus live KV prefix count, size, restore timings, and Clear KV Snapshots button in **Settings → Nodes & Provisioning**.

## [0.26.6] - 2026-11-27

### Bug Fix & CI
- **Respect `HF_ENDPOINT` in Downloads & Fix Cross-Platform CI (`backend/agent/downloads.py`, `tests/test_jeveration.py`, `tests/test_refactor_parity.py`):** Honored `HF_ENDPOINT` in `run_hf_download()` and `run_hf_mlx_download()`, routed `test_agent_jeveration_pull_weights_creates_download_jobs` to a local loopback HTTP server and polled `_pull_all()` to completion (preventing 6.5 GB background Hugging Face downloads that caused `macos-latest` CI timeouts), created a native `strata.cmd` shim on `win32` in `test_agent_mounted_media_and_strata_routes`, and skipped the 2 POSIX-shebang fake-venv tests on `win32`.

## [0.26.5] - 2026-11-27

### Bug Fix & Verification
- **Prevent `yield_on_gaming` Auto-Eviction of Jeveration (`backend/shared/gpu_probe.py`, `backend/agent/main.py`):** Added `jeveration`, `jeveration_worker`, and `comfyui` to `LLM_PROCESS_TOKENS`, added `psutil` cmdline inspection for `python` GPU processes in `parse_nvidia_pmon()`, and threaded live `managed_pids` (`sd_proc`, `strata_proc`, `jev_proc`) from `AgentState.poll_once()` into `collect_all_gpus()` so Jeveration's VRAM is never misclassified as external gaming VRAM and auto-killed upon load.
- **Strict Verifier Contract & Headless Chromium Media Studio E2E (`AGENTS.md`, `tests/test_ui_e2e.py`, `tests/test_jeveration.py`):** Codified mandatory route coverage, background-task completion checks, real subprocess lifecycle tests, Chromium E2E assertions, and active live smoke testing in `AGENTS.md` §4, and added real Chromium E2E coverage for Media Studio's Jeveration loading → ready transition and decluttered form.

## [0.26.4] - 2026-11-27

### Bug Fix & UX
- **Jeveration Non-Blocking Startup & Log Capture (`backend/agent/jeveration_routes.py`, `tests/test_jeveration.py`):** Redirected `jeveration_worker.py` stdout/stderr to `<weights_dir>/jeveration-worker.log` instead of undrained OS pipes, capped startup wait at 5s so cold model/HF loads return `running=True, healthy=False` without stalling, and captured the log tail on early exit.
- **Focused Media Studio UI (`dashboard/src/components/MediaTab.tsx`):** Auto-collapsed `Engines & Models` when an engine is ready or loading, updated header/card status pills (`JEVERATION :8084` / `Loading pipeline…`), enabled 1.5s polling while Jeveration is loading, and hid irrelevant diffusion/ComfyUI controls (`Model`, `Negative Prompt`, `Aspect Ratio`, `Width`, `Height`, `Steps`, `CFG Scale`, `ComfyUI Workflow JSON`) when `Instant 1-Pass (Jeveration)` is active.

## [0.26.3] - 2026-11-27

### Bug Fix
- **Jeveration `pull-weights` Argument Fix (`backend/agent/jeveration_routes.py`, `tests/test_jeveration.py`):** Fixed `run_hf_download(...)` call arguments in `pull_jeveration_weights()` (`storage_path`, `refresh_engine_cb`, `poll_once_cb`, `hf_token_override`) after `m.HF_ENDPOINT` `AttributeError`, and added `test_agent_jeveration_pull_weights_creates_download_jobs`.

## [0.26.2] - 2026-11-27

### Bug Fix
- **Jeveration `pull-weights` 500 Fix (`backend/agent/jeveration_routes.py`):** Changed `DownloadJob(..., status="queued")` to `status="downloading"` (matching `DownloadJob`'s `Literal["downloading", "completed", "failed"]` schema) to eliminate the Pydantic `ValidationError` on `POST /jeveration/pull-weights`.

## [0.26.1] - 2026-11-27

### Bug Fix
- **Jeveration Install & Weight-Pull Live Progress (`dashboard/src/components/MediaTab.tsx`):** Included `jevStatus.install_in_progress`, `jevStatus.weights_downloading`, and `jevStatus.active_downloads` in `hasActiveEngineWork` so the 1.5s status poller runs during Jeveration venv installation and weight downloads, and added inline `<progress>` bars and MB/s download meters to the Jeveration engine card.

## [0.26.0] - 2026-11-27

### Added — Jeveration Single-Pass Engine (`arXiv:2611.24738`)
- **Isolated CUDA Sidecar (`backend/agent/jeveration_worker.py`, `backend/agent/jeveration_routes.py`):** Added managed Python 3.12 CUDA venv provisioning (`uv venv` + `Carol-lyh/Jeveration`), Hugging Face weight pulling (`linlinlinlinsdada/Jeveration`, 6.5 GB) via `downloads.py`, lifecycle endpoints (`/jeveration/{status,install,pull-weights,start,stop}`), allowlisted Ed25519-signed proxy (`/jeveration/proxy/{path}`), and gaming-yield auto-eviction (`telemetry.py`).
- **Router & Chat Integration (`backend/router/media_api.py`, `chat_store.py`, `chat_api.py`):** Added `MediaService._run_jeveration()` supporting single-pass 512×512 Text-to-Image (`t2i`), Image-to-Image (`hed`, `depth`, `colorize`, `anime`, `ghibli`, `watercolor`), and Dense Prediction (`dense` → 3-map `Segmentation`, `Depth`, `Normals` `extra_outputs`), plus `engine="jeveration"` and `jeveration_task` parameters on `generate_image`.
- **Media Studio UI (`dashboard/src/components/MediaTab.tsx`, `dashboard/src/types.ts`, `backend/shared/models.py`):** Added the Jeveration Engine card (`Install Engine`, `Pull Weights`, `Start` / `Stop`), `Instant 1-Pass (Jeveration)` generator toggle with task & `From Photo` controls, and 3-up `extra_outputs` gallery rendering.

## [0.25.8] - 2026-11-27

### Bug Fix
- **False Mid-Turn `pc_gpu_busy` Fallback (`backend/router/policy.py`, `chat_api.py`, `proxy.py`, `anthropic_api.py`, `swarm.py`):** Stamped `node.last_splitch_work_ts = time.time()` in `finally:` blocks whenever `in_flight` decrements across Chat, OpenAI Proxy, Anthropic Messages, and Swarm paths, and raised `SPLITCH_POST_WORK_GRACE_S` from `6.0s` to `10.0s` so fast LLM rounds finishing between 3s telemetry polls do not falsely trigger `gpu_busy` / `gpu_cooldown`.

## [0.25.7] - 2026-11-27

### UI Polish
- **Minimal Chat Scrollbars & Hairline Panel Borders (`dashboard/src/styles/chat.css`):** Styled `.chat-layout` and all Chat descendants with `scrollbar-width: thin` and subtle translucent `scrollbar-color` (transparent track, low-opacity muted thumb that brightens on hover, plus `5px` WebKit fallback), and replaced the solid `6px` splitter bar with a `1px` hairline divider (`::before`) inside a `6px` hit target that widens to `3px` in `--accent` on hover/drag.

## [0.25.6] - 2026-11-27

### UI Polish
- **Chat Horizontal Overflow Fix (`dashboard/src/styles/chat.css`):** Added explicit `overflow-x: hidden; min-inline-size: 0;` on `.chat-thread`, `overflow-x: hidden; max-inline-size: 100%;` on `.chat-layout`, `min-inline-size: 0;` on `.chat-msg-slot`, `.chat-composer-shell`, and `.chat-composer`, and `display: block; max-inline-size: 100%; overflow-x: auto;` on `.chat-prose table` so chat threads never sprout spurious horizontal scrollbars.

## [0.25.5] - 2026-11-27

### Fixes & Resilience (Left Sidebar Resize, `suggest_mcp`, Ed25519 Body Signing & Upstream Failover)
- **Chat Left Sidebar Drag-to-Resize (`dashboard/src/components/ChatTab.tsx`, `dashboard/src/styles/chat.css`):** Added a vertical `.chat-splitter--left` handle between the conversation/workspace sidebar and chat main pane with pointer drag, double-click reset (`236px`), `ArrowLeft`/`ArrowRight` keyboard resizing, and `localStorage` persistence.
- **`suggest_mcp` Discovery Fix (`backend/router/chat_context.py`, `backend/router/chat_api.py`, `dashboard/src/components/chat/ChatMessageList.tsx`):** Fixed `AttributeError: 'McpRegistryResult' object has no attribute 'name'` by reading `r.registry_name` and added a defensive error guard around discovery tool execution so tool failures never crash SSE streams.
- **Per-Request Ed25519 Body Signing (`backend/router/telemetry.py` and router callers):** Added `AgentEd25519Auth(httpx.Auth)` (`requires_request_body = True`) and switched all router-to-agent `httpx` calls to `auth=cluster.agent_auth()` so `POST`/`PUT`/`DELETE` JSON bodies are hashed and signed accurately without `401 Unauthorized` mismatches.
- **Chat Upstream Resilience & Strata Proxy Routing (`backend/router/chat_api.py`, `backend/router/chat_context.py`, `backend/router/swarm.py`, `backend/router/anthropic_api.py`):** Added `ClusterState.resolve_upstream_target()` across Chat, Swarm, Compaction, and Anthropic Messages API; sanitized orphaned `tool_calls` and `tool -> user` transitions in `_records_to_openai_messages()`; and added `502`/`503`/`504` node failover plus `exceed_context_size_error` auto-compact retry in `/api/chat/conversations/{id}/send`.

## [0.25.4] - 2026-11-25

### Structural Refactor (Agent, Chat Context & Dashboard Styles)
- **Node Agent Split (`backend/agent/downloads.py`, `backend/agent/media_routes.py`, `backend/agent/strata_routes.py`):** Extracted Hugging Face `hf_xet`/HTTP downloaders, local media engine lifecycle/proxy routes, and Strata Sparse-MoE lifecycle/Quick Tune/proxy routes out of `backend/agent/main.py` (2,657 → 1,584 lines) while preserving all route contracts and test/module exports.
- **Agent Chat Context Split (`backend/router/chat_context.py`):** Extracted system/rules/scoped-extension assembly, auto-compaction, approval/reasoning helpers, and `suggest_mcp`/`suggest_skill` discovery execution out of `backend/router/chat_api.py` (1,486 → 958 lines).
- **Dashboard CSS Partials (`dashboard/src/index.css`, `dashboard/src/styles/`):** Split `index.css` (5,086 lines) into ordered `@import` partials (`base.css`, `panels.css`, `chat.css`, `studio-settings.css`) preserving exact CSS cascade order and zero-pill constraints.
- **Parity Verification (`tests/test_refactor_parity.py`):** Added 6 integration/parity tests covering agent mounted routers, download tracker/protocol fallbacks, chat context/approval/compaction helpers, and CSS cascade order.

## [0.25.3] - 2026-11-25

### Supply-Chain Hardening & Feature Maturity Docs
- **Signed Update Gate (`backend/shared/updater.py`):** Added `SPLITCH_REQUIRE_SIGNED_UPDATES=1` to require `git verify-commit` signature verification before `perform_update()` fast-forwards any node.
- **Documentation Clarity (`README.md`):** Added a **Feature Maturity (What Works Today)** table (Core/Stable vs Beta/Experimental) and inspect-before-run pinned-tag installation instructions.

## [0.25.2] - 2026-11-25

### Security Hardening (DNS Rebinding, Nonce Replay & Body Binding)
- **Host-Header DNS Rebinding Guard (`backend/shared/security.py`, `backend/router/app.py`, `backend/agent/main.py`):** Added `is_allowed_host_header()` middleware returning `421 Misdirected Request` on untrusted `Host` headers while allowing loopback, raw IPv4/IPv6 literals, and `SPLITCH_ALLOWED_HOSTS` / `public_url` / `allowed_origins`.
- **Single-Use Nonce Replay Cache & Ed25519 Body Binding (`backend/shared/security.py`, `backend/shared/secrets.py`, `chat_api.py`, `swarm.py`, `telemetry.py`):** Added bounded TTL `NonceReplayCache` for HMAC/Ed25519 tool approvals (`X-Splitch-Approval-Nonce`) and Ed25519 agent requests (`X-Splitch-Auth-Nonce` + `X-Splitch-Auth-Body-Sha256`), with rolling-upgrade legacy fallback.
- **Test Shim Isolation (`backend/shared/security.py`):** Gated `"testclient"` in `is_loopback_host()` behind `PYTEST_CURRENT_TEST`.

## [0.25.1] - 2026-11-25

### Models Tab Layout & Engine Badges
- **Node Models First (`dashboard/src/components/ModelsTab.tsx`):** Moved **Node Models** above **Hugging Face** search and added an **Engine** column (`llama.cpp`, `MLX`, `Strata`, or `llama.cpp / Strata`) to each model row.

## [0.25.0] - 2026-11-25

### Hugging Face `hf_xet` Download Protocol + Automatic HTTP Fallback
- **`huggingface-hub[hf_xet]` Integration (`pyproject.toml`, `backend/agent/main.py`):** Added `hf_xet` parallel chunk-deduplicating downloads for GGUF, Media, and MLX (`snapshot_download`), with live byte/speed progress via `_make_job_tqdm` and automatic fallback to async `httpx` streaming (`SPLITCH_HF_PROTOCOL=auto|xet|http`).
- **Protocol Badge (`backend/shared/models.py`, `dashboard/src/types.ts`, `ModelsTab.tsx`, `MediaTab.tsx`):** Added `protocol` (`XET` / `HTTP`) to `DownloadJob` and displayed it alongside live `MB/s` in the Downloads dock and Media Studio.

## [0.24.0] - 2026-11-25

### Live Model Download Speeds (`MB/s` / `KB/s`)
- **Agent Speed Tracker (`backend/shared/models.py`, `backend/agent/main.py`):** Added `speed_bytes_per_sec` to `DownloadJob` and EMA-smoothed `_DownloadSpeedTracker` across `_run_hf_download` (GGUF/Media) and `_run_hf_mlx_download` (MLX).
- **Dashboard Progress UI (`dashboard/src/types.ts`, `ModelsTab.tsx`, `MediaTab.tsx`):** Displays live transfer rates (`MB/s` / `KB/s`) in the expanded Downloads dock, collapsed summary badge, and Media Studio progress rows.

## [0.23.5] - 2026-11-25

### Settings CA Bundle Download, Windows Doctor Fix & Chromium E2E Hardening
- **Settings TLS CA Bundle (`backend/router/settings_api.py`, `dashboard/src/components/settings/SecuritySystemPane.tsx`):** `POST /api/system/tls/self-signed` now mirrors the public cert into `cluster-ca.pem`, and added `GET /api/system/tls/ca-bundle` + **Download Cluster CA (.pem)** button in **Settings → Security & System**.
- **Windows `OSError` Guard (`backend/shared/engines.py`):** `_run_cmd()` now catches `OSError` (e.g. `[WinError 193]`) cleanly so invalid binaries never crash `splitch doctor` on Windows.
- **Headless Chromium CI Hardening (`tests/test_ui_e2e.py`):** Set `DBUS_SESSION_BUS_ADDRESS=unix:path=/dev/null`, added headless stability flags, and raised CDP startup timeout to 35s.

## [0.23.4] - 2026-11-25

### Doctor & CLI Desktop CA Bundle Verification
- **`splitch doctor` & `--fix` (`backend/shared/updater.py`):** Added `desktop_router` health/TLS diagnostics (`cluster-ca.pem` / `ca.crt` / `splitch-selfsigned.crt` / `SPLITCH_CA_BUNDLE`) and automatic `http://` → `https://` upgrade of `desktop.json` via `splitch doctor --fix`.
- **`splitch desktop sync-icon` (`backend/cli.py`):** Wired `_resolve_ca_bundle()` and `http://` → `https://` fallback into remote `/api/theme` fetches.

## [0.23.3] - 2026-11-25

### Tray & Launcher Cluster CA Auto-Discovery + HTTPS Upgrade
- **Cluster CA Bundle Lookup (`backend/desktop/tray.py`, `backend/desktop/shortcuts.py`):** Added `cluster-ca.pem`, `ca.crt`, and `splitch-selfsigned.crt` fallback lookup under `<data_root>/certs/` when `SPLITCH_CA_BUNDLE` is unset, plus `http://` → `https://` auto-upgrade in `ensure_splitch_running()` so app launcher, desktop icon, and tray all connect seamlessly to HTTPS routers.

## [0.23.2] - 2026-11-25

### System Tray Menu Icons, Deterministic IDs & HTTPS Auto-Upgrade
- **Distinct Web Launchers & Menu Icons (`backend/desktop/tray.py`, `backend/desktop/icons.py`, `backend/desktop/_sni_dbus.py`):** Split **Open Web App** (app mode) and **Open in Browser** (default browser) with distinct icons (`web-app` Splitch badge vs `web-browser` globe) and added pure-Python 24×24 PNG `icon-data` + freedesktop `icon-name` across all actionable tray menu items.
- **Deterministic Menu IDs:** Replaced sequential `next_id` numbering with `_stable_menu_id(key)` so dynamic status rows never shift IDs, duplicate rows, or leak checkboxes onto unrelated items in `com.canonical.dbusmenu`.
- **TLS CA Bundle & HTTP→HTTPS Auto-Upgrade (`backend/desktop/tray.py`, `backend/desktop/shortcuts.py`):** Wired `SPLITCH_CA_BUNDLE` / `<data_root>/certs/ca.crt` into tray `httpx` and `wss://` WebSocket connections, auto-upgraded `http://` endpoints to `https://` when routers enforce TLS, and surfaced `TLS Cert Untrusted` diagnostics instead of reporting `Offline`.

## [0.23.1] - 2026-11-25

### Open Web GitHub Repository Search
- **GitHub Repo Search in Open Web (`backend/router/web_search.py`):** Added zero-key `api.github.com/search/repositories` search alongside DDG Instant Answer, Wikipedia, and Hacker News (`Open Web (DDG IA + GitHub + Wikipedia + HN)`).

## [0.23.0] - 2026-11-25

### Skill Awareness, `suggest_skill` Tool & Deep-Link Cards
- **Skill Awareness in System Prompt (`backend/router/skills_api.py`, `chat_api.py`):** Scans installed `SKILL.md` folders via `scan_installed_skills()`, summarizes installed-but-inactive skills in the chat system prompt, and instructs the agent to use `suggest_skill(query, reason)`.
- **`suggest_skill` Discovery Tool (`backend/router/chat_store.py`, `skills_api.py`, `chat_api.py`):** Searches locally installed skills (`enabled_in_chat` status) and `skills.sh` via shared `search_skills_registry_items()`.
- **Interactive Skill Recommendation Card & Deep-Link (`dashboard/src/components/chat/ChatMessageList.tsx`, `ChatTab.tsx`, `SkillsTab.tsx`, `App.tsx`):** Unified recommendation card rendering 1-click **Enable in Chat** (for installed skills) and **Install in Skills Tab** / **Open in Skills Tab** buttons that switch straight to **Skills Library** and pre-run the `skills.sh` search.

## [0.22.0] - 2026-11-25

### MCP Awareness, Recommendations & Deep-Link Navigation
- **Explicit MCP System-Prompt Awareness (`backend/router/chat_api.py`):** Summarizes enabled MCP servers (with discovered `mcp__*` tool names) and installed-but-inactive MCP servers in the chat system prompt.
- **`suggest_mcp` Discovery Tool (`backend/router/chat_store.py`, `mcp_api.py`, `chat_api.py`):** Searches both locally installed MCPs and the live MCP Registry (`registry.modelcontextprotocol.io` + npm) via shared `search_mcp_registry_items()`.
- **Interactive MCP Recommendation Card & Deep-Link (`dashboard/src/components/chat/ChatMessageList.tsx`, `ChatTab.tsx`, `McpTab.tsx`, `App.tsx`):** Renders 1-click **Enable in Chat** (for installed-but-inactive MCPs) and **Install in MCP Tab** / **Open in MCP Tab** buttons that switch directly to **MCP Servers** and pre-run the registry search.

## [0.21.1] - 2026-11-25

### Router-to-Agent HTTPS CA Bundle Fix
- **Unified `cluster.httpx_verify` (`backend/router/telemetry.py`, `chat_api.py`, `workspace_api.py`, `app.py`, `models_api.py`, `strata_api.py`, `media_api.py`, `settings_api.py`):** Wired `ClusterState.httpx_verify` (`SPLITCH_CA_BUNDLE` / `tls.ca_bundle`) to every `httpx.AsyncClient` calling `node.agent_url`, fixing `[SSL: CERTIFICATE_VERIFY_FAILED]` on chat tool execution, workspace git/file browsing, model inventory/pull, Strata, and media controls.

## [0.21.0] - 2026-11-25

### Multi-Agent Swarm Orchestration (Phase 1)
- **Router-Native Swarm Engine (`backend/router/swarm.py`, `chat_store.py`, `chat_api.py`):** Added `SwarmManager` with `spawn_agent`, `wait_agents`, `list_agents`, and `cancel_agent` coordinator tools, SQLite WAL persistence (`swarm_runs`, `swarm_agents`, `swarm_agent_messages`), `asyncio.Semaphore(max_parallel_agents)` concurrency cap, `readonly=True` write/shell tool enforcement, unified HITL approval bubbling, and multi-node routing via `resolve_route()`.
- **Swarm Chat UI & Inspector (`dashboard/src/components/chat/SwarmCard.tsx`, `SwarmInspectorPane.tsx`, `ChatTab.tsx`, `ChatMessageList.tsx`):** Added per-conversation `Swarm` toolbar toggle (auto-enabled when >1 node is configured), inline Swarm Run Card with live worker status/step/phase + inline approvals/cancel, and right-pane Swarm Inspector showing worker roster and live streaming transcripts.
- **Settings Integration (`backend/router/config.py`, `settings_api.py`, `AgentChatSettingsPane.tsx`):** Added `Max Parallel Swarm Agents` (`1–6`, default `2`) to **Settings -> Agent & Chat**.

## [0.20.1] - 2026-11-25

### Compaction Performance & New-Tab Agent Links
- **Faster Auto-Compaction (`backend/router/chat_api.py`):** Routes compaction to `"heavy"` (fastest online GPU node) before falling back to `"fast"` / `conv.model`, disables thinking tokens (`enable_thinking: False`), and trims compaction payloads (`14,000` chars max, `1,000` chars/message, `max_tokens: 500`).
- **Agent Links Open in New Tab (`dashboard/src/components/ChatTab.tsx`, `dashboard/src/components/chat/ChatMessageList.tsx`):** Added `target="_blank" rel="noopener noreferrer"` to Markdown `<a>` links in both chat messages and compacted summaries.

## [0.20.0] - 2026-11-25

### HTTPS-Only Enforcement & Web Fetch HTTPS Preference
- **Native TLS by Default (`backend/router/config.py`, `backend/shared/tls.py`, `backend/cli.py`, `splitch.example.toml`):** Enabled `TlsSettings.enabled` and `TlsSettings.self_signed` by default so `splitch up`, `splitch router`, and `splitch agent` automatically serve HTTPS with SAN-equipped ECDSA certs unless `--behind-proxy` / `tls.behind_proxy = true` is set for an external reverse proxy.
- **Non-Loopback HTTPS Enforcement (`backend/router/app.py`, `backend/router/provision_api.py`, `backend/router/settings_api.py`):** Rejects plain `http://` for non-loopback `agent_url`, `router_url`, and `public_url` (while preserving loopback `http://127.0.0.1` for local inference engines).
- **Web Fetch HTTPS Preference (`backend/router/web_search.py`):** `execute_web_fetch` tries `https://` first for `http://` URLs and falls back to `http://` only if `https://` fails.

## [0.19.0] - 2026-11-25

### Live Agent Status Bar & Max-Steps Notice
- **Live Agent Status Bar (`dashboard/src/components/chat/ChatComposer.tsx`, `ChatTab.tsx`, `index.css`):** Added a live status bar above the composer while streaming showing current step (`Step N/M`), active phase (`Routing…`, `Thinking…`, `Generating response…`, `Running <tool>…`, `Waiting for approval: <tool>`), and active node/model.
- **Max Agent Steps Notice & Continue Action (`backend/router/chat_api.py`, `dashboard/src/components/chat/ChatMessageList.tsx`):** Emits `round`/`max_rounds` in SSE `meta`, persists `max_rounds_reached`, `steps_used`, and `max_steps` on the final assistant message when `max_agent_steps` is reached, and renders a warning badge + one-click **Continue** button on the message.

## [0.18.4] - 2026-11-25

### Reasoning Effort Compatibility & Fallback
- **Automatic `reasoning_effort` Fallback (`backend/router/chat_api.py`):** Added `_adjust_reasoning_effort_on_error()` + one-shot retry when an upstream `llama-server` Jinja chat template rejects `reasoning_effort` (`high` -> `xhigh`, `xhigh` -> `high`, `none` -> `off`, or strips unsupported values) instead of aborting the stream with HTTP 500.
- **`xhigh` Reasoning Effort Support (`backend/shared/models.py`, `dashboard/src/components/chat/ChatComposer.tsx`):** Added `xhigh` (`Extra High`) to `ChatSendRequest.reasoning_effort` and the composer Reasoning Effort selector.

## [0.18.3] - 2026-11-25

### CI & Cross-Platform Fixes (macOS, Windows & Headless Chrome)
- **PWA Static Fallback (`backend/router/app.py`):** Fallback to `dashboard/public/` for `/manifest.webmanifest`, `/sw.js`, `/favicon.svg`, and `/icons/*` when `dashboard/dist/` is not pre-built (cross-platform CI runners).
- **macOS App-Mode Precedence (`backend/desktop/shortcuts.py`):** Prefer user-local `~/Applications` before `/Applications` when probing macOS Chromium `.app` bundles.
- **Windows LF Preservation (`backend/agent/main.py`):** Write `AGENTS.md` with explicit `newline="\n"`.
- **Headless Chrome UI E2E (`.github/workflows/ci.yml`, `tests/test_ui_e2e.py`):** Use `browser-actions/setup-chrome@v1` instead of Ubuntu snap `chromium-browser` and strip `DBUS_SESSION_BUS_ADDRESS` from the Chromium subprocess environment.

## [0.18.2] - 2026-11-25

### Docs, Wiki & Preflight Parity Gate
- **Preflight Docs & Examples Gate (`scripts/preflight.sh`):** Added automated checks validating `splitch.example.toml` against `SplitchConfig`, verifying `AGENTS.md` and `CHANGELOG.md` version parity, and checking internal `README.md`/`docs/wiki/` links.
- **Full Documentation & Example Sync:** Updated `CHANGELOG.md`, `splitch.example.toml`, and `docs/wiki/` (`Agent-Chat-Guide.md`, `API-Reference.md`, `Configuration-and-Routing.md`, `Models-MCP-and-Skills.md`) for `v0.14.0`–`v0.18.2`.

## [0.18.1] - 2026-11-25
- Removed all pill-shaped (`border-radius: 999px`) UI rules in `dashboard/src/index.css` in favor of sharp `4px`/`6px` corners and added a `preflight.sh` guard banning `999px`/`9999px`/`rounded-full`.

## [0.18.0] - 2026-11-25
- **Antigravity-Inspired Agent & Chat Settings (`AgentChatSettingsPane.tsx`, `chat_api.py`, `workspace_api.py`):** Added **Agent & Chat** settings tab with tiered `approval_policy` (`ask`/`auto_edits`/`turbo_safe`/`full_auto`), `shell_allowlist`/`shell_denylist` (denylist always prompts), `max_agent_steps`, `auto_compact_threshold` slider, `thinking_display` (`collapsed`/`expanded`/`hidden`), background `completion_notifications`, `GET/PUT /api/chat/rules` (global rules + named personas), and workspace `AGENTS.md` viewer/editor (`GET/PUT /api/nodes/{id}/workspace/agents-md`).

## [0.17.0] - 2026-11-25
- **Settings & Sampling Overhaul (`settings_api.py`, `ChatComposer.tsx`, `NodesProvisionPane.tsx`, `SecuritySystemPane.tsx`):** Added write-only Vault secret editors (`HF_TOKEN`, `brave_api_key`, `tavily_api_key`), `web_search_provider` selector, live `PATCH /api/nodes/{id}` node editor, `GET/PATCH /api/desktop/config`, self-signed TLS generator (`POST /api/system/tls/self-signed`), **Sampling & Reasoning** popover (`Coding`/`Balanced`/`Creative`/`Reasoning` presets + `top_p`/`top_k`/`min_p`/`repeat_penalty`/`max_tokens`/`seed`/`stop`/`reasoning_effort`/`enable_thinking`), `llama-server` runtime drop-in tuning (`/engine/runtime-config`), and safe cache cleanup (`/files/storage/clean-cache`).

## [0.16.0] - 2026-11-25
- **Dynamic Hugging Face Strata Search (`models_api.py`, `ModelsTab.tsx`, `StrataPane.tsx`):** Replaced hardcoded UI catalog with live `GET /api/models/search?format=strata` (`filter=strata`) + `.strata`/`.gguf` file inspection, VRAM+RAM+SSD streaming fit budget, and `.strata` pull support.

## [0.15.0] - 2026-11-25
- Expanded backend `STRATA_CATALOG` with 10 larger official packs (`Gyro-S/M`, `Unsloth UD-IQ4_XS`–`Q8_0`, `NVFP4`, `Hy4-Flash SQ-96/128`) up to 188 GB.

## [0.14.0] - 2026-11-25
- **PWA & Chromeless App-Mode Launcher (`manifest.webmanifest`, `sw.js`, `shortcuts.py`, `cli.py`):** Added installable PWA manifest + pass-through service worker and `open_url_in_app_mode()` (`firefoxpwa` → Chromium `--app=` → browser fallback) with `splitch launch --app | --browser`.

## [0.13.1] - 2026-11-25
- Added multi-GPU `yield_gpu_indices`, `media_url`, `mlx-lm`, `Strata`, and `image`/`video` alias examples to `splitch.example.toml` and `Configuration-and-Routing.md`.

## [0.13.0] - 2026-11-25

### Strata Sparse-MoE Engine Phase 2 (Managed Install, Sidecar Proxy, 4-Tier Fit & Quick Tune)
- **Managed SHA-256-Verified Strata CLI Installer (`backend/shared/strata_manager.py`, `engines.py`, `updater.py`, `cli.py`):** Added `splitch engine install strata` / `update strata` fetching official `Niko1221/Strata` `strata-control` releases (`linux-x86_64`, `linux-aarch64`, `macos-arm64`, `windows-x86_64`) with strict SHA-256 verification against `install-manifest.txt`.
- **Loopback Sidecar (`:8085`) + Ed25519-Signed Streaming Proxy (`backend/agent/main.py`, `policy.py`, `proxy.py`, `telemetry.py`):** Runs managed Strata on `127.0.0.1:8085` alongside `llama-server` / `mlx-lm` with optional auto-eviction of primary VRAM on start, Gaming-Mode auto-stop, `/v1/models` discovery, and zero-copy SSE proxying over `/strata/proxy/{path}`.
- **4-Tier Hardware Fit & Web UI Control Plane (`StrataPane.tsx`, `ModelsTab.tsx`, `strata_api.py`):** Added **Strata (Sparse MoE)** mode in **Models** with curated MoE catalog, 4-tier VRAM+Host RAM+Unified+SSD fit badges (`Optimal`, `Low-RAM`, `Tight`, `Insufficient`), **Preview Plan**, 1-click **Quick Tune (`--tune quick`)**, **Launch / Switch Model**, **Stop Strata**, and live job log streaming.

## [0.12.0] - 2026-11-24

### Bulletproof Cross-OS Desktop & Tray Icon Sync
- **Atomic Icon Rasterizer & Native macOS `.icns` (`icons.py`, `shortcuts.py`):** Switched all PNG/SVG/ICO/ICNS writes to atomic temp-file + `os.replace()` with LRU caching, multi-resolution Windows `.ico` (16–256px), and pure-Python Apple `.icns` containers (`icp4`–`ic08`) updating `Splitch.app/Contents/Info.plist` `CFBundleIconFile` + LaunchServices/`NSWorkspace`.
- **Universal API Key Vault Resolution & Dual-Path Sync (`shortcuts.py`, `tray.py`, `telemetry.py`, `agent/main.py`):** Added `resolve_desktop_api_key()` (`SPLITCH_API_KEY` → encrypted `SecretVault` → `tray.env`/`router.env`) + `splitch desktop set-api-key`, signed router → agent `POST /desktop/sync-theme` fan-out, GNOME `metadata::trusted` re-application, and `--extra desktop` preservation in `splitch update`.

## [0.11.2] - 2026-11-24
- Fixed URL-encoding of special characters (`&`, `%`, `$`) in system tray WebSocket `/ws/status?token=...` queries (`tray.py`).

## [0.11.1] - 2026-11-24
- Surfaced running cluster version (`vX.Y.Z`) in the topbar and target remote version (`Update → vX.Y.Z`) in the UI and update panel.

## [0.11.0] - 2026-11-24
- Added **Cluster Self-Update & Rollback** (`POST /api/system/update-cluster`, `rollback-cluster`), **Apple Silicon `mlx-lm`** managed engine (`mlx_server.py`), **Strata Phase 1** external detection & Gaming-Mode allowlist, **Agent Chat Workspace File Tree & Git Review Explorer**, and strict SemVer 2.0.0 preflight enforcement.

## [0.10.3] - 2026-11-24

### MCP Discovery
- **Combined Official Registry + npm Search & Smart Query Normalization (`mcp_api.py`, `McpTab.tsx`):** Defaulted MCP discovery to `All (Official + npm)`, stripped trailing filler `mcp` and auto-hyphenated multi-word queries for `registry.modelcontextprotocol.io` (e.g. `reverse engineer anything` → `reverse-engineer-anything`), stopped duplicating `mcp` in npm queries, and ranked results by name/description token relevance + local `stdio` priority.

## [0.10.2] - 2026-11-22

### Smart Alias Management
- **Auto-Heal Placeholder/Broken Aliases (`ClusterState.auto_heal_aliases_for_node`):** When a node indexes real models on `llama-server`/Ollama, any alias targeting that node whose model ID does not exist (such as default placeholders `coder-heavy` / `architect-dense`) automatically rebinds to the indexed model and persists to `aliases.json` — while preserving existing valid aliases and keeping `embed` aliases separated from generative models.
- **Update Aliases Dialog (`ModelsTab.tsx`):** Added an **Update Aliases…** action on completed downloads in the **Downloads Dock** and an **Aliases** button on every indexed row in **Node Models**, opening a checkbox dialog to rebind selected aliases on that node to a newly added model without silently overwriting working setups.

## [0.10.1] - 2026-11-22

### Bug Fixes
- **Media Studio HF Search Results Squishing:** Switched `.media-hf-results` from `display: grid` to `display: flex; flex-direction: column` with `flex-shrink: 0` on `.media-hf-repo` so repo rows keep their full height and scroll cleanly inside the results container instead of compressing into 15px strips.

## [0.10.0] - 2026-11-22

### Media Studio: Multi-File DiT Bundles, Native Video Gen & HF Model Browser
- **Multi-File DiT Bundle Auto-Wiring (`backend/agent/main.py`):** `POST /media/engine/start` now auto-wires companion files (`--diffusion-model`, `--vae`, `--t5xxl`, `--clip_l`, `--llm`, `--flash-attn`) for **Z-Image-Turbo**, **FLUX.1-schnell**, and **Wan 2.1** alongside single-file SDXL/SD1.5 checkpoints.
- **Native `sd-cli -M vid_gen` Video Generation (`POST /media/video/generate`):** Media Studio video generation now runs natively via `sd-cli -M vid_gen` (Wan 2.1 T2V 1.3B / 14B) without requiring ComfyUI, temporarily yielding `sd-server` VRAM during render and returning WebM video.
- **Upgraded Starter Bundles & Built-In Hugging Face Media Browser (`MediaTab.tsx`, `/api/media/hf/search`, `/api/media/hf/files`):** Added 1-click multi-file starter bundles (**Z-Image-Turbo**, **FLUX.1-schnell**, **SDXL Turbo**, **Wan 2.1 T2V 1.3B**, **Wan 2.1 T2V 14B**) plus an inline Hugging Face Image/Video search browser with quick-pick chips (`Z-Image`, `FLUX`, `SDXL`, `Wan 2.1`, `LTX-Video`) and 1-click `.gguf`/`.safetensors` Pull directly inside Media Studio.

## [0.9.5] - 2026-11-22

### UI Polish
- **Media Studio Seed Field Alignment:** Replaced wrapping `.ws-input-row` with nowrap `.media-seed-row` inside `.media-params-grid` so the `Seed` input and randomize button stay on one line, aligned on the same horizontal baseline as `Width`, `Height`, `Steps`, `CFG Scale`, `Frames`, and `FPS`.

## [0.9.4] - 2026-11-22

### Bug Fixes
- **Eliminated False `gpu_cooldown` After Media / LLM Jobs:** Added a 6-second post-job telemetry settle window (`last_splitch_work_ts` / `is_splitch_recently_active`) so cached `nvidia-smi` GPU utilization spikes immediately after a Splitch image/video or LLM generation completes no longer trigger a false 60-second `pc_gpu_cooldown` (real non-LLM games with high `non_llm_vram_mb` still yield immediately).

## [0.9.3] - 2026-11-22

### Bug Fixes
- **System Tray WebSocket Auto-Reconnect (`backend/desktop/tray.py`):** Caught `websockets.exceptions.WebSocketException` (including `ConnectionClosedError`, which does not inherit from `OSError`) inside `TrayController.watch_status_loop()`, preventing the tray from permanently losing live theme/icon sync after a router restart.

## [0.9.2] - 2026-11-22

### Models & Downloads UX
- **Instant Pull Feedback:** Clicking `Pull → <node>` on any Hugging Face GGUF immediately shows a `Starting…` spinner, transitions to live `Downloading XX%` progress, and switches to `On <node>` / `Load` / `Unload` once on disk.
- **Pinned Floating Downloads Dock:** Replaced the buried bottom-of-results downloads box with a fixed bottom-right collapsible Downloads Activity Dock (`downloads-dock`) featuring custom-styled `<progress>` bars (with indeterminate state), live GB/%, `Clear done`, and 1-click `Load` buttons.
- **Auto-Refresh `llama-server` Model Index & 1-Click Load in Node Models:** `splitch-agent` now automatically refreshes `llama-server` (`--models-dir`) when a `.gguf` finishes downloading or is deleted (`SPLITCH_ENGINE_RELOAD_CMD` or `splitch-llama.service` / `launchctl`), and the **Node Models** table now shows live `Loaded` / `Unloaded` status with 1-click `Load` / `Unload` controls.

## [0.9.1] - 2026-11-22

### UX
- **AI Disclaimer Under Chat Composer:** Added a muted, centered notice below the chatbox (`.chat-disclaimer`): Splitch is AI and can make mistakes, including in text, code, images and video.
- **Readable README Badges:** Switched shields.io badges to `style=for-the-badge` at 30px height so they stay legible on 1440p+ displays.

## [0.9.0] - 2026-11-22

### Branding
- **Unbounded Shear-Cut Wordmark:** Replaced the plain-text `SPLITCH` header with `SplitchWordmark` (`dashboard/src/components/SplitchWordmark.tsx`) — Unbounded Bold (SIL OFL 1.1) glyph outlines as inline SVG with the same Shear Cut as the emblem (upper half follows `--text`, lower half follows the live `--accent`). No font files shipped, so no `font-src` dependency.
- **Auto-Cycling README Banner:** Added `docs/assets/splitch-banner.svg` (emblem + wordmark) and made `docs/assets/splitch-logo.svg` cycle through all six accent presets (Violet → Cyan → Emerald → Amber → Rose → Cobalt) with pure CSS keyframes gated by `prefers-reduced-motion: no-preference` (static Violet otherwise).

## [0.8.0] - 2026-11-22

### Security Hardening & Supply Chain
- **Fail-Closed OS Command Sandbox (`SPLITCH_CMD_SANDBOX=required` Default):** Changed the default `run_command` sandbox mode from `auto` to `required` so missing/broken `bwrap` or macOS `sandbox-exec` refuses execution rather than silently falling back to an unsandboxed host shell (`SPLITCH_CMD_SANDBOX=none` or `auto` remains available as an explicit opt-out).
- **Approval Card Sandbox Visibility:** Exposed `cmd_sandbox` on `NodeTelemetry` and `sandbox` on `approval_required` SSE events (`PendingApproval`), displaying a prominent `Sandbox: bwrap/seatbelt (no net)` or `UNSANDBOXED HOST SHELL` badge inside the HITL approval card before the user clicks Allow.
- **Read-Isolation Hardening (`bwrap` & Seatbelt):** Overlaid `--tmpfs $HOME`, `--tmpfs /root`, and `--tmpfs $SPLITCH_DATA_ROOT` before binding `<ws_root>` in Linux `bwrap` (plus post-workspace masks on `~/.ssh`, `~/.gnupg`, `~/.aws`, browser profiles, and vault/key dirs when `WORKSPACE_ROOT == $HOME`), and added explicit `(deny file-read* ...)` rules for sensitive `$HOME`/Keychain/data paths in macOS Seatbelt.
- **In-Script Pinned SHA-256 Tables:** Hardcoded verified upstream SHA-256 digests for `uv 0.13.5` and `Node.js 22.14.0` across Linux/macOS/Windows `x64`/`arm64` inside `install.sh` and `install.ps1` (independent of artifact download origin).
- **Agent Bind-Check Order & Expanded Security Tests:** Moved `_enforce_auth_on_exposed_bind` ahead of `--join` in `splitch agent` so unauthenticated non-loopback binds exit `2` before registering, and added dual-path tests covering fail-closed `required`, `auto` fallback, `$HOME`/vault read blocking in `bwrap`, Seatbelt profiles, and CLI exit codes.

### Frontend Modularity
- **Further `ChatTab.tsx` Split:** Extracted `dashboard/src/components/chat/ChatMessageList.tsx` and `dashboard/src/components/chat/ChatComposer.tsx`, reducing `ChatTab.tsx` from 2,136 → ~1,580 lines (down 45% from 2,882).

## [0.7.0] - 2026-11-22

### Desktop, Tray & Theme Synchronization
- **Router-Synced UI Theme (`GET/PATCH /api/theme` + `DashboardSnapshot.theme`):** Appearance settings (`scheme`, `accent`, `surface`, `resolved_light`) now persist on the router (`ui_theme.json`), broadcast live over `/ws/status` across browsers/devices, and serve dynamically recolored `/favicon.svg`.
- **Dynamic Pure-Python Icon Rasterizer (`backend/desktop/icons.py`):** Mirrors the Web UI accent, surface, and light/dark palette 1:1 across PNG, ARGB32 SNI pixmaps, Windows `.ico`, and SVG assets with content-hashed cache-busting filenames.
- **Live System Tray & Desktop/App-Menu/Launcher Icon Sync:** `TrayController` (`backend/desktop/tray.py`) updates system tray icons instantaneously on theme changes (D-Bus SNI `NewIcon()` + `pystray`) and debounces atomic desktop/app-menu/Start-Menu/autostart icon updates with KDE/Freedesktop (`kbuildsycoca6`, `KIconLoader.iconChanged`), macOS (`lsregister`), and Windows (`SHChangeNotify`) cache refreshes.
- **CLI Support (`splitch desktop sync-icon`):** Added `splitch desktop sync-icon` to sync OS shortcut and tray icons on demand from the router or explicit color flags.

## [0.6.0] - 2026-11-22

### Security & Supply Chain
- **Safe Loopback Defaults & Auth-Enforced LAN Binds:** Defaulted `RouterSettings.host`, `splitch router --host`, `splitch agent --host`, and `splitch init` to `127.0.0.1`. Binding non-loopback interfaces without `SPLITCH_API_KEY`/`SPLITCH_API_KEY_HASH` (router) or `SPLITCH_ROUTER_PUBLIC_KEY`/`SPLITCH_AGENT_TOKEN` (agent) is now refused unless `--allow-unauthenticated` / `SPLITCH_ALLOW_UNAUTH_LAN=1` is explicitly set.
- **Eliminated Loopback Approval Header Bypass:** `splitch up` now auto-mints an ephemeral Ed25519 keypair for local router ↔ agent authentication and signed tool approvals. Unsigned mutating tool calls are refused by default unless `SPLITCH_ALLOW_UNAUTH_TOOLS=1` is explicitly enabled on loopback.
- **OS-Level `run_command` Sandbox (`SPLITCH_CMD_SANDBOX=auto|bwrap|seatbelt|none`):** Wraps shell commands in Linux Bubblewrap (`bwrap`: read-only root, writable workspace bind, ephemeral `/tmp`, unshared network by default) or macOS Seatbelt (`sandbox-exec`) when available.
- **SHA-256 Verified Installers:** Replaced piped remote `uv` installer scripts in `install.sh` and `install.ps1` with pinned `uv` (`0.13.5`) release archives verified against `.sha256` checksums, and added official `SHASUMS256.txt` verification for standalone Node.js (`22.14.0`).
- **Clean Pre-Flight Leak Scanner:** Moved machine-specific leak patterns out of tracked `scripts/preflight.sh` into optional gitignored `.preflight.local.patterns`, keeping generic private-key and token detectors tracked.

### Architecture & Documentation
- **Modular Backend & Frontend Splits:** Extracted `backend/agent/tools.py`, `backend/agent/sync.py`, `backend/router/chat_store.py`, `backend/router/chat_mcp.py`, `dashboard/src/components/chat/*`, and `dashboard/src/components/settings/*` to reduce monolith file sizes without changing behavior.
- **Concise README:** Trimmed `README.md` by ~60% to focus on the 3 core pillars, screenshots, quickstart, security model, and wiki links.

## [0.5.0] - 2026-11-22

### Security (Cryptographic Secrets, Vault & Asymmetric Ed25519)
- **Salted Secret Hashing (`SPLITCH_API_KEY_HASH`) & Independent Session Secret:** Added `scrypt` (with random 16-byte salt + non-plaintext HMAC-keyed 60 s verification cache) and salted `sha256` verification in `backend/shared/secrets.py`. Session cookies are now signed with an independent auto-generated `0600` secret (`data_dir/.session_secret` / `SPLITCH_SESSION_SECRET`), decoupling sessions from admin credentials.
- **Hashed Join Tokens in RAM:** `JoinTokenManager` (`backend/router/provision_api.py`) now stores only salted SHA-256 hashes of `spj_*` join tokens in memory, exposing plaintext only once at mint time.
- **Config Secret Indirection (`env:`, `${VAR}`, `file:`, `vault:`):** Added `resolve_secret_value()` with strict POSIX `0600` permission checks on `file:` targets (compatible with Docker Secrets and systemd `LoadCredential=`).
- **AES-256-GCM Local Secret Vault & MCP Auto-Vaulting:** Added `SecretVault` (`data_dir/secrets.enc`, AAD-bound per secret name, `0600` master key or `SPLITCH_MASTER_KEY` / `SPLITCH_MASTER_KEY_FILE` / optional OS keyring). Secret-looking MCP server `env` keys are automatically encrypted into the vault on save, masked (`••••••••`) in API responses, preserved across UI edits, redacted (`${KEY}`) on client export, and purged on delete.
- **Asymmetric Ed25519 Router ↔ Agent Signing:** Added Ed25519 request authentication (`X-Splitch-Auth-Ts` / `X-Splitch-Auth-Sig` bound to HTTP method + path) and Ed25519 HITL tool-approval assertions (`SPLITCH_ROUTER_PRIVATE_KEY` on router, public-only `SPLITCH_ROUTER_PUBLIC_KEY` on worker agents — zero shared secrets on worker nodes).
- **CLI Secret Manager (`splitch secret`):** Added `splitch secret hash`, `set`, `list`, `delete`, and `init-agent-keys`.

## [0.4.0] - 2026-11-22

### Security (Sprint A Hardening)
- **Cryptographic Tool-Approval Boundary (S2):** Replaced plain `X-Splitch-Router-Approved` assertions with short-lived, payload-bound HMAC-SHA256 signatures (`X-Splitch-Approval-Ts` + `X-Splitch-Approval-Sig`, 60 s window) derived from `SPLITCH_AGENT_TOKEN` (`backend/shared/security.py`). Unauthenticated remote mutating workspace tool calls (`write_file`, `edit_file`, `run_command`) are now refused with HTTP `403` when `SPLITCH_AGENT_TOKEN` is unset.
- **Trusted-Proxy Gating (S4):** Gated `X-Forwarded-For` and `X-Forwarded-Proto` handling behind `config.security.trusted_proxies` (`SPLITCH_TRUSTED_PROXIES`, default `127.0.0.1,::1`) so spoofed client headers cannot bypass login brute-force rate limiting or forge HTTPS/HSTS detection.
- **DNS-Resolved SSRF Protection (S3):** Added asynchronous off-thread DNS resolution (`socket.getaddrinfo`) and IPv4-mapped IPv6 unwrapping on `POST /api/nodes` to block hostnames resolving to link-local (`169.254.0.0/16`, `fe80::/10`), multicast, or unspecified addresses.
- **Tightened Credentialed CORS & CSRF Guard (S5):** Restricted default credentialed CORS origins to loopback (`localhost`, `127.0.0.1`, `[::1]`) plus explicit `SPLITCH_ALLOWED_ORIGINS`, and added `Origin` / `Sec-Fetch-Site` CSRF validation on cookie-authenticated mutations.
- **Safer Deployment Defaults (S1):** Bound `docker-compose.yml` port exposure to `127.0.0.1:8080:8080` by default and added startup security warnings in `splitch up`, `splitch router`, and `splitch agent` when binding non-loopback interfaces without `SPLITCH_API_KEY` or `SPLITCH_AGENT_TOKEN`.
- **Process-Group Isolation & Bounded Output:** `run_command` now launches POSIX commands in an isolated session (`start_new_session=True`), kills the entire process group (`os.killpg(..., SIGKILL)`) on timeout or flood, and caps stdout buffering at 64 KB RAM (4 MB drain fuse, 12,000-char formatted output).

### Reliability & CI (Sprint B)
- **Bounded Multi-Hop & Pre-First-Chunk Streaming Failover:** `backend/router/proxy.py` tracks `attempted_nodes` across a bounded retry loop (eliminating retry loops back to a dead primary) and peeks the first non-empty SSE chunk before committing `StreamingResponse` so pre-first-token stream drops fail over transparently.
- **Transactional Self-Updater Rollback & `splitch rollback`:** `perform_update()` records the previous full SHA before `git pull --ff-only`, automatically rolls back via `git reset --hard` if `uv sync` or dashboard build fails, persists `previous_full_sha` in `install_meta.json`, and exposes manual `splitch rollback [--to <sha>]`.
- **Expanded CI Matrix:** Added a dedicated headless Chromium `ui-e2e` job and cross-platform `macos-latest` / `windows-latest` verification jobs to `.github/workflows/ci.yml`.
- **SemVer Single Source of Truth:** Added `backend/version.py` (`__version__ = "0.4.0"` + strict SemVer 2.0.0 validator) imported across router, agent, desktop tray/shortcuts, web search, and verified in pre-flight & CI.

### Added (since 0.3.0)
- **Benchmarks GUI & CLI Harness:** `splitch bench`, `POST /api/bench/run`, `GET /api/bench/history`, and the **Settings → Benchmarks** panel + **Overview → Run Benchmark** trigger.
- **Anthropic Messages API & Coding Harness:** Native `/v1/messages` and `/v1/messages/count_tokens` compatibility, targeted `edit_file` tool, and automatic post-edit syntax/lint verification diagnostics.
- **Dynamic Color-Matched Favicon & Expanded Settings:** Live theme-matched SVG favicon, configurable login rate-limit controls, Software & Engine Updates card, and native switch toggles.

## [0.3.0] - 2026-11-20
- Multi-node hardware-aware AI orchestrator (`splitch-router`, `splitch-agent`), Gaming Mode auto-yield, 3-column Agent Chat IDE, Media Studio (`sd-server` / ComfyUI), scoped MCP/Skills management, native TLS/HTTPS, and cross-platform desktop/tray integration.
