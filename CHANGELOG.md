# Changelog

All notable changes to **Splitch** are documented in this file.
This project adheres to [Semantic Versioning 2.0.0](https://semver.org/spec/v2.0.0.html), enforced automatically across `backend/version.py`, `pyproject.toml`, and `dashboard/package.json` by `./scripts/preflight.sh` and GitHub Actions CI.

## [0.93.0] - 2027-01-02

### Full-Viewport Benchmarks Workbench, SVG Aspect Fix & VRAM Eviction Polling
- **UI-5 — Remove Duplicate Settings Tab & Full-Width Workbench Layout (`dashboard/src/components/SettingsDialog.tsx`, `dashboard/src/components/settings/clientSnippets.ts`, `dashboard/src/components/settings/LongContextBenchPane.tsx`, `dashboard/src/components/settings/KvBenchVisuals.tsx`, `dashboard/src/styles/bench-kv.css`):**
  - Removed the duplicate `Benchmarks` tab from `SettingsDialog` so Benchmarks lives exclusively in its own top-level left-rail tab.
  - Added unified **All Views** default workbench layout (Live Telemetry + VRAM Cliff + Scaling Curves + Decision Matrix visible together without sub-tab clicking), replaced cramped `600×220` postage-stamp SVGs with wide responsive `viewBox` charts (`800×220` / `960×260`) and GB Y-axis ticks, compacted the top control bar into a 3-column grid, and replaced `ctx ?` with `ready` when router-mode engines have no model loaded yet.
- **KV-6 — Reliable VRAM Eviction Proof Capture (`backend/shared/bench_kv.py`, `tests/test_long_context_bench.py`):**
  - Extended post-unload VRAM polling to `14 × 250ms` (`3.5s`) so the router's 3s telemetry cycle reliably captures the VRAM trough (`vram_floor_mb`) and confirms `VRAM Evicted ✓`.

## [0.92.4] - 2027-01-02

### Full-Viewport Benchmarks Tab & 64k–1M Headroom Calibration
- **KV-5 — Uncapped 4% Prompt Headroom for `64k`–`1M` Rungs (`backend/shared/bench_kv.py`, `tests/test_long_context_bench.py`):**
  - Removed the `512`-token headroom cap (`headroom = max(64, int(ctx_toks * 0.04))`) so `64k` (`65,536`) targets `~62,915` tokens and higher rungs (`128k`–`1M`) never overshoot `n_ctx_slot` by a few hundred tokens as sequence numbers grow in digit length.
- **UI-4 — Top-Level Full-Viewport Benchmarks Tab (`dashboard/src/components/BenchmarksTab.tsx`, `dashboard/src/App.tsx`, `tests/test_ui_e2e.py`):**
  - Promoted **Benchmarks & Long-Context KV Profiler** out of the cramped Settings modal into its own lazy-loaded top-level left-rail tab right under **Models & Aliases** (Overview's `Run Benchmark` button now opens the full-width tab directly).

## [0.92.3] - 2027-01-02

### Accurate Multi-Token TG Timing, Spill Guard & Scaling Curve Labels
- **KV-4 — Fix 1-Token TG Inflation & False `RAM SPILL` Abort (`backend/shared/bench_kv.py`, `tests/test_long_context_bench.py`):**
  - Read `llama-server`'s exact `timings.predicted_per_second` / `timings.prompt_per_second` when present and prefer multi-token `warm` decode speed over 1-token `"OK"` cold replies so `8k` never records bogus `600+ tok/s` baselines that falsely trigger `RAM SPILL` on `32k` (`49.2 tok/s`) and abort `64k–1M` rungs.
  - Guarded `RAM SPILL` detection with `tg_tok_s < 15.0` so full-VRAM decode speeds never prematurely stop higher context rungs.
- **UI-3 — Dual-Axis Labels & Data Markers on Scaling Curves (`dashboard/src/components/settings/KvBenchVisuals.tsx`, `tests/test_ui_e2e.py`):**
  - Added left latency axis (`ms`/`s`), right decode speed axis (`t/s`), circle point markers, and exact value labels on Scaling & Break-Even Curves, and widened the `Needles` column so headers never clip.

## [0.92.2] - 2027-01-02

### Long-Context Ceiling Sweep Stepping & Gaming-Mode Pause
- **KV-3 — Per-Rung `--ctx-size` Stepping & Mid-Bench Gaming-Mode Pause (`backend/shared/bench_kv.py`, `backend/router/bench_api.py`, `tests/test_long_context_bench.py`):**
  - Fixed `allow_engine_reconfigure=True` on `preset="ceiling"` (`recipe_label == "current"`): `run_kv_bench_stream` now steps `--ctx-size` up rung-by-rung (`8k → 32k → 64k → 128k → 256k → 512k → 1M`) instead of skipping reconfiguration or jumping straight to `1M`, and waits for `/api/status` telemetry to report the updated `context_length` before starting the next rung.
  - Temporarily paused `node.yield_on_gaming` (and cleared cooldown) on the benchmarked node inside `POST /api/bench/kv/stream` (restored in `finally:`) so Gaming-Mode VRAM-pressure auto-yield never evicts the benchmark's own model mid-sweep.

## [0.92.1] - 2027-01-02

### Long-Context Benchmark Reliability & UI/UX Polish
- **KV-2 — Accurate Haystack Token Calibration & Systemd Restart Hardening (`backend/shared/bench_kv.py`, `backend/agent/engine_config_routes.py`, `tests/test_long_context_bench.py`, `tests/test_settings_phase12.py`):**
  - Calibrated initial haystack density (`chars_per_token=2.0`) and reserved prompt headroom (`max(384, 3% of target_ctx)`) so `8k` and `32k` rungs fit cleanly inside matching `--ctx-size` limits without 2× overshoot or HTTP `400` rejections.
  - Added `systemctl --user reset-failed <unit>` before `restart` in `apply_engine_runtime_config` and added `_wait_for_engine_ready()` + redundant-restart suppression in `run_kv_bench_stream` so multi-recipe `compression-shootout` sweeps never trip systemd `start-limit-hit`.
- **UI-2 — Long-Context Profiler Tab Styling, Badge Fit & Model Filtering (`dashboard/src/styles/bench-kv.css`, `dashboard/src/components/settings/LongContextBenchPane.tsx`, `dashboard/src/components/settings/KvBenchVisuals.tsx`, `tests/test_ui_e2e.py`):**
  - Styled `.bench-kv-tabs` / `.bench-kv-tab` segmented switcher, removed internal `1 · / 2 · / 4 ·` prefixes from view tabs, filtered diffusion/embedding/mmproj models out of the LLM selector, preserved the last executed rung in Live Telemetry when higher rungs hit `CTX LIMIT`, synthesized VRAM cliff trace for saved receipts, and added `<colgroup>` + concise human status badges (`OK`, `CTX LIMIT`, `OOM`, `RAM SPILL`, `COLLAPSE`, `TRUNCATED`) so badges never clip at `1280px`.

## [0.92.0] - 2027-01-02

### Long-Context (8k–1M), Native KV Compression & Anti-Cheat Benchmark Suite
- **KV-1 — Native KV Cache Compression & 4-Tier `VRAM → RAM → NVMe` Overflow (`backend/shared/models/telemetry.py`, `backend/agent/engine_config_routes.py`, `backend/shared/mlx_server.py`, `backend/agent/mlx_routes.py`, `backend/agent/kv_routes.py`, `backend/router/kv_api.py`, `tests/test_long_context_bench.py`):**
  - Expanded `EngineRuntimeConfig` `cache_type_k` / `cache_type_v` to all 9 `llama-server` types (`f16`, `bf16`, `f8_e4m3`, `q8_0`, `q5_0`, `q5_1`, `q4_0`, `q4_1`, `iq4_nl`), automatically enforcing `--flash-attn on` whenever a quantized V cache is selected.
  - Added `fit_mode` (`--fit on|off`) and `kv_offload` (`vram` / `ram` → `--kv-offload` / `--no-kv-offload`) for explicit System-RAM KV spill control without OOM crashes.
  - Wired Apple Silicon MLX native KV quantization (`mlx_kv_bits` `0|4|8` + `mlx_quantized_kv_start` default `512`) from `EngineRuntimeConfig` into `mlx_server.py` sidecar launches.
  - Hardened long-context NVMe KV paging (`_DEFAULT_KV_BUDGET_BYTES = 16 GiB`, dynamic `60s–300s` save/restore timeouts, `310s` router→agent KV timeout, `900s`/`960s` long-prefill proxy timeouts) and added Linux `POSIX_FADV_DONTNEED` (`cold_disk=true`) page-cache eviction on `/kv/restore` for honest cold-NVMe resume measurement.
- **ROUTE-1 — Context-Aware Routing & HTTP 400 Context-Overflow Failover (`backend/router/policy.py`, `backend/router/proxy.py`, `backend/router/chat_context.py`, `backend/router/auto_aliases.py`, `tests/test_long_context_bench.py`):**
  - Added KV-aware VRAM estimation (`estimate_node_model_vram_mb(..., est_prompt_tokens, bench_profiles)`) using empirically measured `kv_mb_per_1k_tokens` profiles from SQLite and `{node_id}_ctx_exceeds_limit` eligibility gating in `check_node_eligibility` / `resolve_route`.
  - Added automatic HTTP `400` context-overflow failover (`fallback_reason="ctx_overflow_failover"`) in both streaming and non-streaming proxy loops without tripping the source node's circuit breaker.
  - Resolved target-node `ctx_budget` before falling back to router defaults in `chat_context.py`, and wired optional benchmark profile bonuses/penalties into `auto_aliases.py`.
- **BENCH-1 — Anti-Cheat Long-Context & KV Benchmark Engine, Animated CLI, Dashboard UI & 60 FPS Replay (`backend/shared/bench_kv.py`, `backend/router/bench_api.py`, `backend/router/trace_store.py`, `backend/cli_commands/bench_kv_tui.py`, `dashboard/src/components/settings/LongContextBenchPane.tsx`, `dashboard/src/components/settings/KvBenchVisuals.tsx`, `scripts/render-kv-bench.py`, `tests/test_long_context_bench.py`, `tests/test_ui_e2e.py`):**
  - Implemented `POST /api/bench/kv/stream` (NDJSON SSE), `POST /api/bench/kv/cancel/{run_id}`, `GET /api/bench/kv/history`, and `GET /api/bench/kv/profiles` backed by SQLite WAL (`bench_kv_runs` + `bench_profiles`).
  - Built 6 anti-cheat verifiers per rung: cryptographic `run_nonce` needle-in-a-haystack (`10% / 50% / 90%`) + no-KV negative control, silent truncation detection, unload VRAM eviction proof, `POSIX_FADV_DONTNEED` cold-disk NVMe restore, early-stop ceiling guard on OOM/spill/recall collapse, and opt-in `allow_engine_reconfigure` with lease check + `finally:` snapshot restore.
  - Added animated CLI (`splitch bench-kv`), Dashboard **Settings → Benchmarks → Long-Context & KV Profiler (8k–1M)** (Live Telemetry Console, Thermal Context-Depth Matrix, Side-by-Side Cold vs Warm Resume, and 1-click "Apply Recommended Recipe"), expanded **Settings → Nodes** KV/RAM/MLX controls, and standalone 60 FPS replay renderer (`scripts/render-kv-bench.py`).

## [0.91.0] - 2026-12-30

### Settings Overhaul — Grouped Scoped Navigation & Remote Node System Ops
- **SET-1 — Grouped 4-Section / 11-Tab Settings Shell & Scope Clarity (`dashboard/src/components/SettingsDialog.tsx`, `dashboard/src/components/settings/`, `dashboard/src/styles/studio-settings.css`, `tests/test_ui_e2e.py`):**
  - Widened Settings `<dialog>` to `min(1180px, 94dvw) × min(820px, 88dvh)` with a grouped `224px` left rail (`Cluster & Routing`, `Integrations & Security`, `Host & Operations`, `Preferences`), uniform `SettingsSectionHeader` scope badges (`CLUSTER-WIDE`, `ROUTER HOST · <host>`, `NODE · <host>`, `THIS BROWSER`), 2-column `.settings-row` alignment, and a sticky `SettingsSaveBar` (`Unsaved changes`, Discard, Save & Apply Live).
  - Split overloaded tabs into focused panes: `RoutingGuardsPane` (adds `health_offline_threshold` & `health_online_threshold` hysteresis controls), `ClientsApiPane`, `VaultSecretsPane` (write-only AES-256-GCM credentials), `AuditSandboxesPane` (moved Supply-Chain & CVE Audit + new **Node Sandbox & Workspace ACL Posture** table), `SecurityKeysPane` (Auth, Keys & TLS), and `SecuritySystemPane` (`mode="security" | "updates" | "all"` for `Updates & Doctor`).
- **SET-2 — Agent-Proxied Services, Logs & Sandbox Posture (`backend/shared/system_ops.py`, `backend/agent/system_ops_routes.py`, `backend/router/system_ops_api.py`, `backend/router/settings_api.py`, `tests/test_settings_overhaul.py`, `tests/test_ui_e2e.py`):**
  - Added `GET /system/services`, `GET /system/logs`, `POST /system/services/{target}/restart`, and `GET /system/posture` on `splitch-agent` (behind `_agent_auth_middleware`, redacting secrets on the agent, rejecting `target=router` with HTTP 400/422).
  - Extended router `GET /api/system/services`, `GET /api/system/logs`, and `POST /api/system/services/{target}/restart` with `?node_id=` proxying (defaulting to Router Host `__router__` with 1-click node switcher pills in `SystemLogsServicesPane`), added `GET /api/system/posture` parallel aggregation, and exposed `host_label`, `node_id`, `scope`, `router_host_label`, and `router_platform` across Pydantic and TypeScript schemas.
  - Added **Update Branch (`main` / `dev`)** switcher in **Settings → Updates & Doctor** (`PATCH /api/settings`, `GET /api/system/update-status?branch=`, `POST /api/system/update-cluster`, `POST /system/update`), supporting clean `main` ↔ `dev` branch switching with dirty-tree & signed-update guards (`tests/test_update_branch_switch.py`, `tests/test_ui_e2e.py`).
  - Added `backend/agent/system_ops_routes.py` and `backend/shared/system_ops.py` to `scripts/check-release-gate.sh`.

### Backend Modularization — `engines`, `updater`, and `cli_commands` Packages
- **ARCH-1 — Split `backend/shared/engines.py` into `backend/shared/engines/` (`tests/test_v091_modularization.py`):**
  - Decomposed the 2,127-line engine monolith into focused single-responsibility submodules (`models.py`, `common.py`, `llama.py`, `service.py`, `sd.py`, `mlx_ollama.py`, `detect.py`, `install.py`) with 100% public & internal symbol parity re-exported from `backend/shared/engines/__init__.py`.
  - Preserved `mlx_server.py` shim path resolution (`parents[1]`) and `install_llama_service(host="127.0.0.1")` loopback default.
- **ARCH-2 — Split `backend/shared/updater.py` into `backend/shared/updater/` (`tests/test_v091_modularization.py`):**
  - Decomposed the 2,474-line updater/doctor monolith into focused submodules (`models.py`, `env.py`, `probes.py`, `doctor.py`, `services.py`, `bundle.py`, `git_ops.py`, `rollback.py`) with 100% symbol parity via `backend/shared/updater/__init__.py`.
- **ARCH-3 — Modularize `backend/cli.py` into `backend/cli_commands/` (`tests/test_v091_modularization.py`):**
  - Extracted CLI command handlers into `backend/cli_commands/` (`common.py`, `runtime.py`, `services.py`, `tls.py`, `secrets.py`, `ops.py`, `desktop.py`), retaining `backend/cli.py` as a thin argparse entrypoint + facade compatible with `pyproject.toml` and PyInstaller (`infra/windows/splitch.spec`).
- **SEC-1 — Release Gate Parity for Split Security Modules (`scripts/check-release-gate.sh`, `tests/test_v091_modularization.py`):**
  - Extended `scripts/check-release-gate.sh` to guard `backend/shared/updater/*`, `backend/shared/engines/*`, `backend/cli_commands/tls.py`, and `backend/cli_commands/secrets.py` so zero security-sensitive code escapes human/cross-family review gates.

## [0.90.0] - 2026-12-30

### Public Beta Release — Cross-Platform Hardware Validation, WDDM Telemetry Fixes & Live Demos
- **YIELD-1 — VRAM-Pressure Early-Yield Before PCIe Spill (`backend/router/policy.py`, `backend/router/telemetry.py`, `tests/test_live_hardening_v0891.py`):**
  - Added `is_external_vram_busy()` early-yield guard: when `yield_on_gaming` is enabled and an LLM is loaded, non-LLM VRAM `>= 1,536 MB` combined with `< 2,048 MB` free VRAM immediately triggers `gpu_busy_app` eviction *before* a launching 3D game exhausts VRAM and spills Vulkan/DX12 heaps over PCIe into system RAM.
- **WIN-1 — Windows 11 WDDM PDH `DWORD` `restype` & Per-Process VRAM Merge (`backend/shared/gpu_probe.py`, `tests/test_windows_parity_v3.py`, `docs/wiki/Support-Matrix.md`):**
  - Fixed `pdh.dll` `ctypes` return-type sign-extension (`wintypes.DWORD`) so `PDH_MORE_DATA` (`0x800007D2`) succeeds reliably on 64-bit Windows 11.
  - Added `_merge_windows_pdh_processes()` to backfill real Win32 PDH per-process VRAM onto WDDM `nvidia-smi pmon` rows (`reclaimable_llm_mb` and `non_llm_vram_mb` accurate under WDDM).
  - Promoted **Windows 11 (x64) NVIDIA (CUDA)** to **`hand-tested`** in `docs/wiki/Support-Matrix.md` after empirical 7-tier validation (`install.ps1` cold install, mixed RTX 4090 + AMD Radeon 610M detection, CUDA `13.5` `llama-server` loopback proxy, OpenAI/Anthropic/Responses streaming + tool calls, Gaming-Mode yield/recovery, and Win32 AppContainer + Job Object isolation).
- **DEMO-2 — Dual-Screen PiP+Zoom Demo Pipeline & Uncensored-Model Scrubber (`scripts/record-demos.py`, `docs/assets/demos/`, `README.md`):**
  - Extended `scripts/record-demos.py` with `abliterated`/`uncen` scrubbing, `--proxy-only` live OBS capture mode with continuous failover pinging, and `--compose` 5-beat `1920x1080` PiP + zoom + fast-forward compositor.
  - Published live `v0.90.0` demos (real dual-screen Gaming-Mode Auto-Yield, KV-Prefix Resume speedup, and Unified OpenAI/Anthropic live routing traces) in `README.md`.

## [0.89.4] - 2026-12-30

### Overview NodeCard Polish & Automated Live Demo Recorder
- **UI-1 — Fix NodeCard Grid Alignment, Descender Clipping & Multi-GPU Label Truncation (`dashboard/src/styles/base.css`, `dashboard/src/styles/studio-settings.css`, `dashboard/src/App.tsx`, `tests/test_ui_e2e.py`):**
  - Added `grid-template-rows: auto 1fr auto` to `.node-card`, `align-content: start` to `.node-card__body`, and right-aligned wrapping `.node-card__badges` to eliminate dead vertical header gaps when adjacent cards differ in height.
  - Removed `text-box: trim-both cap alphabetic` from `.meter__label`, `.meter__val`, and `.meter__sub` so descenders (`y`/`g`/`p`, e.g., `"Unified memory pool"`) never clip.
  - Dropped the redundant vendor pill in `.gpu-subrow`, widened column 1 to `minmax(170px, 1.8fr)`, and trimmed `"GeForce "` / `" N-Core Processor"` boilerplate so multi-GPU device names stay legible at `1280px`.
- **DEMO-1 — Automated Privacy-Scrubbing Demo Recorder (`scripts/record-demos.py`):**
  - Added `scripts/record-demos.py` using Headless Chromium CDP + `ffmpeg` over a local RFC 5737 IP/path-scrubbing reverse proxy to capture reproducible live `.mp4` and `.webp` clips for Gaming-Mode yield, KV-prefix resume, and unified OpenAI/Anthropic routing traces.

## [0.89.3] - 2026-12-30

### Apple Silicon MLX Auto-Idle Unload & Live Metal GPU Utilization
- **MAC-1 — MLX-LM `--sleep-idle-seconds` Auto-Unload Watchdog (`backend/shared/mlx_server.py`, `tests/test_live_hardening_v0891.py`):**
  - Added `--sleep-idle-seconds` (default `600`s via `SPLITCH_MLX_IDLE_SECONDS`, matching `llama-server`) and non-blocking `MlxModelManager.evict_if_idle()` daemon watchdog so idle MLX models release Metal unified RAM (`gc.collect()` + `mx.clear_cache()`) instead of holding 9+ GB indefinitely in macOS compressed memory.
- **MAC-2 — Apple Silicon Live Metal GPU Utilization (`backend/shared/gpu_probe.py`, `tests/test_live_hardening_v0891.py`):**
  - Added `parse_mac_ioaccelerator_util()` querying `ioreg -r -c IOAccelerator -d 2` (`"Device Utilization %"`) inside `_collect_mac_gpu_async()` instead of reporting hardcoded `0.0%`.

## [0.89.2] - 2026-12-30

### ROCm 10.2 Telemetry Hardening, AMD Linux Doctor Hints & Windows CI Fix
- **AMD-1 — ROCm 10.2 `rocm-smi` Discovery, Deprecation-Prefix Stripping & `doctor` Remediation (`backend/shared/gpu_probe.py`, `backend/shared/updater.py`, `docs/wiki/Support-Matrix.md`, `tests/test_live_hardening_v0891.py`):**
  - Added `_find_rocm_bin()` checking both `$PATH` and `/opt/rocm/bin/{amd-smi,rocm-smi}` so systemd services on Arch/CachyOS/Ubuntu detect ROCm tools reliably.
  - Updated `parse_rocm_json()` to strip ROCm 10.1+ `WARNING:` stdout prefixes before JSON parsing and mark integrated APUs (`Card SKU: RAPHAEL`, `<= 1024 MiB`) as `is_unified=True` so mixed NVIDIA dGPU + AMD iGPU hosts retain `cuda`.
  - Updated `run_doctor()` (`_detect_accelerator()`) to fall back to `probe_linux_drm_sysfs()` on Linux and surface actionable distro-matched install commands (`pacman` / `apt` / `dnf`) when an AMD GPU is present without `amd-smi`/`rocm-smi` or a Radeon Vulkan ICD.
  - Fixed Windows `Path.home()` portability in `tests/test_live_hardening_v0891.py`.

## [0.89.1] - 2026-12-30

### Live Cluster Bugfixes & `v0.89.0` Benchmark Refresh
- **LIVE-1 — Fix Gaming-Mode Toggle `TypeError` & Instant OFF Cooldown Clear (`backend/router/telemetry.py`, `tests/test_live_hardening_v0891.py`):**
  - Fixed `ClusterState.update_control(gaming_mode=True)` crashing with HTTP 500 `TypeError` (missing `node.telemetry` argument to `_auto_evict_loaded_models`), and cleared `yield_until_ts` / `gaming_yield` / `*_gpu_cooldown` immediately when Gaming Mode is explicitly toggled `False`.
- **LIVE-2 — Migrate Linux Systemd Drop-In to Loopback (`backend/shared/updater.py`, `tests/test_live_hardening_v0891.py`):**
  - Extended `reconcile_os_services()` to also migrate `~/.config/systemd/user/splitch-llama.service.d/99-splitch-runtime.conf` from `--host 0.0.0.0` to `--host 127.0.0.1`, ensuring upgraded workers with runtime overrides bind strictly loopback.
- **LIVE-3 — Unify Duplicate `_is_amd_igpu()` & Add Radeon 610M Support (`backend/shared/gpu_probe.py`, `tests/test_live_hardening_v0891.py`):**
  - Removed shadowed duplicate `_is_amd_igpu()` definition and unified Linux/Windows APU detection (including `610m` / `raphael`) so mixed NVIDIA dGPU + AMD iGPU hosts retain `cuda` backend recommendation.
- **LIVE-4 — Refresh Live Cluster Benchmarks & KV Script Fix (`scripts/bench_kv_resume.py`, `docs/wiki/Benchmarks.md`, `README.md`, `docs/wiki/Home.md`):**
  - Fixed `scripts/bench_kv_resume.py` to strip `<node>/` model prefixes before calling `/api/kv/nodes/{node}/save|restore`.
  - Refreshed `docs/wiki/Benchmarks.md`, `README.md`, and `docs/wiki/Home.md` with empirical `v0.89.0` measurements including direct raw-engine baseline vs Splitch router overhead (`-1.14%`), KV-prefix resume (`13.2×`–`22.7×`), and Gaming-Mode yield (`23.6 ms`).

## [0.89.0] - 2026-12-29

### Full-Surface Security Audit #2 (Execution, Sandbox, Media, KV, Swarm, Agent CSRF & Updater)
- **AUD2-1 & AUD2-2 — MCP Subprocess Secret Scrubbing, URL Guard & Tainted-Turn Approval (`backend/shared/mcp_stdio.py`, `backend/router/mcp_api.py`, `backend/router/chat_context.py`, `tests/test_security_v089.py`):**
  - Switched `build_stdio_mcp_env()` and `probe_mcp_server()` to scrubbed base environments (`build_scrubbed_sandbox_env()`) and dangerous-key filtering (`LD_PRELOAD`, `PYTHONSTARTUP`, `NODE_OPTIONS`, `BASH_ENV`), preventing `SPLITCH_*` / cloud secrets from leaking into stdio MCP subprocesses.
  - Validated HTTP/SSE MCP URLs (`validate_mcp_http_url`) across `POST /api/mcp`, `POST /api/mcp/import-json`, and `probe_mcp_server`, blocking non-`http(s)` schemes and cloud metadata hosts including IPv4-mapped IPv6 and decimal/hex/octal IPv4 literals.
  - Required HITL approval in `requires_tool_approval()` for local `mcp__*` tool calls whenever a turn is tainted (`turn_tainted` or `has_local_file_reads`), verified by `tests/test_security_v089.py`.
- **AUD2-3 — Cross-Platform Sandbox Hardening (`backend/agent/tools.py`, `backend/agent/win_sandbox.py`, `tests/test_security_v089.py`):**
  - Added `(deny file-write* (subpath ".../.git"))` to macOS Seatbelt profiles, closed `workspace_subpath` `.git`/`.aws` bypasses in `exec_fs_tool()`, added `--tmpfs /mnt` + sensitive-dir overlays to WSL-bwrap, and made Windows AppContainer sensitive-dir `icacls /deny` fail closed, verified by `tests/test_security_v089.py`.
- **AUD2-4 & AUD2-5 — Engine Runtime Config & Strata Supply-Chain Hardening (`backend/agent/engine_config_routes.py`, `backend/shared/strata_manager.py`, `backend/agent/strata_routes.py`, `tests/test_security_v089.py`):**
  - Blocked `\n`/`\r`/`%` systemd directive injection and sensitive/system directories in `slot_save_path` (regardless of `kv_paging_enabled`), and changed systemd fallback `--host` from `0.0.0.0` to `127.0.0.1`.
  - Validated Strata `version` against strict SemVer/`latest` and manifest `version`/`archive` tokens before downloading, scrubbed `strata_env()`, and required existing metacharacter-free files for Strata `model_path`, verified by `tests/test_security_v089.py`.
- **AUD2-6, AUD2-7 & AUD2-8 — Media Proxy Allowlist, Output URL SSRF Guard & KV Hardening (`backend/router/media_api.py`, `backend/agent/media_routes.py`, `backend/router/kv_api.py`, `backend/agent/kv_routes.py`, `tests/test_security_v089.py`):**
  - Enforced strict same-origin/proxy-path validation (with `unquote()` / `%2f` / `%5c` / link-local checks) and unauthenticated fetching on `sd-server` output URLs, forced `_resolve_node_media_url()` through `{agent_url}/media/proxy` over spoofed telemetry URLs, and blocked `..` segments in HF `repo_id`.
  - Added strict allowlist (`v1/images/*`, `v1/videos/generations`, `upload/image`, `prompt`, `view`, `history/<id>`), loopback target verification, and body/response caps to `/media/proxy/{path:path}`.
  - Validated KV `key`/`target_key` upfront in `kv_api.py`, moved `kv_import_blob` header/build/context validation before temp-file creation, and blocked symlink escapes in KV export/fork/scan (`tests/test_security_v089.py`).
- **AUD2-9 & AUD2-10 — Swarm Workspace Isolation, Taint Propagation & Bounds (`backend/router/swarm.py`, `backend/router/chat_builtin_tools.py`, `backend/router/chat_stream_runner.py`, `tests/test_security_v089.py`):**
  - Enforced strict `conv.exec_node` binding (no silent cross-node failover or LLM `node_id` override), execution-time `tools_enabled`/`web_search_enabled`/`readonly`/Plan-Mode enforcement, agent-proxied stdio MCP routing (never router-local fallback when bound node is offline), parent-turn and `depends_on`/board taint propagation into workers, `MAX_WORKERS_PER_RUN` / `MAX_WORKER_WAKE_TURNS` caps, and run-scoped `cancel_agent`, verified by `tests/test_security_v089.py`.
- **AUD2-11 & AUD2-12 — Keyless Agent CSRF Guard & Updater Hardening (`backend/agent/main.py`, `backend/shared/updater.py`, `tests/test_security_v089.py`):**
  - Added Invariant 2 CSRF guard to keyless loopback `_agent_auth_middleware` (blocking cross-site Fetch Metadata, non-`http(s)`/foreign/null Origins, and browser-simple content types) and failed closed (`403`) on unauthenticated `/system/update` & `/system/rollback`.
  - Enforced strict hex-SHA validation + `--end-of-options` + `SPLITCH_REQUIRE_SIGNED_UPDATES=1` commit signature checks in `perform_rollback()`, fail-closed `_dirty_entries()` on `git status` error, SemVer + path-confinement + byte-cap checks in `_perform_bundle_update()`, `https://` + `--` checks on `install_meta.json` `repo_url`, and CR/LF rejection in `reconcile_os_services()`, verified by `tests/test_security_v089.py`.

## [0.88.0] - 2026-12-29

### Reproducible Raw-Engine Baseline & Router Overhead Benchmarking
- **BENCH-1 — Direct Raw-Engine Baseline & Overhead Deltas (`scripts/bench_compare.py`, `tests/test_bench_scripts.py`):**
  - Added `--raw-engine-url`, `--raw-model` (with automatic `/v1/models` discovery fallback), and `--raw-api-key` to `scripts/bench_compare.py` so users can measure the exact same workload + concurrency matrix directly against an underlying inference engine alongside Splitch.
  - Added `raw_baseline` and `router_overhead` (`ttft_delta_ms`, `ttft_overhead_pct`, `tok_s_delta`, `tok_s_delta_pct`) to JSON output and a `### Raw Engine Baseline & Router Overhead` comparison table to Markdown output, verified by `tests/test_bench_scripts.py`.

## [0.87.0] - 2026-12-29

### Heterogeneous Cluster Chaos & Recovery Verification Suite
- **CHAOS-1 — Automated Multi-Node Chaos, Admission Control & Recovery Suite (`tests/test_cluster_recovery.py`):**
  - Added 6 spec-first integration tests (zero internal mocks) running real `backend.router.app:app`, `ClusterState`, `resolve_route`, `forward_inference`, and `handle_anthropic_messages` against two live heterogeneous loopback nodes (`gpu-rig` Linux NVIDIA 24 GB + `mac-mini` Apple Silicon 16 GB unified).
  - Empirically verifies concurrent multi-node OpenAI/Anthropic SSE streaming with zero leaked `GpuSlotLease`s, VRAM double-booking prevention (`gpu-rig_vram_low` spillover while leases are active), mid-load Gaming-Mode & telemetry auto-yield (`non_llm_vram_mb`), pre-first-chunk HTTP `503` and socket-refusal failover, `health_offline_threshold=3` / `health_online_threshold=2` hysteresis, circuit breaker tripping & reset, fast fail on total cluster outage, and full residency recovery.

## [0.86.0] - 2026-12-29

### Cross-Engine API Protocol Conformance Suite & Streaming Reliability Fixes
- **CONF-1 — Cross-Engine API Protocol Conformance Suite (`tests/test_api_conformance.py`):**
  - Added 31 spec-first protocol conformance tests (zero internal mocks) running real `backend.router.app:app` → real loopback `uvicorn` `backend.agent.main:app` (Ed25519 `req3:` auth) → real loopback engine stubs across `llama-server` (`/engine/proxy/*`), `strata` (`/strata/proxy/*`), and `mlx-lm` (`/mlx/proxy/*`).
  - Covers `/v1/models`, `/v1/chat/completions` (JSON + SSE + multi-round tools + `json_object`/`json_schema` + multimodal `image_url`/`image`/`input_image`), `/v1/responses` (JSON + SSE), `/v1/messages` (`claude-*` mapping, JSON + full Anthropic SSE lifecycle + multi-round `tool_use`/`tool_result`), `/v1/messages/count_tokens`, `/v1/completions`, `/v1/embeddings`, `/infill`, upstream error propagation (`400`/`429`/`500`), and mid-stream cancellation.
- **CONF-2 — Fix Streaming Anthropic Error Propagation & Mid-Stream GPU Lease Leak (`backend/router/anthropic_api.py`, `backend/router/proxy.py`, `backend/router/http_utils.py`, `tests/test_api_conformance.py`):**
  - Fixed `POST /v1/messages` (`stream=True`) silently converting upstream `400`/`429`/`500` errors into fake `200 OK` empty Anthropic SSE streams; upstream `>= 400` responses now propagate status + body, record trace, and release `GpuSlotLease`.
  - Added `LeaseGuardedStreamingResponse` in `backend/router/http_utils.py` (wired into both `anthropic_api.py` and `proxy.py`) so mid-stream client disconnects deterministically release `GpuSlotLease` (`active_model_slots`, `reserved_vram_mb`, `in_flight`) and close the async iterator and upstream socket in `__call__`'s `finally:`.

## [0.85.0] - 2026-12-29

### Docs & Visual Parity, Hold-on-`dev` Policy & Zero-Duplicate CI
- **CI-1 — Eliminate Duplicate `main` CI Runs & Enforce Hold-on-`dev` Policy (`.github/workflows/ci.yml`, `AGENTS.md`, `scripts/check-release-gate.sh`):**
  - Scoped `push` CI triggers in `.github/workflows/ci.yml` to `dev` only (with `paths-ignore` for docs-only commits and `workflow_dispatch`), keeping `pull_request` on `main` so FF-merging an already-green `dev` commit to `main` never re-runs all 8 jobs twice.
  - Updated `AGENTS.md` and `scripts/check-release-gate.sh` to require an explicit `Reviewed-By:` trailer on tip for **all** merges to `main` (eliminating unprompted pre-`1.0` auto-merges).
- **DOC-1 — Reconcile Hardware Claims, Auth Guidance, Maturity Scope & Screenshots (`README.md`, `docs/wiki/Home.md`, `docs/wiki/Clients-and-Integrations.md`, `docs/wiki/Support-Matrix.md`, `scripts/capture-screenshots.py`, `docs/assets/screenshots/*`):**
  - Aligned `README.md` and `docs/wiki/Home.md` hardware claims with `docs/wiki/Support-Matrix.md`, fixed `Home.md` benchmark version drift (`v0.38.0` → `v0.63.0`), updated `Clients-and-Integrations.md` for auto-generated `sp_*` API keys + Cluster-CA HTTPS, updated `README.md` security bullets for `v0.84.0` (`sha256$`/`scrypt$`, `/engine/proxy/*`, WS tickets), and reconciled Core vs Beta/Experimental maturity labels.
  - Replaced hardcoded `v0.53.0` in `scripts/capture-screenshots.py` with dynamic `backend.version.__version__` and refreshed all 11 dashboard screenshots to `v0.85.0`.

## [0.84.0] - 2026-12-29

### Security & Release-Gate Hardening (All 6 `v0.83.6` Audit Findings)
- **SEC-1 — Loopback `llama-server` & Signed Agent `/engine/proxy/*` (`backend/agent/main.py`, `backend/router/telemetry.py`, `backend/cli.py`, `backend/shared/engines.py`, `backend/shared/cluster_join.py`, `backend/shared/updater.py`, `install.sh`, `install.ps1`, `tests/test_security_v084.py`):**
  - Added allowlisted, Ed25519-authenticated streaming SSE/JSON proxy `/engine/proxy/{path:path}` on `splitch-agent` (explicitly blocking `/slots/*`, `/props`, and admin routes).
  - Updated `ClusterState.resolve_upstream_target()` to route all `agent_url`-backed nodes through signed `/engine/proxy/*` (keeping direct `engine_url` fallback only for standalone external engines without an agent).
  - Changed `engine install-service`, `install.sh`, `install.ps1`, and `cluster_join.py` defaults from `0.0.0.0` to `127.0.0.1`, restricted `install.ps1` Windows Firewall rules to `-Profile Private` on `$AgentPort` only, and migrated existing `0.0.0.0` services via `reconcile_os_services()`.
- **SEC-2 — Join-Token Node Binding & CSR Anti-Spoofing (`backend/router/provision_api.py`, `backend/router/app.py`, `tests/test_security_v084.py`):**
  - Added `JoinTokenManager.consume_token()` returning token metadata (`node_hint`), enforced `node_hint` matching (`403`), refused existing node overwrites via join token (`409`; admin auth required), and blocked `agent_url` collisions with router-owned addresses (`403`) or enrolled peers (`409`) *before* `sign_agent_csr()`.
- **SEC-3 — Ed25519 `req3:` Node & Query Binding + Legacy `req:` Removal (`backend/shared/secrets.py`, `backend/router/telemetry.py`, `backend/agent/main.py`, `tests/test_security_v084.py`, `tests/test_secrets.py`):**
  - Upgraded router→agent Ed25519 request signing to `req3:{ts}:{nonce}:{node_id}:{METHOD}:{path?query}:{body_sha256}` with `X-Splitch-Auth-Node` verification against agent `NODE_ID`, auto-generated nonces, and removed the replay-less legacy `req:` branch.
- **SEC-4 — Fast `sha256$` Auto-Generated Keys, Off-Loop `scrypt$`, & Bearer Rate Limiting (`backend/router/auth.py`, `backend/router/app.py`, `tests/test_security_v084.py`, `tests/test_auth_matrix.py`):**
  - Switched auto-generated 256-bit `sp_*` router keys in `rotate_router_api_key()` to salted `sha256$`, added `resolve_auth_method_async()` offloading legacy `scrypt$` verification via `asyncio.to_thread`, and applied per-IP sliding-window `429` rate limiting (`Retry-After`) to failed bearer/`X-API-Key` attempts.
- **SEC-5 — Removed WebSocket `?token=` Query Auth (`backend/router/app.py`, `tests/test_auth_matrix.py`, `tests/test_security_v084.py`):**
  - Removed query-string `?token=` acceptance in `_is_ws_authenticated()` (enforcing Security Invariant 9; clients use single-use `?ticket=` from `POST /api/auth/ws-ticket`, headers, or session cookie).
- **SEC-6 — Hardened `check-release-gate.sh` (`scripts/check-release-gate.sh`, `tests/test_security_v084.py`):**
  - Expanded sensitive path coverage to include `auth.py`, `policy.py`, `provision_api.py`, `mcp_api.py`, `settings_api.py`, `system_ops_api.py`, `review_api.py`, `security_audit.py`, `tools.py`, `win_sandbox.py`, `kv_routes.py`, `tls.py`, `cluster_join.py`, `engines.py`, `archive.py`, `runtime_manifest.py`, `scripts/check-release-gate.sh`, and `.github/workflows/*`, and required `Reviewed-By:` on or after the latest sensitive commit SHA.

## [0.83.6] - 2026-12-27

### Zero Flashing PowerShell / Console Windows on Windows Async Subprocesses
- **WIN-6 — Enforce `CREATE_NO_WINDOW` on All Cross-Platform Async Subprocesses & Cache Async Windows CIM Probe (`backend/shared/gpu_probe.py`, `backend/shared/mcp_stdio.py`, `backend/agent/main.py`, `backend/agent/tools.py`, `backend/agent/media_routes.py`, `backend/agent/jeveration_routes.py`, `backend/router/mcp_api.py`, `backend/router/provision_api.py`, `tests/test_windows_hardening.py`):**
  - Added `**win_async_subprocess_kwargs()` (`CREATE_NO_WINDOW`) to `gpu_probe._run_async()` (eliminating the blank PowerShell window flashed during Windows iGPU telemetry polling) and every other cross-platform `asyncio.create_subprocess_exec` / `create_subprocess_shell` call across `backend/`.
  - Shared the 30s `_WIN_CIM_CACHE` with `_collect_windows_cim_async()` so Windows iGPU hosts don't spawn PowerShell on every 5s telemetry tick.
  - Added an AST regression gate (`test_all_async_subprocesses_pass_win_async_subprocess_kwargs`) in `tests/test_windows_hardening.py`.

## [0.83.5] - 2026-12-27

### Windows Cluster Self-Restart, UTF-8 BOM Immunity & Unlimited Task Runtime
- **WIN-3 — Detached Windows Scheduled Task Restart on Update (`backend/shared/updater.py`, `tests/test_updater_v063.py`):**
  - Added a `win32` branch (`_restart_win_scheduled_tasks` + `_build_win_task_restart_script`) in `_restart_active_services()` so Windows nodes running `SplitchAgent` / `SplitchRouter` under Task Scheduler cleanly self-restart via a detached hidden PowerShell helper after **Update All Nodes** (fixing post-update version mismatch where the old `pythonw.exe` stayed alive) and case-insensitively deduplicated router restart checks.
- **WIN-4 — PowerShell 5.1 UTF-8 BOM Immunity (`backend/shared/updater.py`, `backend/shared/cluster_join.py`, `backend/agent/main.py`, `backend/shared/breadcrumb.py`, `tests/test_updater_v063.py`):**
  - Switched `install_meta.json`, `desktop.json`, `agent_launch.json`, and breadcrumb JSON readers to `encoding="utf-8-sig"` so files written by PowerShell 5.1 `Set-Content -Encoding UTF8` (UTF-8 BOM) never silently wipe `router_public_key` or `branch`.
- **WIN-5 — Unlimited Runtime & Crash-Restart Task Policy in `install.ps1` (`install.ps1`, `tests/test_updater_v063.py`):**
  - Upgraded `install.ps1` `SplitchAgent` task registration to use `Register-ScheduledTask` with `New-ScheduledTaskSettingsSet -Hidden -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit (New-TimeSpan -Seconds 0) -StartWhenAvailable` (preventing Windows' default 72-hour task kill).

## [0.83.4] - 2026-12-27

### Single-Branch Git Fetch & Cluster Update Reliability Fix
- **UPD-1 — Explicit Refspec Fetch & Branch Name Validation (`backend/shared/updater.py`, `tests/test_updater_v063.py`):**
  - Updated `check_update()` to fetch with an explicit refspec (`git fetch --quiet -- <remote> +refs/heads/<branch>:refs/remotes/<remote>/<branch>`) so single-branch / `--depth 1` clones created by `install.sh` and `install.ps1` always materialize `refs/remotes/origin/<branch>` instead of failing with `Remote ref 'origin/<branch>' not found (run with fetch enabled)` during **Update All Nodes**.
  - Added fail-closed branch name validation (rejecting leading `-`, `..`, whitespace, or empty branch names) and detached `HEAD` fallback to `main`, verified by `tests/test_updater_v063.py`.

## [0.83.3] - 2026-12-27

### Compact Cross-OS Tray Tooltip
- **TRAY-2 — Drop Redundant `API:` Line & Fit All Nodes in Tooltip (`backend/desktop/tray.py`, `tests/test_desktop.py`):**
  - Removed the redundant `API: .../v1` line from `TrayController.tooltip_summary()` across Linux, macOS, and Windows (already shown in the right-click menu) and filled `_format_pystray_tooltip()` dynamically up to Windows' 127-character `NOTIFYICONDATAW.szTip` limit so multi-node clusters display cleanly on Windows.

## [0.83.2] - 2026-12-27

### Windows/macOS Tray Tooltip Fix
- **TRAY-1 — Fix Character-by-Character Tooltip Unpacking (`backend/desktop/tray.py`, `tests/test_desktop.py`):**
  - Fixed `pystray` tooltip formatting (`_format_pystray_tooltip`) where `*body[:2]` unpacked the first 2 characters (`R\no`) of the tooltip string instead of splitting on newlines (`body.splitlines()[:2]`).

## [0.83.1] - 2026-12-27

### Headless Windows Services, Live File Logging, Elevated Auto-Firewall & Worker Engine Autostart
- **WIN-1 — Headless Windows Scheduled Tasks & Live Log Routing (`backend/shared/engines.py`, `backend/cli.py`, `install.ps1`):**
  - Updated `install_llama_service` on Windows to pass `--log-file <data_root>/logs/llama-server.log`, set `-Hidden`, and launch `llama-server.exe` via `conhost.exe --headless` (zero visible console windows).
  - Updated `_win_register_task`, `_cmd_service`, `cluster_join.py`, and `install.ps1` to pass `-Hidden` and use `pythonw.exe` (zero console windows), and routed `sys.stdout`/`sys.stderr` under `pythonw.exe` in `_cmd_agent` to a rotating `<data_root>/logs/agent.log` so `splitch logs` and Live System Logs stay live.
- **WIN-2 — Elevated Auto-Firewall & Worker Engine Service on Join (`install.ps1`, `install.sh`):**
  - Auto-created Windows Defender Firewall inbound rules (`8090`/`8081`) when `install.ps1 -Join` runs elevated, and invoked `splitch engine install-service --host 0.0.0.0` during `-Join -InstallService` (`install.ps1`) / `--join --install-service` (`install.sh`) so newly joined workers immediately come online with `engine_healthy: true`.
- **FIX-1 — Exact CLI Token Match in `_stop_standalone_runtime_processes` (`backend/shared/cluster_join.py`, `tests/test_seamless_lifecycle.py`):**
  - Fixed `" up" in cmdline` substring check to exact token `"up" in raw_parts` so concurrent `backend.cli update` processes are never matched.

## [0.83.0] - 2026-12-27

### Seamless Zero-Touch Lifecycle: Unified `finalize_worker_join()`, `reconcile_os_services()`, Non-Admin Windows Persistence & Clear Join-Token Errors
- **LIFE-1 — Canonical `finalize_worker_join()` (`backend/shared/cluster_join.py`, `backend/cli.py`, `tests/test_seamless_lifecycle.py`):**
  - Unified `splitch join`, `splitch agent --join`, `install.ps1 -Join`, and `install.sh --join` around `finalize_worker_join()`, stopping local `splitch up` / loopback `agent` / loopback `tray`, flipping `desktop.json` to `mode="remote"` + `router_url`, rewriting stale `agent_launch.json` (`--host 0.0.0.0`, `node_id`, `role`, `SPLITCH_ROUTER_PUBLIC_KEY`), and retargeting the tray to the remote router.
- **LIFE-2 — Idempotent `reconcile_os_services()` (`backend/shared/updater.py`, `backend/cli.py`, `install.ps1`, `install.sh`):**
  - Automatically invoked by `splitch update`, `splitch doctor --fix`, `install.ps1`, and `install.sh` to repair stale `desktop.json` on joined workers, enforce `--host 0.0.0.0` in `agent_launch.json`, ensure `LLAMA_CACHE` and `/opt/homebrew/bin` `PATH` in `com.splitch.llama.plist` / `splitch-llama.service`, and find Homebrew `node`/`npm` during non-interactive dashboard rebuilds.
- **LIFE-3 — Non-Admin Windows Persistence & Clear `401` Join Diagnostics (`install.ps1`, `backend/router/app.py`, `backend/cli.py`):**
  - Added user-level Windows Startup `.lnk` shortcut fallback when `schtasks /Create` fails in non-elevated shells (zero false `[ok]` messages).
  - Updated `POST /api/nodes` middleware to return `"Invalid or expired join token"` when a rejected `X-Splitch-Join-Token` header is sent, and updated `cli.py` to print HTTP error detail bodies.

## [0.82.0] - 2026-12-27

### Cross-Platform Cluster Join Hardening, Pinned CA-SHA256 Bootstrap & Mac Mini TCC `engine_error` Diagnostics
- **JOIN-1 — Cryptographically Pinned Cluster CA Bootstrap (`backend/shared/tls.py`, `backend/router/provision_api.py`, `tests/test_join_hardening.py`):**
  - Added `get_cluster_ca_path_and_sha256()`, `get_server_cert_spki_pin_b64()`, and fail-closed `fetch_and_verify_cluster_ca()` (exact DER SHA-256 match, rejects private keys & malformed PEM).
  - Added auth-exempt `GET /ca.crt` serving only the public Cluster CA PEM.
  - Updated `POST /api/provision/join-token` to emit `-InstallService` on Windows, `--ca-sha256` / `-CaSha256`, `--pinnedpubkey sha256//...` (Linux/macOS), and PowerShell 5.1/7-compatible exact SHA-256 cert pinning callback (Windows).
- **JOIN-2 — Unified `router_public_key` Persistence & `cluster_join.py` Fixes (`backend/shared/cluster_join.py`, `backend/cli.py`, `backend/agent/main.py`):**
  - Added `resolve_router_public_key()` (env var → `install_meta.json["router_public_key"]`) used by both `backend/agent/main.py` and `_enforce_auth_on_exposed_bind()` so services authenticate cleanly with Ed25519 while still failing closed if unauthenticated.
  - Added Windows Task Scheduler (`SplitchRouter`) stop/delete in `_stop_and_disable_local_router()`, real `/health` + TLS + auth probing in `dry_run=True`, create-if-missing `agent_launch.json` with `--host 0.0.0.0`, and `--ca-sha256` / `--install-service` on `splitch join` & `splitch agent --join`.
- **JOIN-3 — Installer Join Parity (`install.ps1`, `install.sh`):**
  - Fixed remote join binds to `--host 0.0.0.0`, added `-CaSha256` / `--ca-sha256`, stopped stale agent PID before relaunch, warned on missing Windows Defender Firewall inbound rules (`8090`/`8081`), and made `install.sh` fail closed on registration errors.
- **DIAG-1 — `engine_error` Diagnostics, macOS `LLAMA_CACHE` Check & Zero-Warning `updater.py` (`backend/shared/models/telemetry.py`, `backend/agent/telemetry_poller.py`, `backend/agent/main.py`, `backend/shared/updater.py`, `dashboard/src/types.ts`, `dashboard/src/App.tsx`, `dashboard/src/styles/base.css`):**
  - Surfaced `llama-server` HTTP 500 errors (such as macOS TCC `Operation not permitted` on `/Volumes/*` or `~/.cache/huggingface`) via `NodeTelemetry.engine_error`, `/health`, and the Overview Node Card instead of silent `engine: unknown`.
  - Added `splitch doctor` check for missing `LLAMA_CACHE` in `com.splitch.llama.plist` and converted `updater.py:914` `httpx.get(verify=...)` to `ssl.SSLContext` (**0 pytest warnings**).

## [0.81.0] - 2026-12-27

### Chat Empty-State Quick Actions, Remaining Table Colgroups, `SSLContext` TLS Verification & Chromium `1280px` Overflow E2E
- **UX-4a — Context-Aware Chat Empty State (`dashboard/src/components/chat/ChatMessageList.tsx`, `ChatTab.tsx`, `App.tsx`, `dashboard/src/styles/chat.css`):**
  - Replaced the bare logo-only empty state with live state-aware actions: `Open Overview` when 0 nodes are online, `Browse Models` when nodes have 0 loaded/available models, and 3 clickable starter prompt chips that populate and focus the composer when ready.
- **UX-4b — Remaining Table Colgroups & Empty Rows (`ModelsTab.tsx`, `App.tsx`, `McpTab.tsx`, `SkillsTab.tsx`, `BenchmarksPane.tsx`, `StrataPane.tsx`, `panels.css`, `studio-settings.css`):**
  - Added explicit empty-state rows to `aliases-table` (`ModelsTab.tsx`, `App.tsx`), added `table-layout: fixed` + `<colgroup>` + `.code-truncate` + `truncateMiddle()` to `mcp-table`, `skills-table`, `bench-table`, and `strata-table`, and removed the residual inline font-size style in `BenchmarksPane.tsx`.
- **UX-5 — `SSLContext` `httpx` Verify & Expanded E2E/Vitest Coverage (`backend/desktop/tray.py`, `backend/router/media_api.py`, `tests/test_desktop.py`, `tests/test_ui_e2e.py`, `dashboard/src/components/__tests__/SchedulesAndShortcuts.test.tsx`):**
  - Converted `tray.py` `_httpx_verify()` and `media_api.py` video generation call to pass `ssl.SSLContext` instead of string CA paths, updated `tests/test_desktop.py` to generate real PEM CAs via `ensure_cluster_ca`, added 3 Vitest tests for `ChatMessageList` empty states (`49/49` passing), and added `test_ui_v081_logs_services_shortcuts_and_1280px_fit` verifying Live System Logs & Background Services UI, `?` Keyboard Shortcuts modal, `ArrowDown` vertical nav-rail focus, and `scrollWidth <= clientWidth + 1` at `1280×800` across all 5 main tables.

## [0.80.0] - 2026-12-27

### Dashboard UX Polish, Modular Settings, Keyboard Shortcuts, Schedules Safety & Zero-Warning Test Suite
- **UX-1 — Modular `SecuritySystemPane` Decomposition (`dashboard/src/components/settings/SecurityKeysPane.tsx`, `ClusterUpdatesPane.tsx`, `SecuritySystemPane.tsx`):**
  - Split the 1,250-line `SecuritySystemPane.tsx` into focused sub-panes (`SecurityKeysPane.tsx`, `ClusterUpdatesPane.tsx`, and existing `SystemLogsServicesPane.tsx`) with zero behavior regressions and zero inline styles.
- **UX-2 — Keyboard Shortcuts Modal (`?`) & Global Shortcuts (`dashboard/src/components/KeyboardShortcutsDialog.tsx`, `dashboard/src/App.tsx`, `dashboard/src/styles/base.css`):**
  - Added native `<dialog closedby="any">` `KeyboardShortcutsDialog` triggered via `?` or the nav-rail footer button, plus global `Ctrl/Cmd+,` (Settings) and `Alt+1..7` (workspace tabs) guarded against editable inputs.
- **UX-3 — Schedules Safety, Datalist & Starter Templates (`dashboard/src/components/SchedulesTab.tsx`, `dashboard/src/components/__tests__/SchedulesAndShortcuts.test.tsx`):**
  - Guarded schedule deletion with conditional `ConfirmDialog`, added `<datalist>` model/alias suggestions from live cluster state, and added 3 1-click starter templates (`Daily Health Digest`, `Hourly Telemetry Check`, `Weekly Model Audit`).
- **UX-4 — Zero-Warning Test Suite (`backend/desktop/tray.py`, `tests/test_security.py`):**
  - Converted `httpx verify=<str>` in `tray.py` to `ssl.create_default_context(cafile=...)` and per-request `TestClient cookies=` in `test_security.py` to `tc.cookies.set(...)` / `tc.cookies.clear()`.

## [0.79.0] - 2026-12-27

### Dashboard UI Polish, Live System Logs Viewer, Service Controls & Design-System Hygiene
- **UI-1 — Authenticated, Redacted System Logs & Service Control API (`backend/router/system_ops_api.py`, `backend/router/app.py`, `backend/shared/models/platform.py`, `dashboard/src/types.ts`, `tests/test_system_logs_and_services.py`):**
  - Added `GET /api/system/logs?target={router|agent|llama|tray}&tail={1..1000}` reading `<data_root>/logs/*.log` (with `journalctl --user` fallback on Linux) and passing every line through `redact_secrets()` + Bearer/`spj_`/token regex scrubbing.
  - Added `GET /api/system/services` (systemd / launchd / Windows Task Scheduler status) and gated `POST /api/system/services/{target}/restart` (enforcing `_assert_ui_update_allowed` and allowlisted targets).
- **UI-2 — Live Logs Viewer & Service Controls UI (`dashboard/src/components/settings/SystemLogsServicesPane.tsx`, `dashboard/src/components/settings/SecuritySystemPane.tsx`, `dashboard/src/styles/studio-settings.css`, `dashboard/src/components/__tests__/SystemLogsServicesPane.test.tsx`):**
  - Added Background Services card (status badge, OS manager label, 1-click Restart with `ConfirmDialog` for `router`) and System Logs viewer (target switcher, line limit, text filter, 3s auto-refresh, copy, download `.log`, `Secrets redacted` badge).
- **UI-3 — Zero-Overflow 1280px Tables (`App.tsx`, `SchedulesTab.tsx`, `NodesProvisionPane.tsx`, `HfCatalogPane.tsx`):**
  - Replaced undefined `.table-wrap` classes with `.table-wrapper.table-wrapper--fit`, added `<colgroup>` column widths to `traces-table`, and added missing `scope="col"` table headers.
- **UI-4 — Accessibility & Keyboard Navigation (`App.tsx`, `SettingsDialog.tsx`, `McpTab.tsx`, `SkillsTab.tsx`, `SchedulesTab.tsx`, `ArtifactPreview.tsx`, `ChatMessageList.tsx`, `MemoryDrawer.tsx`, `SwarmCard.tsx`, `SwarmInspectorPane.tsx`, `WorkspaceExplorer.tsx`, `NodesProvisionPane.tsx`):**
  - Enabled `ArrowUp`/`ArrowDown` navigation on vertical `nav-rail__tabs`, added roving `.focus()` management in `SettingsDialog`, and added descriptive `aria-label` attributes to all icon-only buttons.
- **UI-5 — Design-System Hex Tokens & Complete Inline-Style Migration (`base.css`, `studio-settings.css`, `chat-workspace.css`, `chat-swarm.css`, `GitGraphSection.tsx`, `SplitchLogo.tsx`, `ArtifactPreview.tsx`, `SecuritySystemPane.tsx`, `NodesProvisionPane.tsx`, `MediaEngineDrawer.tsx`, `MemoryDrawer.tsx`, `ArtifactPane.tsx`, `SwarmTile.tsx`, `SwarmTileGrid.tsx`, `SwarmMergeBar.tsx`):**
  - Replaced hardcoded hex colors outside theme pickers with CSS tokens (`--lane-0`..`--lane-5`, `var(--surface-2)`, computed `--bg`/`--text`).
  - Migrated **133** static inline `style={{ ... }}` attributes across all 8 top offender components into semantic CSS classes (`0` remaining across all 8 files).

## [0.78.0] - 2026-12-27

### Windows 11 Performance, Reliability & Efficiency Parity: PDH Per-Process VRAM, Task Scheduler Services, Lock-Safe Updater & Graceful Tray Stop
- **W2-1 — PDH Per-Process GPU VRAM & Multi-GPU PCI Bus IDs (`backend/shared/gpu_probe.py`, `backend/agent/main.py`, `tests/test_windows_parity_v3.py`):**
  - Added `parse_windows_pdh_process_memory()` and extended zero-subprocess Win32 `pdh.dll` queries with `\GPU Process Memory(*)\Dedicated Usage` / `Local Usage`, enabling real `non_llm_vram_mb` Gaming-Mode auto-yield across NVIDIA WDDM, AMD Adrenalin, and Intel UHD/Arc GPUs.
  - Added `LocationInfo` PCI bus ID parsing (`DEVPKEY_Device_LocationInfo`) in Windows CIM so identical dual-GPU hosts aren't deduplicated into one card.
  - Offloaded `psutil.virtual_memory()` and `psutil.cpu_percent()` in `AgentState.poll_once()` to `asyncio.to_thread`.
- **W2-2 & W2-3 — Persistent Windows Services, Log Rotation & `splitch logs` (`backend/shared/engines.py`, `backend/cli.py`, `tests/test_windows_parity_v3.py`):**
  - Implemented Windows Task Scheduler support in `install_llama_service()` (`SplitchLlama`, `ONLOGON`, `RestartCount=3`, `ExecutionTimeLimit=PT0S`).
  - Added unified `splitch service <install|uninstall|status|restart>` (systemd / launchd / Task Scheduler) and `splitch logs [router|agent|llama|tray] [--tail N] [--follow]`, plus 10 MiB / 3-backup `_rotate_log_if_large()` rotation on `splitch up`.
- **W2-4 — Lock-Safe Windows Self-Update & Bundle SHA-256 Updater (`backend/shared/updater.py`, `tests/test_windows_parity_v3.py`):**
  - Added `write_windows_update_helper()` staging detached PowerShell `uv sync` + service restart when live Splitch processes lock `.venv` (`WinError 5`/`32`).
  - Added fail-closed SHA-256-verified GitHub Release updater (`parse_sha256sums`, `verify_sha256_file`, `_perform_bundle_update`) for `mode="bundle"` `.exe` installs.
- **W2-5 — Ghost-Free Graceful Tray Shutdown (`backend/desktop/tray.py`, `backend/desktop/shortcuts.py`, `tests/test_windows_parity_v3.py`):**
  - Added `<data_root>/tray_stop.ts` graceful exit signal and live-WS `tray_restart.ts` watching in `TrayController.watch_status_loop()`, avoiding hard `TerminateProcess` ghost icons on Windows.
- **W2-6 — Win32 AppContainer & WSL `bwrap` Hardening (`backend/agent/win_sandbox.py`, `tests/test_windows_parity_v3.py`):**
  - Aligned `MAX_CMD_STDOUT_BYTES = 64 * 1024`, granted AppContainer `(OI)(CI)RX` on `sys.prefix`/`sys.base_prefix` for Python/uv toolchains, and added `/root`/`/home` `--tmpfs` masks + `.git` `--ro-bind` in `build_wsl_bwrap_argv()`.
- **W2-7 — Gaming-Mode Yield Completeness (`backend/router/telemetry.py`, `backend/router/schedule_runner.py`, `tests/test_windows_parity_v3.py`):**
  - Evicted `sd-server` (`/media/engine/stop`) on gaming yield, triggered `_auto_evict_loaded_models()` on manual `gaming_mode=True`, and fixed `ScheduleRunner._is_node_gaming_yielded()` to read real `NodeTelemetry` fields (`non_llm_vram_mb`, `gpu_util_percent`, `busy_reason == "gaming_yield"`).
- **W2-8 — Inno Setup, HiDPI Manifest & Release Workflow Polish (`infra/windows/splitch.iss`, `infra/windows/splitch.spec`, `.github/workflows/release-windows.yml`, `tests/test_windows_parity_v3.py`):**
  - Updated `splitch.iss` fallback version, added `skipifsilent` on interactive `certutil`, wrote `install_meta.json` (`mode: "bundle"`), cleaned Startup/Start Menu shortcuts on uninstall, stopped `sd-cli.exe`/`python.exe`/`pythonw.exe`, embedded `PerMonitorV2` DPI manifest in `splitchw.exe`, and pinned PyInstaller in `release-windows.yml`.

## [0.77.0] - 2026-12-27

### Windows 11 Full Linux-Parity Release: Live PDH GPU Telemetry, Managed Engine Config, Win32 Job Objects, NTFS Secret ACLs & `install.ps1` Parity
- **WP-1 — Live Windows 11 GPU Telemetry & Loopback Stall Elimination (`backend/shared/gpu_probe.py`, `backend/agent/telemetry_poller.py`, `backend/agent/jeveration_routes.py`, `backend/agent/main.py`, `tests/test_windows_parity_v2.py`):**
  - Added zero-subprocess Win32 `pdh.dll` GPU telemetry (`_collect_windows_pdh_stats_sync`, `parse_windows_pdh_samples`) so Intel UHD/Arc and AMD Adrenalin GPUs on Windows 11 report live GPU utilization % and dedicated/shared VRAM usage.
  - Eliminated the 10–12s Windows loopback stall in `AgentState.poll_once()` by passing a single `listening_loopback_ports()` snapshot into `_collect_engine_models`, `_probe_strata_sidecar`, `_probe_mlx_sidecar` (skipped on non-Darwin when uninstalled), `_collect_media_engine`, and `probe_jeveration_health`.
  - Fixed hybrid laptop backend detection (`recommend_backend_from_gpus` keeps `cuda` on NVIDIA dGPU + iGPU laptops instead of switching to `vulkan`), stopped `summarize_gpus()` from inflating discrete VRAM with iGPU shared RAM, decoded `REG_BINARY` `qwMemorySize`, switched CIM registry lookup to `CurrentControlSet`, added AMD APU detection (`_is_amd_igpu`), avoided caching empty CIM timeouts, and added `"colibri"` to `LLM_PROCESS_TOKENS`.
- **WP-2 — Managed Engine Runtime Config, Clean Swaps & Win32 Process Lifecycle (`backend/agent/engine_config_routes.py`, `backend/shared/subproc.py`, `backend/shared/engines.py`, `backend/shared/updater.py`, `backend/cli.py`, `backend/agent/main.py`, `backend/agent/media_routes.py`, `backend/agent/strata_routes.py`, `backend/shared/strata_manager.py`, `backend/agent/jeveration_routes.py`, `tests/test_windows_parity_v2.py`):**
  - Enabled `GET/POST /engine/runtime-config` on Windows (`kind="managed_process"`, applying `engine_runtime.json` in both `splitch up` and `_restart_managed_llama_process_sync`).
  - Added Win32 `KILL_ON_JOB_CLOSE` Job Object (`attach_to_kill_on_close_job`) in `splitch up` to prevent orphan `agent`/`llama-server` processes, stopped running `llama-server.exe`/`sd-server.exe` before Windows archive swaps (`_stop_windows_managed_engine_procs`), and handled mmap `PermissionError` during Windows GGUF deletion.
  - Preserved sanitized `env` (stripping one-shot `--join-token`) in `agent_launch.json` + added `router.pid`/`router_launch.json` restart parity in `_restart_active_services()`.
  - Fixed Windows `PATH`, `CREATE_NO_WINDOW` (`win_async_subprocess_kwargs`), `.cmd` shim resolution, and `default_data_root()` paths across `media_routes.py`, `strata_routes.py`, `strata_manager.py`, and `jeveration_routes.py`.
- **WP-3 — System Tray, Shortcuts, Notifications & Packaging (`backend/desktop/tray.py`, `backend/desktop/shortcuts.py`, `infra/windows/splitch.spec`, `tests/test_windows_parity_v2.py`):**
  - Eliminated ghost Windows tray icons on `_reexec_tray`, added Per-Monitor-V2 DPI awareness, thread-safe `pystray` update locking, and multi-line tooltips.
  - Fixed `resolve_splitch_gui_cmd()` to upgrade `.cmd`/console shims to `splitchw.exe`/`pythonw.exe` (preventing `Startup\Splitch Tray.lnk` console flashes), wired OneDrive Desktop support (`_windows_desktop_dirs`), set shortcut `WorkingDirectory`, used PowerShell's registered AUMID for Windows 11 Toast notifications, wired `agent.pid` stop/restart in remote mode, and bundled `tzdata` + `uvicorn`/`websockets` submodules in `infra/windows/splitch.spec`.
- **WP-4 — Windows Security, NTFS Owner-Only ACLs, Workspace Tools & Sandbox (`backend/shared/secrets.py`, `backend/shared/tls.py`, `backend/agent/tools.py`, `backend/agent/workspace_acl.py`, `backend/agent/win_sandbox.py`, `backend/agent/workspace_git.py`, `backend/cli.py`, `tests/test_windows_parity_v2.py`):**
  - Added `_harden_windows_private_path()` (NTFS owner-only + SYSTEM `icacls`) to `write_private_bytes()` and TLS `_chmod_private()`.
  - Hardened `win_sandbox.py` to deny `.ssh`/`.aws`/`.gnupg`/`AppData\Local\splitch` inside `%USERPROFILE%` workspaces and handle `.git` files in Swarm worktrees without invalid `(OI)(CI)` flags.
  - Blocked UNC `\\server\share` paths in `resolve_workspace_path()`, case-folded `.git` and `workspace_acl` checks on Windows, hardened `grep_search()` against symlink escape and sensitive files, guarded `list_dir()` against NTFS junction `OSError`, upgraded `kill_proc_tree()` on `nt` to kill recursive child trees, fixed `.sh` post-edit verification on Windows, set UTF-8 decoding in `_run_git()`, and prevented `splitch tls trust` from hanging over headless SSH.
- **WP-5 — `install.ps1` Parity with `install.sh` (`install.ps1`, `tests/test_windows_parity_v2.py`):**
  - Added `[Alias("EngineBackend")]`, `-AgentPort`, `-EnginePort`, `-InstallService` (Windows logon Scheduled Task), and `-BinDir`, hydrated `%APPDATA%\splitch\install.json` breadcrumbs on re-runs, passed `SPLITCH_JOIN_TOKEN` via env var (not CLI args) with `agent.log` redirection, normalized User `PATH` deduplication, guarded `-WithMedia` under Smart App Control, and stopped `splitchw`/`sd-cli`/`node` during upgrades.

## [0.76.0] - 2026-12-26

### Universal Engine Backend Detection, Auto-Upgrade on Update/Install, Doctor `--fix`, UI Switcher & Real Cross-Platform CI
- **EB-1 — Universal Backend Mismatch Detection & Schema Parity (`backend/shared/engines.py`, `backend/shared/models/telemetry.py`, `backend/router/telemetry.py`, `dashboard/src/types.ts`, `tests/test_engine_backend_switcher.py`):**
  - Added `installed_backend`, `backend_mismatch`, and `supported_backends` to `EngineStatus`, plus `list_supported_backends_for_host()`, and mirrored `engine_backend_mismatch` / `installed_engine_backend` / `recommended_engine_backend` onto `UpdateSummary`.
  - Fixed `install_or_update_engine()` for `llama.cpp` and `sd.cpp` to detect `prev_backend != eff_backend` instead of short-circuiting to `noop` when `prev_tag == tag`.
- **EB-2 — Doctor Check & Auto-Remediation (`backend/shared/updater.py`, `backend/shared/doctor_registry.py`, `tests/test_engine_backend_switcher.py`):**
  - Added `engine_backend` check in `run_doctor()` flagging suboptimal installed backends (e.g. `cpu` on a `vulkan`/`cuda`/`rocm`/`metal` host) and registered `engine_backend_upgrade` (`auto_fix=True`) in `doctor_registry.py`.
- **EB-3 — Install & Update Backend Visibility (`install.ps1`, `install.sh`, `backend/shared/updater.py`):**
  - Displayed auto-detected backend and `-EngineBackend` / `--engine-backend` override hint in the pre-install approval plan table, and logged explicit `"Upgraded <engine> backend: <old> -> <new>"` steps in `perform_update()`.
- **EB-4 — Router API & Dashboard UI Backend Switcher (`backend/router/app.py`, `dashboard/src/components/settings/SecuritySystemPane.tsx`, `docs/wiki/API-Reference.md`, `dashboard/src/components/__tests__/SecuritySystemPane.test.tsx`):**
  - Added `POST /api/system/engine/install` (guarded by `_assert_ui_update_allowed`), a mismatch warning banner with 1-click **Switch to `<recommended>`** button, and a **Backend** `<select>` + **Switch / Reinstall Backend** control in Settings → Security & System.
- **EB-5 — Real Cross-Platform `splitch up` E2E & Windows `install.ps1` CI Smoke (`tests/test_up_lifecycle_e2e.py`, `.github/workflows/ci.yml`):**
  - Added `tests/test_up_lifecycle_e2e.py` spawning a real `splitch up` subprocess with auto-TLS (`cluster-ca.pem` + `router_api_key.key`) verifying `online=True`, `poll_failures=0`, and `inventory[0].node_id == "local"`.
  - Added an actual `install.ps1 -Local -NoUiBuild -Engine none -NoDesktop -Yes` + `splitch.cmd version` + `splitch.cmd doctor` smoke step on `windows-latest` CI.
- **EB-6 — Windows NTFS ACL Reset After Engine Archive Swap (`backend/shared/engines.py`, `backend/cli.py`, `tests/test_windows_standalone_fixes.py`):**
  - Added `_reset_windows_dir_acls()` (`icacls <dir> /reset /T /C /Q`) after `staging.rename(managed_dir)` in `install_llama_from_archives()` and `install_sd_from_archives()` because `tempfile.TemporaryDirectory()` creates a restricted `0700` ACL on Windows that drops the non-elevated user's SID and causes `WinError 5: Access is denied` in `splitch up` when installed from an elevated/SSH session.
  - Guarded `_resolve_local_llama_binary()` and `_maybe_start_local_llama_server()` against `OSError`/`PermissionError` so a locked/restricted engine binary never prevents the router/UI from booting.
- **EB-7 — Windows & Cross-Platform Latency Elimination (`backend/shared/loopback.py`, `backend/cli.py`, `backend/shared/updater.py`, `backend/agent/telemetry_poller.py`, `backend/shared/gpu_probe.py`, `backend/shared/engines.py`, `backend/desktop/tray.py`):**
  - Added `listening_loopback_ports()` pre-check (`psutil.net_connections`) to skip closed `127.0.0.1` ports before HTTP probes (eliminating the ~2s/port Windows TCP closed-port stall across `run_doctor()`, `_detect_local_engine()`, and `_collect_media_engine()`).
  - Added a 30s TTL cache on `_collect_windows_cim_sync()` (avoiding repeated ~570ms PowerShell WMI spawns) and eliminated the duplicate `detect_gpus_sync()` call inside `get_engine_status()`.
  - Removed blocking `ctrl.poll_once_sync()` before `_run_pystray_tray(ctrl)` so the tray icon appears immediately without a 2s stall when the router isn't up yet.
- **EB-8 — Universal VRAM Auto-Fit, Persistent Chat Errors & Failed Trace Logging (`backend/cli.py`, `backend/shared/engines.py`, `backend/router/chat_stream_runner.py`, `dashboard/src/App.tsx`):**
  - Added `--fit on --cache-type-k q8_0 --cache-type-v q8_0` (plus `--parallel 1` in `splitch up`) so `llama-server` automatically fits layers into available GPU/iGPU VRAM and spills excess cleanly to system RAM instead of crashing with `ErrorOutOfDeviceMemory`.
  - Fixed `App.tsx` `/ws/status` broadcasts unconditionally clearing `errorMsg` (now only clears router connectivity errors), and recorded failed `/api/chat/send` turns in `cluster.record_trace()` so upstream/OOM errors always appear in Traces.
- **EB-9 — Universal `llama-server` Model Index Auto-Refresh (`backend/agent/main.py`):**
  - Added `_restart_managed_llama_process_sync()` fallback inside `_refresh_engine_model_index()` when no systemd/launchd service is active (Windows and standalone `splitch up`), so deleting or downloading GGUF models automatically restarts managed `llama-server --models-dir` — removing 0 GB ghost entries and making newly downloaded models immediately loadable.

## [0.75.2] - 2026-12-26

### Windows EQ12 Live Fixes: `router_api_key.key` Parity, `uv` Junction Fallback & Process-Safe Upgrade
- **WF-1b — Correct Router API Key Filename (`backend/desktop/shortcuts.py`, `tests/test_windows_standalone_fixes.py`):**
  - Switched `resolve_desktop_api_key()`'s loopback-only fallback from `router_api_key.txt` to `read_stored_router_api_key(local_data_dir)` (`router_api_key.key` in `backend/router/auth.py`), fixing the live tray `401 Unauthorized` / `WS 403` loop on Windows standalone installs.
- **WF-4b — `uv` NTFS Junction / Trampoline Fallback & `$LASTEXITCODE` Check (`install.ps1`, `tests/test_windows_standalone_fixes.py`):**
  - Added `Resolve-ConcreteUvPython` (skipping `ReparsePoint` directories) and `Invoke-StdlibVenvFallback` (`<concrete-python> -m venv` + `uv pip install -e ...`) when `uv sync` fails (`os error 448`) or when `& $ShimPath version` fails (`os error 2`), plus an explicit check verifying `.venv\Scripts\python.exe` exists before reporting success.
- **WF-3b — Stop Running Splitch Processes Before Directory Removal (`install.ps1`, `tests/test_windows_standalone_fixes.py`):**
  - Calls `Stop-SplitchProcesses $AppDir` + `Start-Sleep -Seconds 1` before `Remove-Item -Recurse -Force $AppDir` in archive→git upgrades, corrupted `.git` cleanups, and zero-git archive replacements to prevent `PermissionDenied` on locked `pythonw.exe`.
- **WF-6 — UI Shortcut Controls & Recreate Endpoint (`backend/router/settings_api.py`, `dashboard/src/components/settings/SecuritySystemPane.tsx`, `docs/wiki/API-Reference.md`, `tests/test_windows_standalone_fixes.py`):**
  - Added `POST /api/desktop/shortcuts/recreate`, wired `desktop_icon` changes in `PATCH /api/desktop/config` to `install_desktop_integration()`, and added the **Desktop Shortcut Icon** toggle + **Recreate Shortcuts** button in Settings → Security & System.
- **WF-7 — Fix Local Node Offline Under Auto-TLS (`backend/cli.py`, `tests/test_windows_standalone_fixes.py`):**
  - Fixed `_cmd_up()` setting `SPLITCH_CA_BUNDLE` to the leaf `router.crt` (`CA:FALSE`, rejected by OpenSSL 3 / Python 3.12+ with `CERTIFICATE_VERIFY_FAILED`) instead of the sibling `cluster-ca.pem` Root CA, which caused the local node (`:8090`) to stay permanently offline (`local_offline`) and block model pulls in the UI.
- **WF-8 — Auto-Start Managed `llama-server` in `splitch up` & Fix Local Inventory `node_id` (`backend/cli.py`, `backend/router/models_api.py`, `dashboard/src/components/ModelsTab.tsx`, `tests/test_windows_standalone_fixes.py`):**
  - `_cmd_up()` now automatically spawns the Splitch-managed `llama-server` in router mode (`--models-dir`, `--slot-save-path`, `--flash-attn on`) when no local engine is listening on `:8081` (and terminates it cleanly on exit), sets `SPLITCH_NODE_ID=local`, normalizes `inv.node_id = node.node_id` in `/api/models/inventory`, and displays `engine offline` instead of misleading `external` for managed GGUFs when no engine is running.

## [0.75.1] - 2026-12-26

### Windows Standalone Fixes: Tray Auto-Auth, Local Agent `agent.log`, Git Detection, `uv` Trampoline Rebuild & Tray Auto-Start
- **WF-1 — Tray Auto-Auth Against Local Router Key (`backend/desktop/shortcuts.py`, `tests/test_windows_standalone_fixes.py`):**
  - Updated `resolve_desktop_api_key()` to fall back to `<data_dir>/router_api_key.txt` when `desktop.json` is in `local` mode or points to a loopback router URL (`127.0.0.1`/`localhost`/`::1`), stopping the `401 Unauthorized` / `WS 403` tray loop on fresh installs without ever sending the local key to remote routers.
- **WF-2 — Local `splitch-agent` (`:8090`) Logging & `pythonw.exe` Guard (`backend/cli.py`, `tests/test_windows_standalone_fixes.py`):**
  - Updated `_build_local_agent_cmd()` to swap `pythonw.exe` → sibling `python.exe` on Windows (still hidden via `CREATE_NO_WINDOW` + `SW_HIDE`) so stdout/stderr pipes remain valid, and redirected child agent output to `<data_root>/logs/agent.log` with an early-exit `poll()` warning.
- **WF-3 — Windows `git` Discovery & Archive→Git Upgrade (`backend/shared/updater.py`, `install.ps1`, `tests/test_windows_standalone_fixes.py`):**
  - Added `_find_git_bin()` probing `PATH` plus standard Windows Git install locations (`%ProgramFiles%\Git\cmd\git.exe`, `%ProgramFiles(x86)%\Git\cmd\git.exe`, `%LOCALAPPDATA%\Programs\Git\cmd\git.exe`).
  - Added `Resolve-GitExe` in `install.ps1` and automatic upgrade from prior `"archive"` checkouts (no `.git`) to a real `git clone` when Git is available.
- **WF-4 & WF-5 — `uv` Trampoline Verification & Tray Auto-Start (`install.ps1`, `tests/test_windows_standalone_fixes.py`):**
  - Added a post-install `& $ShimPath version` smoke check that rebuilds `.venv` against the resolved concrete `uv python find` binary if the trampoline fails (`os error 2`), plus hidden `splitch tray` auto-launch at the end of standalone desktop installs.

## [0.75.0] - 2026-12-26

### Scheduled, Timed & Repeating Tasks (Phase 1 MVP)
- **ST-1 — Zero-Dependency Trigger & 5-Field Cron Evaluator (`backend/shared/cron_eval.py`, `tests/test_scheduled_tasks.py`):**
  - Added stdlib-only (`datetime` + `zoneinfo.ZoneInfo`) validator and next-fire calculator for `once` (ISO-8601 or finite positive epoch), `interval` (`60s`–`365d`), and DST-safe 5-field `cron` (`*`, `*/n`, `a-b`, `a-b/n`, lists, DOW `0`/`7` = Sunday).
- **ST-2 — SQLite WAL `ScheduleStore` & Shared Schemas (`backend/shared/models/chat.py`, `backend/router/schedule_store.py`, `tests/test_scheduled_tasks.py`):**
  - Added `scheduled_tasks` and `scheduled_task_runs` tables sharing `chats.db` (WAL mode, `ON DELETE CASCADE`, `recover_interrupted_runs()` marking abandoned `running`/`queued` rows `failed` on boot).
- **ST-3 — GPU & Gaming-Mode Aware `ScheduleRunner` (`backend/router/schedule_runner.py`, `tests/test_scheduled_tasks.py`):**
  - Background asyncio scheduler loop enforcing `overlap_policy: skip`, `misfire_policy: skip`, Gaming-Mode yield deferral (`yield_until_ts` / `cluster.control.gaming_mode`), and `idle_gpu_only` (`active_model_slots`) gating with rate-limited deferral logs.
  - Executes unattended runs strictly in `read_only` mode (`agent_mode="plan"`, `auto_approve=False`, empty `pending_approvals` fail-closed map) into clickable Agent Chat conversations, auto-disabling `once` tasks and `max_runs`-exhausted schedules, with optional desktop notifications.
- **ST-4 — Router HTTP API (`/api/schedules/*`) (`backend/router/schedule_api.py`, `backend/router/app.py`, `tests/test_scheduled_tasks.py`):**
  - Added `GET/POST /api/schedules`, `PATCH/DELETE /api/schedules/{id}`, `POST /api/schedules/{id}/run-now`, and `GET /api/schedules/{id}/runs` (automatically covered by `test_auth_matrix.py` and `test_csrf_guard.py`).
- **ST-5 — Dashboard `SchedulesTab` & Chromium E2E (`dashboard/src/components/SchedulesTab.tsx`, `dashboard/src/App.tsx`, `dashboard/src/components/ChatTab.tsx`, `dashboard/src/types.ts`, `tests/test_ui_e2e.py`):**
  - Added lazy-loaded `Schedules` nav tab with trigger builder, Gaming-Mode/Idle-GPU toggles, `Read-Only Default` badge, Pause/Resume/Run-Now/Delete controls, expandable run history, and 1-click **Open Transcript** jumping straight to Agent Chat (`test_ui_e2e_schedules_tab_workflow`).

## [0.74.0] - 2026-12-26

### Windows & Installer Hardening: Zero Flashing `cmd` Windows, UTF-8 CLI, Node 22.24.0 LTS, Honest Doctor & Pre-Install Consent Gate
- **WI-1 — Zero Flashing `cmd.exe` Windows (`backend/shared/subproc.py`, all 15 backend subprocess modules, `tests/test_windows_hardening.py`):**
  - Added `win_subprocess_kwargs()`, `run_hidden()`, and `popen_hidden()` setting `CREATE_NO_WINDOW` and `STARTF_USESHOWWINDOW` (`SW_HIDE`) on `win32` while preserving caller `creationflags` via bitwise OR.
  - Migrated all 67 `subprocess.run` / `subprocess.Popen` sites across `backend/` (including `shortcuts.py`, `tray.py`, `cli.py`, `updater.py`, `engines.py`, `gpu_probe.py`, `strata_manager.py`, `colibri_manager.py`, `cluster_join.py`, `tools.py`, `win_sandbox.py`, `workspace_git.py`, `engine_config_routes.py`, `runtime_manifest.py`, `tls.py`) and added a static AST enforcement test.
- **WI-2 — UTF-8 Output & Clean Progress on Windows PowerShell 5.1 (`backend/cli.py`, `install.ps1`, `tests/test_windows_hardening.py`):**
  - Added `ensure_utf8_stdio()` in `backend/cli.py` reconfiguring `stdout`/`stderr` to UTF-8 (`errors="replace"`) to eliminate `cp1252` `UnicodeEncodeError` crashes.
  - Set `$env:PYTHONUTF8 = "1"`, `$env:PYTHONIOENCODING = "utf-8"`, and UTF-8 console output in `install.ps1`, and cleared `Write-Progress -Completed` before child command output.
- **WI-3 — Node.js 22.24.0 LTS Bump (`backend/shared/runtime_manifest.py`, `install.ps1`, `install.sh`, `tests/test_windows_hardening.py`):**
  - Bumped pinned managed Node.js from `22.14.0` to `22.24.0` with verified official `nodejs.org` SHA-256 digests across all 6 platform archives (eliminates `npm warn EBADENGINE` from `jsdom@31`/`undici@8`).
- **WI-4 — Windows Engine Dedup & Honest Doctor Diagnostics (`backend/shared/engines.py`, `backend/shared/updater.py`, `tests/test_windows_hardening.py`):**
  - Normalized `seen_paths` and `shim_path` via `os.path.normcase` in `detect_installed_engines()` so `llama-server.CMD` never duplicates `llama-server.exe`.
  - Updated `_probe_local_engines(installed_engines)` to report `info` (`llama.cpp installed (idle)`) when an engine binary is installed on disk instead of a misleading `warn`.
  - Updated `_detect_accelerator(installed_engines)` to detect Vulkan / Intel SYCL GPU/iGPU backends from managed engine metadata instead of reporting `CPU-only host`.
- **WI-5 — Pre-Install Disk Space Check, Dependency Consent Gate & Transactional Rollback (`install.ps1`, `install.sh`, `.github/workflows/ci.yml`, `tests/test_windows_hardening.py`):**
  - Displays a single upfront table of external dependencies, sources, `Reuse`/`Download` actions, estimated disk footprint, and free volume space (enforcing `+500 MB` safety margin) before touching disk, requiring single `[y/N]` approval (bypassable with `-Yes` / `--yes` / `SPLITCH_YES=1`).
  - Added transactional install journals and rollback (`Invoke-InstallRollback` / `rollback_install`) that clean up only paths created during the interrupted/failed run while preserving pre-existing `models/` and `data/`.

## [0.73.0] - 2026-12-26

### Harness Resilience Sprint: Multi-Pass `edit_file`, Tool-Arg JSON Repair, Parallel Read Fan-Out, Output Decay, Undo Turn & Walkthroughs
- **HR-1 — Resilient Multi-Pass `edit_file` (`backend/agent/tools.py`, `backend/router/chat_tool_schemas.py`, `tests/test_harness_resilience.py`):**
  - Added `_apply_resilient_edit()` with `exact`, trailing-whitespace/CRLF (`rstrip`, preserving original EOL), and indentation-flexible (`indent_flex`, re-indenting replacement lines) passes, plus optional `start_line`, `end_line`, and `replace_all` arguments.
  - Rejects ambiguous multi-match edits unless `replace_all=True`, and returns up to 10 numbered nearest lines (`difflib.SequenceMatcher` >= 0.35) on miss so local models self-correct in 1 round.
- **HR-2 — Deterministic Tool-Argument JSON Repair (`backend/shared/tool_arg_repair.py`, `backend/router/chat_stream_runner.py`, `tests/test_harness_resilience.py`):**
  - Added `parse_and_repair_tool_args()` to repair markdown fences, trailing commas, raw control characters inside strings, truncated closing delimiters (up to 4), and single-quoted Python dict literals, with lightweight schema type coercion (`integer`, `number`, `boolean`).
  - Fails closed with `ok=False` and expected property hints when unrepairable instead of silently executing tools with `{}`.
- **HR-3 — Parallel Read-Only Tool Fan-Out (`backend/router/chat_stream_runner.py`, `tests/test_harness_resilience.py`):**
  - Partitioned each round into concurrent read-only batches (`PARALLEL_READONLY_TOOLS`, bounded `asyncio.Semaphore(6)`) and sequential barriers for mutating, approval-gated (including tainted `web_search`), or external MCP calls while preserving exact SSE/DB/message ordering.
  - Invalidates prior `read_file` loop-guard signatures for a path whenever `write_file`/`edit_file` mutates it in the same turn so `[read, edit, read]` barriers execute cleanly.
- **HR-4 — Mid-Loop Rolling Tool-Output Decay (`backend/shared/log_compressor.py`, `backend/router/chat_stream_runner.py`, `tests/test_harness_resilience.py`):**
  - Added `decay_stale_tool_outputs()` to compact verbose tool outputs (>1,500 chars) from rounds older than the last 2 tool-bearing assistant rounds once in-flight tool chars exceed 24,000, archiving raw text in `RawOutputStore` without mutating SQLite history or in-place lists.
- **HR-5 — Per-Turn Ephemeral Git Checkpoints & 1-Click Undo Turn (`backend/agent/workspace_git.py`, `backend/agent/main.py`, `backend/router/chat_api.py`, `backend/router/chat_store.py`, `backend/shared/models/platform.py`, `dashboard/src/types.ts`, `dashboard/src/components/chat/ChatMessageList.tsx`, `dashboard/src/components/ChatTab.tsx`, `tests/test_harness_resilience.py`, `tests/test_ui_e2e.py`):**
  - Added non-destructive `POST /workspace/git/checkpoint/create` (`git stash create`) and scoped `POST /workspace/git/checkpoint/restore` (never calls `git reset --hard` or `git clean -fd`; saves safety `backup_stash_sha`; rejects moved `HEAD` with HTTP `409` unless `force=true`; blocks traversal/`.git` with HTTP `403`).
  - Added router `POST /api/chat/conversations/{conv_id}/messages/{msg_id}/undo-turn` (rejecting double-undo with HTTP `409`) and `Undo Turn` / `Undone` UI controls verified end-to-end in headless Chromium.
- **HR-6 — State-Triggered Post-Task Walkthroughs (`backend/shared/models/chat.py`, `backend/router/chat_store.py`, `backend/router/chat_builtin_tools.py`, `dashboard/src/types.ts`, `tests/test_harness_resilience.py`):**
  - Added `"walkthrough"` to `ArtifactKind` across Pydantic, `ChatStore`, `ARTIFACT_TOOLS_SCHEMA`, and TypeScript.
  - Emits zero-Zone-A-cost `walkthrough_recommended: true` inside `update_steps` when all steps reach terminal state after file edits, and automatically appends a deterministic `## Harness Verification Receipt` footer to `write_artifact(kind="walkthrough")`.

## [0.72.9] - 2026-12-26

### R2 Correctness & Reliability Hardening: Streaming KV, Multi-Turn Vision Relay, Second Opinion GPU Leases, Colibri Gaming-Mode & FastAPI Matrix
- **Streaming KV Export, Router Relay & Import (`backend/agent/kv_routes.py`, `backend/router/kv_api.py`, `tests/test_r2_reliability.py`, `tests/test_kv_migration_and_slots.py`):**
  - Replaced full-blob in-memory buffering (`read_bytes()`, `request.body()`, `r_get.content`) with chunked streaming end-to-end (`StreamingResponse` with `Content-Length` + `X-Splitch-KV-Sha256` on export, `client.stream()` + async generator relay in `migrate_kv_snapshot()`, and `request.stream()` directly into unique `O_EXCL` temp files on import).
  - Enforced budget limits both up front via `Content-Length` and live mid-stream (returning HTTP `413` and removing temp/target files immediately when exceeded), plus incremental SHA-256 verification and defensive target cleanup on post-stream digest mismatch.
- **Vision Relay Preserves Earlier Image Descriptions (`backend/router/vision_relay.py`, `backend/router/chat_stream_runner.py`, `tests/test_r2_reliability.py`):**
  - Replaced latest-image-only rewriting (`[Prior image omitted for text-only model]`) with deterministic image-part fingerprinting (`_image_parts_fingerprint()`), bounded LRU caching (`_VISION_DESC_CACHE`), and persisted `vision_descriptions` lookup across turns so every earlier image keeps its factual `[Vision Context]` block without redundant vision calls.
- **Second Opinion `GpuSlotLease` & Explicit KV Slot Binding (`backend/router/review_api.py`, `tests/test_r2_reliability.py`):**
  - Wrapped local reviewer `/kv/restore` + `/v1/chat/completions` and synthesizer calls in `cluster.acquire_gpu_lease(...)` with guaranteed release on errors.
  - Assigned `slot_id = (reviewer_idx - 1) % kv_slots_total` and passed it to both `POST /kv/restore` (`slot_id`) and upstream `llama-server` (`id_slot`).
- **Colibri Gaming-Mode Yield & Binary Version Verification (`backend/shared/colibri_manager.py`, `backend/shared/models/telemetry.py`, `backend/agent/main.py`, `backend/router/telemetry.py`, `backend/router/colibri_api.py`, `dashboard/src/types.ts`, `tests/test_r2_reliability.py`, `tests/test_engines_and_recommender.py`):**
  - Added `probe_colibri_version()`, `versions_match()`, `detected_version`, and `version_verified` (cached per `(path, mtime)`); `ColibriSidecarManager.start()` now fails closed on version mismatch against `PINNED_COLIBRI_TAG` unless `SPLITCH_COLIBRI_ALLOW_UNVERIFIED=1`.
  - Added `colibri_healthy` to `NodeTelemetry`, wired `ClusterState._auto_evict_loaded_models()` to `POST /colibri/stop` during Gaming Mode, and blocked `POST /api/colibri/nodes/{node_id}/start` with HTTP `503` on yielded gaming nodes.
- **Raw Tool Output Truncation Marker (`backend/shared/log_compressor.py`, `tests/test_r2_reliability.py`):**
  - Updated `RawOutputStore.put()` to append an explicit truncation marker (`raw output truncated at <max> chars; original length <orig> chars`) whenever stored payloads exceed `max_item_chars` (`200_000`).
- **CI Minimum & Latest FastAPI Compatibility Matrix (`.github/workflows/ci.yml`, `tests/test_r2_reliability.py`):**
  - Added `verify-fastapi-compat` matrix job testing both `fastapi==0.115.12` and latest `fastapi` across `test_auth_matrix.py`, `test_csrf_guard.py`, `test_router_agent_contract.py`, `test_r0_security_and_tools.py`, and `test_r1_security_hardening.py`.

## [0.72.8] - 2026-12-25

### R1 Security Hardening: Symlink-Safe Vault Writes, Approval Gates, Sandbox Env Scrub, Node-Bound Certs & Fail-Closed KV/Windows Sandbox
- **Atomic Symlink-Safe Vault Writes (`backend/router/vault_kb.py`, `tests/test_r1_security_hardening.py`):**
  - Added `_atomic_write_note_sync()` using unique random temp files opened with `O_WRONLY | O_CREAT | O_EXCL` (+ `O_NOFOLLOW`/`O_BINARY`, mode `0600`) and parent/target symlink re-checks before `os.replace()`.
- **Vault Write & Tainted `web_search` Approval Gates (`backend/router/chat_context.py`, `tests/test_r1_security_hardening.py`):**
  - Required HITL approval for `vault_write` and `vault_add_todo` even under `auto_edits` and `turbo_safe` (auto-allowed only under `conv_auto_approve` or `full_auto`).
  - Added `web_search` to `_TAINTING_TOOL_NAMES` and required approval for `web_search` once `turn_tainted` or `has_local_file_reads` is true (unless `conv_auto_approve` or `full_auto`).
- **Cross-OS Sandboxed Command Environment Scrubbing (`backend/agent/tools.py`, `backend/agent/win_sandbox.py`, `backend/shared/secrets.py`, `tests/test_r1_security_hardening.py`):**
  - Added `build_scrubbed_sandbox_env()` stripping Splitch/cloud/SCM secrets, `is_secret_env_key()` matches, and any URL userinfo credentials (`://...@`, including password-less tokens), applied to Linux `bwrap`, macOS `seatbelt`, Windows AppContainer (`_build_win32_env_block` + `CREATE_UNICODE_ENVIRONMENT`), `wsl-bwrap`, and host fallback.
  - Tightened `PAT` matching in `is_secret_env_key()` to token boundaries (`(?:^|_)PAT(?:_|$)`) so `PATH`, `PATHEXT`, and `PYTHONPATH` are no longer falsely classified as secrets.
- **Node-Bound Agent Certificate SANs (`backend/shared/tls.py`, `backend/router/app.py`, `backend/router/settings_api.py`, `tests/test_r1_security_hardening.py`, `tests/test_cluster_ca.py`):**
  - Added `build_node_san_list()` and updated `sign_agent_csr()` to validate CSR signatures/reject wildcards while binding issued leaf cert SANs/CN strictly to the enrolled node's `agent_url` and `node_id` (excluding loopback unless `agent_url` targets loopback).
  - Required registered `node_id` on `POST /api/system/tls/sign-csr`.
- **Fail-Closed KV Import & Migration Verification (`backend/agent/kv_routes.py`, `backend/router/kv_api.py`, `tests/test_r1_security_hardening.py`, `tests/test_kv_migration_and_slots.py`):**
  - Refused `POST /kv/import` and `migrate_kv_snapshot()` when `model`, `sha256` (must be 64-char hex), `engine_build`, or `context_length` is missing/invalid/mismatched (checking payload size limits first so oversized uploads still return HTTP `413`), independently verifying SHA-256 on router relay, and using unique `O_EXCL` temp files on import.
- **Windows AppContainer Fail-Closed `icacls` & Job Object Setup (`backend/agent/win_sandbox.py`, `tests/test_r1_security_hardening.py`):**
  - Checked `icacls` exit codes and timeouts for both `/grant` and `.git` `/deny` without caching failed workspaces; guarded `creationflags` for cross-OS shim tests.
  - Checked return values of `SetInformationJobObject`, `AssignProcessToJobObject`, `TerminateProcess`, and `ResumeThread` with fail-closed cleanup so orphan processes cannot leak.

## [0.72.7] - 2026-12-25

### R0 Security & Correctness Hardening: Secret Host Binding, Structured Truncation, Probe `block` Preservation & Full Router Sweep
- **Second Opinion Secret Host Binding & Redirect Guard (`backend/shared/secrets.py`, `backend/router/review_api.py`, `backend/cli.py`, `dashboard/src/components/chat/SecondOpinionDialog.tsx`, `tests/test_r0_security_and_tools.py`, `tests/test_second_opinion.py`):**
  - Added `normalize_allowed_host()` and AES-256-GCM AAD v2 (`splitch-vault-v2:<name>:hosts=<sorted>`) host binding on `SecretVault` (`set(..., allowed_hosts=...)`, `get_allowed_hosts()`, `set_allowed_hosts()`, `is_host_allowed()`). Unbound or mismatched secrets fail closed before any outbound HTTP call, and tampered `allowed_hosts` on either v2 or legacy v1 (`aad_v < 2`) entries are rejected.
  - Added `splitch secret set <NAME> --allowed-host <host>` (repeatable) and displayed bound hosts in `splitch secret list`.
  - Rejected embedded credentials in `_validate_external_url()` and disabled HTTP redirects (`follow_redirects=False`) on external Second Opinion requests.
- **Restricted Log Compression to `run_command` (`backend/shared/log_compressor.py`, `backend/router/chat_stream_runner.py`, `tests/test_r0_security_and_tools.py`):**
  - Added `truncate_structured_output()` to slice oversized structured outputs only at line boundaries with `raw_id` and narrowing guidance while never deleting middle lines.
  - Restricted `compress_tool_output(..., max_chars=6000)` to `run_command`; raised `read_file` to contiguous `24,000`-char truncation (`start_line`/`end_line` guidance) and `grep_search` to contiguous `12,000`-char truncation (`query`/`path` guidance).
- **Second Opinion Verification `shell_denylist` & `block` Preservation (`backend/router/review_api.py`, `tests/test_r0_security_and_tools.py`, `tests/test_second_opinion.py`):**
  - Enforced `cluster.config.router.shell_denylist` via `matches_cmd_prefix_or_pattern(..., anywhere=True)` before signing or calling `/tools/execute`.
  - Changed consensus aggregation so a passing verification probe (`exit 0`) can never override a reviewer's `block` verdict (`outranked_by_verification=False` with disagreement note), while failing probes continue to block approval (`outranked_by_verification=True`).
- **Full Included-Router Auth & CSRF Sweep (`tests/test_auth_matrix.py`, `tests/test_csrf_guard.py`, `tests/test_r0_security_and_tools.py`):**
  - Added `_iter_http_routes(app)` using FastAPI `iter_route_contexts()` (with recursive fallback for older FastAPI versions) so all 14 included routers are swept instead of skipping ~159 routes under FastAPI `0.165.0`.
  - Raised unauthenticated sweep floor to `>= 180` routes (201+ protected operations), explicitly allowlisted `/install.sh` and `/install.ps1` for `GET` only, reused `_iter_http_routes` in `tests/test_csrf_guard.py`, and added a failure-injection test proving an unprotected included `APIRouter` route fails the sweep.

## [0.72.6] - 2026-12-25

### Chat Sidebar Layout, Compact Auto-Titles & Worker Update Reconciliation
- **Chat Sidebar 2-Line Workspace Layout & Compact Width (`dashboard/src/components/chat/ChatSidebar.tsx`, `dashboard/src/components/ChatTab.tsx`, `dashboard/src/styles/chat.css`, `tests/test_ui_e2e.py`):**
  - Switched `.chat-conv-item__btn` to a vertical flex stack (`flex-direction: column`) so bound workspace info (`node:subpath`, middle-truncated via `truncateMiddle(..., 26)`) renders cleanly on a second line directly below the chat title in both normal and multi-select modes.
  - Reduced default left sidebar width from `236px` (max `520px`) to a compact `210px` (clamped `172px–360px`), tightened header button spacing for zero horizontal overflow, and aligned workspace badge colors to design tokens (`var(--muted)`, `var(--surface)`, `var(--warn)`).
  - Verified bounding boxes (`wsTop >= titleBottom - 1`, `sidebarWidth <= 225`, `0px` overflow) in Headless Chromium E2E (`tests/test_ui_e2e.py`).
- **Compact Word-Boundary Chat Titles (`backend/router/chat_api.py`, `tests/test_sidebar_titles_and_update_reconcile.py`):**
  - Added `make_short_chat_title(text, max_len=38)` to strip leading markdown markers, collapse whitespace, and truncate cleanly at word boundaries with `"…"` instead of raw 54-char mid-word slices.
- **Fixed Worker Node Stuck on `Restarting…` After Cluster Update (`backend/router/app.py`, `dashboard/src/components/settings/SecuritySystemPane.tsx`, `tests/test_sidebar_titles_and_update_reconcile.py`):**
  - Added `reconcile_cluster_update_job()` wired into `_run_cluster_update_job()` and `GET /api/system/update-cluster/status` to transition `"restarting"` worker entries to `"done"` once the worker reports online with fresh post-restart telemetry or matching router version.
  - Extended `SecuritySystemPane` polling (up to 30s) while workers finish restarting and reconciled live version-synced nodes in the UI so completed worker updates flip cleanly to **`Done`**.

## [0.72.5] - 2026-12-25

### macOS Tray Update Recovery, Doctor Tray Check/Fix, `@git_diff:all` & Swarm Approval Hardening
- **Fixed macOS Tray Disappearing After UI/Cluster Updates (`backend/desktop/tray.py`, `backend/desktop/shortcuts.py`, `backend/shared/updater.py`, `tests/test_tray_doctor_and_swarm_fixes.py`):**
  - `_reexec_tray()` no longer calls `os.execv()` in-place on `darwin` (which orphaned `NSSceneStatusItem` / `BoardServices` scene registration inside the same PID); it now kickstarts `gui/<uid>/com.splitch.tray` or spawns a fresh PID via `start_tray_detached()` and exits cleanly.
  - `_restart_active_services()` on `darwin` now includes `com.splitch.tray` / `ai.splitch.tray` in `launchctl kickstart -k` and skips the racing `tray_restart.ts` stamp & raw PID kill fallback when launchd manages the tray.
  - `set_tray_autostart(True)` on `darwin` now writes `<key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>` so crashes auto-recover while explicit Quit stays stopped.
- **Added Doctor Tray Check & Auto-Fix (`backend/shared/doctor_registry.py`, `backend/cli.py`, `tests/test_tray_doctor_and_swarm_fixes.py`, `tests/test_doctor_migrations.py`):**
  - Added declarative Rule #11 (`desktop_tray_service`, check name `desktop_tray`) to verify configured tray processes are running, detect legacy `KeepAlive=false` plists on macOS, ignore headless Linux hosts cleanly, and idempotently refresh/kickstart the tray on `splitch doctor --fix`.
  - Grouped all declarative registry checks (`repo_origin`, `breadcrumb`, `git_drift`, `sqlite_schema`, `desktop_tray`, `desktop_tray_deps`) into `splitch doctor` sections in `backend/cli.py`.
- **Fixed `@git_diff:all` Workspace Diff Mentions (`backend/router/chat_context.py`, `tests/test_tray_doctor_and_swarm_fixes.py`, `tests/test_mentions_and_commands.py`):**
  - Mapped `""`, `"all"`, and `"git-diff"` mention values to `path="."` instead of `""` so `GET /workspace/git/diff` succeeds with HTTP 200 and renders `### Git Diff (\`workspace\`)`.
- **Hardened Swarm Worker Tool Approvals (`backend/router/swarm.py`, `tests/test_tray_doctor_and_swarm_fixes.py`, `tests/test_swarm.py`):**
  - Added `X-Splitch-Approval-Node` (`target_node_id`) binding on Ed25519 signatures and added HMAC `agent_token` fallback (`sign_tool_approval`), bringing Swarm workers to parity with Agent Chat and blocking cross-node approval replay with HTTP 403.
- **Tightened Global Anti-Mock Gate (`scripts/preflight.sh`, `.github/workflows/ci.yml`, `tests/test_settings_multigpu_provision.py`):**
  - Added strict `\b` word boundaries to `allowed_attr_re` and removed the last remaining internal mock (`probe_linux_drm_sysfs`).

## [0.72.4] - 2026-12-25

### Test Suite Detox (Wave 3): Zero Internal Mocks & Real Agent App Migration
- **Global Anti-Internal-Mock Gate (`scripts/preflight.sh`, `.github/workflows/ci.yml`):**
  - Upgraded the anti-internal-mock gate from diff-only (`git diff HEAD`) to full-directory enforcement across all `tests/test_*.py` files (0 `unittest.mock`, 0 disallowed internal `monkeypatch.setattr`).
- **Eliminated All 31 Pre-Gate Internal `monkeypatch.setattr` Calls:**
  - `backend/agent/tools.py`: added `reset_sandbox_caches()` so `tests/test_security.py` clears `_BWRAP_PROBE_CACHE` via a public API.
  - `tests/test_desktop.py`, `tests/test_security.py`, `tests/test_media.py`, `tests/test_strata.py`, `tests/test_settings_multigpu_provision.py`, and `tests/test_installer.py`: replaced internal mocks with `SPLITCH_USE_KEYRING=0`, real `notify-send` / `uv` `PATH` shims, real temp git remotes/clones, real loopback worker HTTP servers, and external OS/HTTP boundary stubs.
- **Migrated 10 Fake Splitch Agent Handlers onto Real `backend.agent.main:app` (`httpx.ASGITransport`):**
  - Migrated `tests/test_chat_rules_audit.py`, `tests/test_settings_phase3.py`, `tests/test_settings_phase12.py`, `tests/test_mentions_and_commands.py` (4 handlers), and `tests/test_swarm.py` (3 handlers: `/tools/execute` x2 + `/workspace/worktree/*` with real `git init` worktrees).
  - Uncovered 2 real production issues logged for the next reviewed patch: `@git_diff:all` sends `path=""` (`backend/router/chat_context.py:1005`, rejected with 400 by `workspace_git.get_git_diff`), and `SwarmManager._execute_worker_tool()` lacks HMAC `agent_token` fallback & `target_node_id` binding (`backend/router/swarm.py:645`).

## [0.72.3] - 2026-12-25

### macOS Tray Fix: Marshal AppKit `NSStatusItem` Updates to Cocoa Main Thread
- **Fixed `SIGTRAP` (`BSServiceMainRunLoopQueue assertBarrierOnQueue`) crash on macOS (`backend/desktop/tray.py`, `tests/test_engine_service_and_tcc.py`):**
  - `_run_pystray_tray()` previously mutated `icon.menu` / `icon.icon` / `icon.title` (calling `-[NSStatusItem setMenu:]`) directly from the background WebSocket thread, triggering an immediate `SIGTRAP` crash on macOS.
  - Added coalescing `_make_tray_sync_scheduler()` and `_darwin_main_thread_dispatch()` (`PyObjCTools.AppHelper.callAfter`), removed the redundant duplicate `icon.update_menu()` call, marshaled `icon.stop()` onto the main thread, and started `_bg_ws()` inside `icon.run(setup=...)` after Cocoa initializes the RunLoop.

## [0.72.2] - 2026-12-25

### CI Integrity & Version-Synced Doctor Registry (Wave 2)
- **Version-Synced Doctor Repair Registry (`backend/shared/doctor_registry.py`, `backend/shared/updater.py`, `tests/test_doctor_migrations.py`):**
  - Centralized 10 declarative diagnose-and-repair rules (`DOCTOR_COMPAT_VERSION = "0.72"`) covering historical install eras `v0.44`–`v0.72` (`legacy_placeholder_repo_url`, `legacy_http_desktop_url`, `legacy_install_meta_to_breadcrumb`, `benign_uv_lock_drift`, `ephemeral_or_missing_kv_path`, `engine_binary_alignment`, `sqlite_schema_migrations`, `missing_engine_service`, `macos_tcc_removable_volume`, `desktop_tray_deps`).
  - Wired `run_registry_checks()` and `run_registry_repairs()` into `run_doctor()` and `fix_doctor_issues()`, removing duplicated repair blocks from `updater.py`.
  - Verified idempotency, non-benign dirty-tree safety, rule completeness, and `DOCTOR_COMPAT_VERSION` parity across 6 era snapshot fixtures in `tests/test_doctor_migrations.py`.
- **Fixed Legacy `chats.db` Index Ordering Bug (`backend/router/chat_store.py`, `tests/test_doctor_migrations.py`):**
  - Moved `CREATE INDEX IF NOT EXISTS idx_conversations_list ON conversations(deleted_at, pinned DESC, updated_at DESC)` after the `ALTER TABLE conversations` migrations so legacy pre-`deleted_at` SQLite databases migrate cleanly instead of failing with `OperationalError: no such column: deleted_at`.
- **Permanent Router → Agent Contract Gate (`tests/test_router_agent_contract.py`):**
  - Added AST + Starlette `Route.matches()` contract test auditing all 101 raw router → agent HTTP calls (73 distinct `(method, path)` pairs) against `backend.agent.main:app.router.routes` (0 phantom routes, plus failure-injection check rejecting `POST /workspace/run_command`).
- **Closed 7 CI Blind Spots (`.github/workflows/ci.yml`, `scripts/preflight.sh`):**
  - Enabled `--extra desktop` on `macos-latest` and `windows-latest`, set `PYSTRAY_BACKEND=dummy` for headless Linux tests, enforced `uv.lock` and `DOCTOR_COMPAT_VERSION` parity, added `check-release-gate.sh` on PRs targeting `main`, added global anti-`unittest.mock` gate, added `npm audit --audit-level=high` + `pip-audit` (High/Critical blocking), and added an isolated POSIX `install.sh --local --no-ui-build --engine none` temp-HOME smoke test.

## [0.72.1] - 2026-12-25

### Live Bug Fixes (Wave 1): macOS/Windows `pystray` Crash, Second-Opinion Verification Route & macOS Engine Stability
- **Fixed `pystray` startup crash on macOS & Windows (`backend/desktop/tray.py`, `tests/test_engine_service_and_tcc.py`):**
  - Replaced 3-arg `lambda _icon, _item, _cb=cb: _cb()` and 2-arg `checked` lambda (rejected by `pystray.MenuItem._assert_action()`) with strict 2-arg / 1-arg closure factories and extracted headless-testable `build_pystray_menu(items)`.
- **Fixed phantom `/workspace/run_command` 404 in Second Opinion Verification (`backend/router/review_api.py`, `tests/test_second_opinion.py`):**
  - Replaced the non-existent `POST {agent_url}/workspace/run_command` call with real signed `POST {agent_url}/tools/execute` (`tool="run_command"`, node-bound Ed25519/HMAC approval headers) and migrated `test_second_opinion.py` verification probe tests onto the real `backend.agent.main:app` via `httpx.ASGITransport`.
- **Stable macOS engine path, `install-service` & TCC hang detector (`backend/shared/engines.py`, `backend/cli.py`, `backend/shared/updater.py`, `tests/test_engine_service_and_tcc.py`):**
  - On macOS (`darwin`), `install_llama_from_archives()` now installs into `<managed_dir>/current/llama-server` so Removable Volumes TCC approval persists across `bNNNNN` updates.
  - Added `splitch engine install-service` to generate/reload `splitch-llama.service` (Linux systemd user) or `~/Library/LaunchAgents/com.splitch.llama.plist` (macOS, with `LLAMA_CACHE=~/.local/share/splitch/cache`).
  - Added `engine_tcc` doctor warning when macOS `com.splitch.llama` is running, `:8081` is unreachable, and `--models-dir` / `~/.cache/huggingface` points under `/Volumes/`.

## [0.72.0] - 2026-12-25

### Security & Workspaces (S3): First-Class Workspace-Tied Chats, Hard Node Binding, Node-Bound Approvals & Agent Workspace ACLs
- **Zero Silent Cross-Node Fallback (`backend/router/chat_mcp.py`, `backend/router/chat_builtin_tools.py`, `backend/router/chat_stream_runner.py`):**
  - `resolve_exec_node()` now fails loudly (`None`) whenever an explicitly bound `exec_node` is offline or unknown instead of silently falling back to another node's filesystem.
  - `_execute_workspace_agent_tool()` returns a clear `"Bound workspace node '<id>' is offline — tool execution paused (no cross-node fallback)."` message.
- **Node-Bound Ed25519 & HMAC Tool Approvals (`backend/shared/secrets.py`, `backend/shared/security.py`, `backend/agent/main.py`):**
  - Added optional `target_node_id` binding into tool approval signatures (`X-Splitch-Approval-Node`), cryptographically rejecting cross-node replay attempts with HTTP `403` while staying backward-compatible during rolling upgrades.
- **Agent-Side Per-Workspace ACL (`backend/agent/workspace_acl.py`, `backend/agent/main.py`):**
  - Added opt-in subpath ACL enforcement (`deny` | `read-only` | `read-write` | `exec`) via `SPLITCH_WORKSPACE_ACL` or `<data_root>/workspace_acl.json`, enforced directly on the Agent across `/tools/execute`, `/mcp/execute`, and all `/workspace/*` routes.
- **Locked Workspace-Tied Chats & RBAC Groundwork (`backend/router/chat_store.py`, `backend/router/chat_api.py`, `dashboard/src/components/chat/ChatToolbar.tsx`, `dashboard/src/components/chat/ChatSidebar.tsx`):**
  - Added `owner_id` (`DEFAULT 'admin'`) column and migration to `conversations` as groundwork for future multi-user RBAC (P5).
  - Locked `(exec_node, workspace_subpath)` mutations with HTTP `409 Conflict` once a bound conversation has messages; added optional `exec_node`/`workspace_subpath` overrides on `POST /api/chat/conversations/{conv_id}/fork`.
  - Added a locked workspace badge (`offline` / `tools only` decoupling model health from agent reachability) in `ChatToolbar` and a workspace filter selector + workspace labels in `ChatSidebar`.

## [0.71.2] - 2026-12-25

### Security Hardening (S2): Obsidian-Compatible Markdown Knowledge Vault
- **Read-Side Secret Redaction (`backend/router/vault_kb.py`):**
  - Expanded `_SECRET_PATTERNS` to detect PEM private keys, OpenAI/Anthropic/Stripe/Splitch/GitHub/AWS/GCP/Slack tokens, JWTs, WireGuard `PrivateKey`/`PresharedKey`, `Bearer`/`Basic` auth headers, URL-embedded credentials, and generic credential assignments (`password`, `secret`, `api_key`, `access_token`, `SPLITCH_API_KEY`, `SPLITCH_AGENT_TOKEN`).
  - Added `redact_secrets()` on `vault_read_sync()`, `vault_search_sync()` snippets, and `GET /api/vault/search` so raw secrets are replaced with `[REDACTED:<label>]` before entering LLM context or HTTP responses.
- **Hidden Path & Symlink Hard-Block (`backend/router/vault_kb.py`):**
  - Blocked `.obsidian/`, `.git/`, `.trash/`, and any dot-prefixed path segment in `_safe_note_path()` on both reads and writes, and rejected symlinks along any path component.
  - Masked the raw server filesystem path in `GET /api/vault/status` (returns `vault_name` basename only).
- **Per-Conversation Opt-In & Tainted Read Approval (`backend/router/chat_store.py`, `backend/router/chat_context.py`, `backend/router/chat_builtin_tools.py`, `dashboard/src/components/chat/ChatToolbar.tsx`):**
  - Added `vault_enabled` (default `false`) to conversations with automatic SQLite migration; vault tools are neither injected nor executable unless explicitly opted in per chat.
  - Gated `vault_read` and `vault_search` behind HITL approval whenever `turn_tainted` or `has_local_file_reads` is true (unless `auto_approve` or `full_auto`).
  - Added a **Vault** opt-in toggle inside the Chat Controls popover.

## [0.71.1] - 2026-12-25

### Stabilization & Installer Fixes (S1): Breadcrumb Discovery, Frozen `uv sync`, Auto-Restart, Modern `doctor` & Test Isolation
- **Universal Per-User Breadcrumb (`backend/shared/breadcrumb.py`, `install.sh`, `install.ps1`, `backend/shared/updater.py`):**
  - Added canonical per-user install pointer (`~/.config/splitch/install.json` on Linux/macOS, `%APPDATA%\splitch\install.json` on Windows) with a 6-step discovery fallback chain (explicit env -> breadcrumb -> legacy `install_meta.json` -> `splitch` PATH shim -> systemd/LaunchAgent unit -> default) so installer, updater, and doctor work from any directory.
  - `install.sh` hydrates existing custom paths/flags from the breadcrumb before pulling.
- **Frozen `uv sync` & Drift Immunity (`backend/shared/updater.py`, `install.sh`, `install.ps1`, `scripts/bump-version.sh`, `scripts/preflight.sh`):**
  - Switched updater and installers to `uv sync --frozen` (with managed-mode unfrozen fallback + `uv.lock` restore), added `core.fileMode false` and benign `uv.lock`/filemode-only drift auto-recovery for managed checkouts, and enforced `uv.lock` version parity in `bump-version.sh` and `preflight.sh`.
- **Unconditional Service & Tray Restart (`install.sh`, `install.ps1`):**
  - Running manual/curl updates without `--join` now automatically restarts active `systemd --user`, macOS `LaunchAgent` (via `launchctl kickstart -k`), detached agents, and `splitch tray` without requiring a reboot.
- **Modernized `splitch doctor` & Safe Auto-Fix (`backend/shared/updater.py`, `backend/cli.py`):**
  - Added grouped, color-aware Unicode CLI output (automatic plain fallback when piped or `NO_COLOR=1`) plus new `engine_service`, `engine_config` (detects missing or ephemeral `/tmp` `--slot-save-path`), and `engine_binary_alignment` (detects service vs managed shim mismatch) checks.
  - Extended `splitch doctor --fix` to restore benign managed `uv.lock` drift, repair broken `--slot-save-path`, align `ExecStart` to the managed shim, and restart crash-looping `splitch-llama.service`.
- **Test Isolation & Persistent KV Dir Guard (`tests/conftest.py`, `backend/agent/engine_config_routes.py`):**
  - Added autouse `HOME` / `XDG_CONFIG_HOME` / `APPDATA` / `SPLITCH_DATA_ROOT` isolation fixture so pytest can never touch real user systemd units or LaunchAgents.
  - Rejected ephemeral `/tmp` `--slot-save-path` values in persistent service configs and added `ExecStartPre=mkdir -p` in `99-splitch-runtime.conf`.

## [0.71.0] - 2026-12-22

### Agent & Context Features (P4.4): Vision Relay MVP, Semantic Log Compression, Markdown Knowledge Vault & HITL Screen Capture
- **Automatic Vision Relay MVP (`backend/router/vision_relay.py`, `backend/router/chat_stream_runner.py`):**
  - When a chat turn includes images and the selected target model is text-only, automatically relays the image(s) through the cluster's `vision` alias (or any online vision-capable model) under a `GpuSlotLease`, injects an inspectable `[Vision Context — Untrusted Image Observation]` block (keeping `turn_read_local = True` taint under P0 #2), and emits a `vision_relay` SSE event.
- **Semantic Context & Log Compression (`backend/shared/log_compressor.py`, `backend/router/chat_stream_runner.py`, `backend/router/chat_api.py`):**
  - Automatically prunes noisy boilerplate lines from oversized `run_command`/`grep_search`/`read_file` outputs while preserving 100% of error, traceback, `FAILED`, `AssertionError`, and warning lines.
  - Preserves full raw outputs in a bounded ring buffer (`RawOutputStore`) retrievable via `GET /api/chat/tool-output/{output_id}`.
- **Obsidian-Compatible Markdown Knowledge Vault (`backend/router/vault_kb.py`, `backend/router/chat_tool_schemas.py`, `backend/router/chat_builtin_tools.py`, `backend/router/chat_context.py`, `backend/router/app.py`):**
  - Added strictly opt-in (`SPLITCH_VAULT_PATH`) scoped tools: `vault_search`, `vault_read` (tainted under `is_turn_tainted`), `vault_write`, and `vault_add_todo` (HITL approval-gated in `APPROVAL_REQUIRED_TOOLS` + secret-scrub guard blocking raw API keys/tokens/private keys + symlink/traversal confinement).
  - Added `GET /api/vault/status` and `GET /api/vault/search?q=...` inspection endpoints.
- **Zero-Friction HITL Screen Capture & Micro-Annotation (`dashboard/src/components/chat/ScreenCaptureModal.tsx`, `dashboard/src/components/chat/ChatComposer.tsx`, `dashboard/src/styles/chat.css`):**
  - Added an explicit opt-in **Capture** button in the chat composer using browser-native `navigator.mediaDevices.getDisplayMedia()` with inline **Box**, **Arrow**, **Redact**, and **Undo** canvas annotation tools before attaching rasterized PNGs directly to chat.

## [0.70.0] - 2026-12-22

### Engines & Hardware (P4.3): AMD ROCm 6/7 + iGPU Discovery, Hardware Model Recommender & Colibri Engine Manager
- **AMD ROCm 6/7 & Universal iGPU Support (`backend/shared/gpu_probe.py`, `backend/shared/engines.py`):**
  - Added `parse_amd_smi_json()` for modern ROCm 6.x/7.x `amd-smi` JSON telemetry alongside `rocm-smi` and `/dev/kfd` detection.
  - Added `_is_amd_igpu()` and Linux DRM `mem_info_gtt_total` / 50% shared-RAM unified VRAM budgeting for AMD APUs/iGPUs (Ryzen Raphael/Granite Ridge/Phoenix/Strix/780M/890M/8060S).
  - Updated `select_llama_assets()` and `select_sd_assets()` to match `-hip-` release binaries for `rocm` while excluding `-hip-` from `cpu` fallback selection.
- **Hardware-Aware Model & GGUF Recommender (`backend/shared/model_recommender.py`, `backend/router/models_api.py`, `dashboard/src/components/models/HfCatalogPane.tsx`):**
  - Added `estimate_gguf_fit()` (4-tier fit estimator: `full_gpu`, `unified_memory`, `partial_offload`, `cpu_only`, `too_large`) and `recommend_models_for_node()` selecting optimal per-role (`fast`, `coder`, `heavy`, `vision`, `embed`) models and quants (including `MLX-8bit`/`MLX-4bit` on Apple Silicon).
  - Added `GET /api/models/recommendations` and surfaced a collapsible **Recommended for Hardware** panel in the Models tab with fit-tier badges and 1-click Inspect.
- **Managed Colibri Engine Manager (`backend/shared/colibri_manager.py`, `backend/agent/colibri_routes.py`, `backend/router/colibri_api.py`):**
  - Added pinned loopback-only (`127.0.0.1:8088`) `ColibriSidecarManager` with non-blocking log-redirected process lifecycle, 4-tier `assess_colibri_fit()`, and router/agent routes (`GET /api/colibri/status`, `POST /api/colibri/nodes/{node_id}/start|stop`, `GET /api/colibri/nodes/{node_id}/fit`).

## [0.69.0] - 2026-12-22

### Cross-Model Second Opinion, Disagreement Synthesis & Executable Verification (P4.2)
- **N-Family Cold Review & Consensus Weighting (`backend/router/review_api.py`, `backend/shared/models/review.py`, `backend/router/app.py`):**
  - Added `GET /api/review/candidates` (classifies local models by architecture family — `qwen`, `llama`, `gemma`, `deepseek`, `mistral`, `phi`, `claude`, `gpt`, `gemini`, etc. — and recommends diverse-family reviewers), `POST /api/review/run` (cold-prompts 2..6 local models + optional external reviewers in parallel, down-weights same-family agreement, highlights disagreements, and synthesizes a 3-bullet summary), and `GET /api/review/history`.
  - Added `detect_security_triggers()` flagging auth/approvals/sandbox/updater/installer/TLS/secrets diffs for structured **Security Diff Review** mode (`[CRITICAL]`/`[HIGH]`/`[MEDIUM]`/`[LOW]`).
- **Executable Verification Outranks Consensus (`backend/router/review_api.py`):**
  - Optional `verify_command` runs inside the target node's OS-sandboxed `/workspace/run_command` (fail-closed refusal if `tools_enabled=False` or `cmd_sandbox` is not `bwrap`/`seatbelt`/`appcontainer`/`wsl-bwrap`), overriding LLM consensus when executed (`outranked_by_verification=True`).
- **Opt-In External Reviewers, KV Prefix Reuse & TraceStore Provenance (`backend/router/review_api.py`, `backend/router/trace_store.py`):**
  - Supports opt-in external OpenAI-compatible reviewers with `SecretVault` API key resolution (`http`/`https` scheme validation, explicit `leaves_machine=True` flag, never echoes secrets).
  - Reuses shared `pfx_*` KV snapshots on `llama-server` slot 0 when `shared_prefix` is provided, and persists full verdict/family/verification provenance in `TraceStore` (`review_runs` table + `second_opinion` cluster events).
- **Dashboard Second Opinion UI (`dashboard/src/components/chat/SecondOpinionDialog.tsx`, `ChatToolbar.tsx`, `ChatTab.tsx`, `chat.css`):**
  - Added **Second Opinion (N-Family)** in Chat Toolbar's Layout menu opening a modal with family badges, same-family warning pill, Security Diff Review mode, sandboxed verification probe input, opt-in external reviewer fields with explicit `LEAVES MACHINE` warning badge, and side-by-side reviewer + synthesis cards.

## [0.68.0] - 2026-12-21

### Multi-Slot & Multi-Engine KV, Cross-Node KV Migration & KV Cache Inspector UI (P4.1b)
- **Multi-Slot KV Scheduling (`backend/router/chat_stream_runner.py`, `backend/agent/kv_routes.py`, `backend/agent/main.py`):**
  - Replaced hardcoded `id_slot = 0` with `_select_kv_slot()` scheduling across `0..kv_slots_total-1` (configured from `engine_runtime.json` `parallel` or `SPLITCH_KV_SLOTS`): reuses warm slots for active conversations, allocates free slots with zero eviction, and pages out only the LRU slot when full.
  - Extended `NodeTelemetry` and `NodeKvCacheStatus` with `kv_slots_total`/`slots_total`, `engine_build`, `context_length`, `mlx_prompt_cache`, and `strata_kv_supported`.
- **Cross-Node KV Migration for Failover (`backend/agent/kv_routes.py`, `backend/router/kv_api.py`, `backend/router/chat_stream_runner.py`):**
  - Added `GET /kv/entries/{key}/blob` (raw `.kv` stream + SHA-256/build/context/model headers) and `POST /kv/import` (SHA-256 verification, budget enforcement, fail-closed engine-build & context-length compatibility checks, atomic write + LRU enforcement) on `splitch-agent`.
  - Added `POST /api/kv/migrate` (`migrate_kv_snapshot()`) on the router and automatic best-effort failover KV migration in `chat_stream_runner.py` when a conversation fails over to another compatible `llama-server` node.
- **KV Cache & Budget Inspector UI (`dashboard/src/components/settings/NodesProvisionPane.tsx`, `dashboard/src/components/chat/ChatMessageList.tsx`):**
  - Upgraded Settings → Install Nodes → Engine & Cache with a live KV budget `<progress>` bar, multi-slot / MLX Prompt Cache / Strata KV / engine build pills, and an expandable per-entry snapshot table (`key`, `kind`, `model`, `tokens`, `size`, delete action).
  - Surfaced `slot_id` and `KV Migrated (<node>)` metadata in Agent Chat message KV badges.

## [0.67.0] - 2026-12-21

### Signature KV & Context Lifecycle (P4.1a): KV-Aware Routing, Shared Prefix Snapshots, KV Fork & KV-Aware Compaction
- **KV-Aware Routing (`backend/router/policy.py`, `backend/router/proxy.py`, `backend/router/chat_stream_runner.py`):**
  - Added `_kv_affinity_rank()` to `resolve_route()` scoring eligible nodes by KV warmth (`ram:conv_*` > `disk:conv_*` > `prefix:pfx_*` > cold) while always keeping Gaming-Mode yield, `force_node`, VRAM guards, and verified-vision rules strictly supreme.
  - Added `X-Splitch-Conversation-Id` request header routing and `X-Splitch-KV-Affinity` response header on OpenAI proxy endpoints.
- **Two-Zone Shared Prefix Snapshots (`backend/router/chat_context.py`, `backend/router/chat_stream_runner.py`, `backend/router/swarm.py`):**
  - Refactored `prepare_chat_turn()` into **Zone A (Cacheable Static Prefix)** (base prompt, rules, `AGENTS.md`, `<workspace_environment>`, MCP server tools, static plan/swarm instructions) followed by **Zone B (Dynamic Per-Turn Suffix)** (`<core_memory>`, `<conversation_summary>`, `<active_plan>`, `<current_steps>`, `<recalled_memory>`, `@mentions`).
  - Added deterministic `compute_static_prefix_hash()` (`pfx_{model_slug}_{sha256[:16]}`), automatic background prefix snapshotting, and cross-chat / swarm-worker prefix restore on `llama-server` slot 0.
- **Non-Destructive Conversation Branching as KV Fork (`backend/agent/kv_routes.py`, `backend/router/kv_api.py`, `backend/router/chat_store.py`, `backend/router/chat_api.py`, `dashboard/src/components/chat/ChatMessageList.tsx`, `dashboard/src/components/ChatTab.tsx`):**
  - Added `POST /kv/fork` on `splitch-agent` (fast `os.link` hardlink with atomic `shutil.copy2` fallback, model-affinity check, `kind`/`prefix_hash` metadata, LRU budget enforcement) and `POST /api/kv/nodes/{node_id}/fork` on the router.
  - Added `POST /api/chat/conversations/{conv_id}/fork` copying messages non-destructively into a child conversation (`parent_conversation_id`, `forked_from_message_id`) and cloning the active `.kv` snapshot.
  - Added the **Fork** message action, `.chat-fork-banner`, and `Prefix Cache` / `KV Restored` metadata badges in Agent Chat.
- **KV-Aware Compaction (`backend/router/chat_context.py`, `backend/router/chat_stream_runner.py`):**
  - Added `split_for_compaction_with_boundary()` aligning compaction cuts to saved KV snapshot boundaries within ±2 messages (`boundary_kind: "kv_snapshot" | "turn_count"`), and post-compaction stale-`conv_*` bypass so the next turn restores the clean Zone A `pfx_*` snapshot instead.

## [0.66.0] - 2026-12-21

### In-App Managed Runtime Self-Updater (`uv` & `Node.js`), Engine Safety Gates & KV Cache Save Path UI
- **Post-Swap Binary Smoke Checks & Auto-Rollback (`backend/shared/engines.py`, `backend/shared/strata_manager.py`):**
  - Added post-swap smoke checks before deleting backups for `llama.cpp` (`--version` + `--help` required managed-flag compatibility check), `sd.cpp` (`--help` loader/exit check), `strata` (`--version` check), and `mlx-lm` (`import mlx_lm; import mlx_lm.server` + auto-rollback to previous wheel version). Failed swaps automatically restore the previous working binary and preserve metadata.
- **Tested vs. Latest Engine Update Channel (`backend/shared/runtime_manifest.py`, `backend/shared/engines.py`, `backend/shared/updater.py`, `backend/router/settings_api.py`, `backend/router/app.py`, `backend/agent/main.py`, `backend/cli.py`, `dashboard/src/components/settings/SecuritySystemPane.tsx`):**
  - Added `TESTED_ENGINE_VERSIONS` (`llama.cpp`, `sd.cpp`, `strata`, `mlx-lm`) as the default `"tested"` update channel ceiling, with an opt-in `"latest"` bleeding-edge channel exposed in Settings → Security & System (`Engine channel`), `PATCH /api/settings`, `GET /api/system/engine?channel=...`, `POST /api/system/update-cluster`, and `splitch update --engine-channel` / `splitch engine update --channel`.
- **Cross-OS Managed Runtime Updater (`backend/shared/runtime_manifest.py`, `backend/shared/updater.py`, `backend/router/telemetry.py`, `backend/router/app.py`):**
  - Added SHA-256-verified in-place self-updating for Splitch-managed `uv` (`uv`/`uvx`) and `Node.js` runtimes across Linux (x64/arm64), macOS (x64/arm64), and Windows (x64/arm64) with safe atomic replacement (never touching system-managed runtimes from Homebrew, apt, pacman, or winget).
  - Wired `update_managed_runtimes()` into `perform_update(..., with_engine=True)` prior to `uv sync` and dashboard builds, added managed runtime update reporting to `perform_update(check_only=True)`, logged warnings if secondary engines (`sd.cpp`, `mlx-lm`, `strata`) fail to update, and wired `runtime_update_available` into `ClusterState.update_summary`.
- **Windows Theme Icon Sync Parity (`backend/desktop/shortcuts.py`):**
  - Expanded Windows shortcut discovery (`_windows_splitch_shortcuts()`, `_windows_desktop_dirs()`) to cover Inno Setup Start Menu & Desktop shortcuts (`Splitch AI Orchestrator.lnk`, `Splitch System Tray.lnk`, `Splitch Doctor.lnk`), OneDrive-redirected Desktop folders (via Win32 `SHGetFolderPathW` + `OneDrive*` env vars), and pinned Taskbar `.lnk` shortcuts, batch-updating all shortcuts in a single PowerShell call.
- **Settings UI Wording & KV Cache Save Path (`dashboard/src/components/settings/SecuritySystemPane.tsx`, `dashboard/src/components/settings/NodesProvisionPane.tsx`, `backend/agent/kv_routes.py`, `backend/agent/engine_config_routes.py`):**
  - Clarified the Settings → Security & System update checkbox and confirmation dialog to `Include installed engines & runtimes (llama.cpp, sd.cpp, strata, mlx-lm, uv, Node.js)`.
  - Added the `KV Cache Save Path (--slot-save-path)` input and active `cache_dir` pill to Settings → Nodes → Engine & Cache tuning panel across Linux, macOS, and Windows.
  - Updated `kv_cache_dir()` to honor `slot_save_path` persisted in `engine_runtime.json` (priority: `SPLITCH_KV_CACHE_DIR` env > `engine_runtime.json` > `<storage_root>/.splitch_kv_cache`) and validated paths before writing `engine_runtime.json`.

## [0.65.0] - 2026-12-21

### Windows-to-Linux Full Parity, Full Intel GPU Support & Native Win32 AppContainer Sandbox
- **Frozen `.exe` Agent Fix, Windowless `splitchw.exe`, Branded Icons & System Tray (`backend/cli.py`, `backend/desktop/shortcuts.py`, `infra/windows/splitch.spec`, `infra/windows/splitch.iss`, `.github/workflows/release-windows.yml`):**
  - Fixed `_cmd_up()` in frozen PyInstaller `splitch.exe` spawning `sys.executable -m uvicorn ...` (which crashed the local agent immediately and left the dashboard with zero CPU/RAM/VRAM telemetry); frozen builds now invoke `[sys.executable, "agent", ...]` with `CREATE_NO_WINDOW`.
  - Added `_ensure_std_streams()` for windowless GUI launchers and multi-target `infra/windows/splitch.spec` producing both CLI `splitch.exe` and windowless `--noconsole` `splitchw.exe` sharing `_internal/` with a branded `splitch.ico` generated from `render_ico_bytes()`.
  - Updated `splitch.iss` to embed `splitch.ico`, run `secret init-keys`, `tls init`, optional `tls trust`, and `desktop install`, and launch via windowless `splitchw.exe launch` (`https://127.0.0.1:8080`, starting background router + agent + `pystray` tray + chromeless app window).
  - Added native Windows WinRT toast notifications in `send_desktop_notification()` and a live frozen `splitch.exe up` router+agent health smoke test in `release-windows.yml`.
- **Full Intel GPU Support & Live Windows Telemetry (`backend/shared/gpu_probe.py`, `backend/shared/engines.py`, `backend/shared/models/`, `dashboard/src/components/settings/NodesProvisionPane.tsx`, `install.ps1`, `install.sh`):**
  - Wired Windows CIM into `detect_gpus_sync()` so Windows Intel/AMD hosts auto-select `vulkan` instead of falling back to `cpu` during install.
  - Added 64-bit `HardwareInformation.qwMemorySize` registry lookup (eliminating WMI's 4 GB `AdapterRAM` cap on Intel Arc A770/B580 & AMD cards), WDDM/DRM 50% shared-RAM unified VRAM budgeting for Intel iGPUs (UHD/Iris/Xe/Core Ultra), live `xpu-smi stats` polling, and optional `sycl` (Intel oneAPI) backend support across `llama.cpp` and `sd.cpp`.
- **Windows CA Trust & Bundle Update Checks (`backend/cli.py`, `backend/shared/updater.py`):**
  - Added `splitch tls trust` (installs `cluster-ca.pem` into Windows `CurrentUser\Root` via `certutil -user` or macOS login keychain with zero admin prompt).
  - Updated `check_update()` for frozen `.exe` bundles to check GitHub Releases cleanly instead of returning a git-checkout error.
- **Native Windows OS Command Sandboxing (`backend/agent/win_sandbox.py`, `backend/agent/tools.py`, `backend/router/chat_context.py`):**
  - Implemented zero-prereq Win32 AppContainer + Job Object (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`) sandboxing (`appcontainer` / `appcontainer+net`) as the default on Windows 10/11 Home & Pro (kernel-enforced workspace-only ACLs + blocked outbound network unless `allow_net=True`).
  - Added WSL2 + `bwrap` (`wsl-bwrap` / `wsl-bwrap+net`) as automatic fallback and explicit opt-in for systems with WSL2 installed.

## [0.64.4] - 2026-12-21

### Harden Windows Installer Partial-Install Recovery
- **Incremental Component Persistence (`install.ps1`):** Added `Save-PartialInstallMeta` called from `Record-Component` so `installed_components` (`vcredist_winget`, `git_winget`, `uv_managed`, `node_managed`) are flushed to `install_meta.json` (`status = "in_progress"`) immediately instead of being lost if a later step fails; Step 8 finalizes `status = "installed"`.
- **Fresh-Shell `uv` Reuse (`install.ps1`):** Called `Refresh-SessionPath` at the start of Step 2 so a previous failed run's `$BinDir\uv.exe` is detected and reused in a new terminal without re-downloading.
- **Corrupted Git Checkout Auto-Recovery (`install.ps1`):** Added `Test-GitRepoHealthy` in Step 3 to detect broken/interrupted `.git` checkouts, wipe `$AppDir`, and re-clone cleanly, plus `$LASTEXITCODE` checks on `git fetch`, `git pull --ff-only`, and `git clone`.

## [0.64.3] - 2026-12-21

### Fix Windows Installer ExecutionPolicy Failure During Dashboard Build
- **PowerShell ExecutionPolicy Detection & `npm.cmd` Resolution (`install.ps1`):** Added `Test-AndMitigateExecutionPolicy` (detects `Restricted`/`AllSigned`/`Undefined`, applies temporary process-scoped `Bypass` with GPO-lock fallback) and `Resolve-NpmCommand` (explicitly resolves `npm.cmd` instead of bare `npm`, which PowerShell resolves to blocked `npm.ps1` shims at 62% Dashboard build). Added `$LASTEXITCODE` checks after `npm ci`/`install` and `npm run build`, and updated the uninstaller hint to include `-ExecutionPolicy Bypass`.
- **Windows Managed Node Discovery (`backend/shared/updater.py`):** Updated `_find_node_bin()` on Windows to prefer `npm.cmd` over `npm` on `PATH` and discover Splitch-managed `<SPLITCH_DATA_ROOT>/node/node.exe` + `npm.cmd`.

## [0.64.2] - 2026-12-21

### Fix Model Inventory Cache Invalidation Race After Download Completion
- **Synchronous Cache Invalidation (`backend/agent/downloads.py`, `backend/agent/main.py`):** Invoked `model_inventory_cache.invalidate()` synchronously right before setting `job.status = "completed"` in `run_hf_download()` and `run_hf_mlx_download()`, eliminating the race where immediate `/files/models` reads after download completion saw stale shard counts (fixes intermittent `test_multipart_gguf_pull_scan_and_delete` CI flake across macOS and Linux).

## [0.64.1] - 2026-12-21

### Warmed-Up Benchmark Harness & Fresh Live KV-Resume / Concurrency Numbers
- **Benchmark Harness (`scripts/bench_compare.py`):** Added automatic pre-benchmark warm-up pass (`--no-warmup` opt-out) to eliminate cold-load skew, fenced-JSON stripping for strict JSON evals, and Markdown rendering of the `1 / 2 / 4` concurrency scaling table.
- **Live Cluster Benchmarks (`docs/wiki/Benchmarks.md`, `README.md`):** Published warmed-up `v0.63.0` numbers over CA-verified HTTPS with `--slot-save-path` enabled on `llama-server` and concurrent `mlx-lm` (`Qwen3.5-9B-MLX-8bit`) on Apple M4: **28.2×** (8k) / **81.9×** (32k) KV-prefix resume speedup, **120.71 tok/s** 4-stream aggregate on RTX 4090, and **30.4 ms** Gaming-Mode yield to Apple M4 MLX (`325.6 ms` TTFT).

## [0.64.0] - 2026-12-20

### Live `v0.63.0` Benchmarks, Human-Voice README & Community Prep
- **Live Cluster Benchmarks (`docs/wiki/Benchmarks.md`):** Replaced stale `v0.38.0` baseline with live `v0.63.0` numbers over CA-verified HTTPS (`heavy` 49.13 tok/s, Gaming-Mode yield `40.4 ms` / recover `27.9 ms`, cold prefill 8k/32k, plus transparent `--slot-save-path` note for disk KV restore).
- **README De-Densification (`README.md`):** Rewrote from ~291 dense lines to ~145 scannable lines with a plain 2-sentence positioning opener, Gaming-Mode + KV lifecycle focus, honest Core/Beta table, and HTTPS-first Quickstart.
- **GitHub Issue Templates & Discussions (`.github/ISSUE_TEMPLATE/`):** Added YAML issue forms for `bug_report.yml` and `feature_request.yml`, plus `config.yml` linking to GitHub Discussions (enabled on repository).
- **In-App Report Bug & Discussions Links (`dashboard/src/components/settings/SecuritySystemPane.tsx`):** Added `buildReportBugUrl()` pre-filling only Splitch version, OS, and active engine (zero hostnames, IPs, or local paths) alongside external **Discussions** link.

## [0.63.0] - 2026-12-20

### Cross-Platform Multi-Engine Updater, Service/Tray Self-Restart & Clean Update UI
- **Unified Runtime Manifest & Multi-Engine Update Checks (`backend/shared/runtime_manifest.py`, `backend/shared/engines.py`, `backend/shared/models/telemetry.py`, `dashboard/src/types.ts`):**
  - Centralized pinned SHA-256 digests for Splitch-managed `uv` (`0.13.5`) and `Node.js` (`22.14.0`) across Linux, macOS, and Windows (matching `install.sh` and `install.ps1`).
  - Added `ComponentUpdateInfo` + `EngineStatus.components` + `runtime_update_available` covering `llama.cpp`, `sd.cpp`, `strata`, `mlx-lm`, `uv`, and `Node.js` with direct upstream release URLs.
- **Cross-Platform Service & Tray Self-Restart (`backend/shared/updater.py`, `backend/desktop/shortcuts.py`, `backend/desktop/tray.py`):**
  - macOS: checks `com.splitch.agent`, `ai.splitch.agent`, `com.splitch.router`, and `ai.splitch.router` launchd labels before falling back to `_restart_detached_agent()`.
  - Linux: `start_tray_detached()` launches via `systemd-run --user --no-block --collect` outside `splitch-agent.service`'s cgroup with `_linux_desktop_env()`.
  - Windows: `start_tray_detached()` adds `CREATE_NEW_PROCESS_GROUP` alongside `CREATE_NO_WINDOW | DETACHED_PROCESS`.
  - All 3 OSes: writes `<data_root>/tray_restart.ts` before service restarts; `TrayController.poll_once_sync()` detects newer stamps and cleanly self-reexecs inside the user's GUI session.
- **Clean Update UI (`dashboard/src/components/settings/SecuritySystemPane.tsx`):**
  - Collapses Splitch's raw git commit list behind a **"View changes (N)"** button + external **"Releases"** GitHub link.
  - Renders compact `Current → Latest · Update available` rows with external GitHub/PyPI release links for all installed engines and managed runtimes.

## [0.62.0] - 2026-12-20

### Concurrent Apple Silicon MLX Sidecar, Download UX, Alias Editor & Auto-Alias Recency
- **Concurrent `mlx-lm` Sidecar (`backend/agent/mlx_routes.py`, `backend/agent/telemetry_poller.py`, `backend/agent/main.py`):** Added managed on-demand `mlx-lm` sidecar (`SPLITCH_MLX_PORT`, default `8087`) mirroring Strata so Apple Silicon nodes serve GGUF (`llama-server`) and MLX (`mlx-lm`) simultaneously. Surfaces on-disk managed MLX snapshots in `NodeTelemetry.mlx_models` even while idle, auto-starts on first `/mlx/proxy/*` or `/models/load` request, and evicts cleanly on Gaming-Mode yield.
- **Router MLX Proxy & Policy (`backend/router/policy.py`, `backend/router/telemetry.py`, `backend/router/proxy.py`, `backend/router/anthropic_api.py`, `backend/router/chat_stream_runner.py`):** Added `RouteDecision.use_mlx_proxy`, `/mlx/proxy/*` upstream resolution, and `*t.mlx_models` enumeration across routing, `/v1/models`, Anthropic alias resolution, and Gaming-Mode yield cleanup.
- **MLX Download Progress & Startup UX (`backend/agent/downloads.py`, `dashboard/src/components/models/DownloadsDock.tsx`):** Added `_preflight_mlx_repo_total_bytes()` and `precomputed_total` locking in `make_job_tqdm()` so tiny metadata files (`config.json`) never overwrite `total_bytes` or jump to `99.9%`. Displays `"Starting… (X.XX GB)"` with an indeterminate progress bar until bytes flow.
- **Manual Alias Editor Picker (`dashboard/src/components/models/AliasDialogs.tsx`, `ModelsTab.tsx`, `ChatTab.tsx`, `SecondaryChatPane.tsx`, `App.tsx`):** Replaced browser-filtered `<datalist>` with a `<select>` dropdown + `"Custom model ID…"` option listing all `models`, `strata_models`, and `mlx_models` on the selected node, plus inline diagnostic hints for unserved on-disk MLX/GGUF files.
- **Auto-Alias Recency Promotion & Non-Abliterated Tie-Break (`backend/router/auto_aliases.py`, `backend/router/telemetry.py`):** Added `downloaded_at` on `LoadedModel` so recently downloaded competitive models (within `SPLITCH_RECENT_DOWNLOAD_WINDOW_S`, default `900s`) bypass `HYSTERESIS_MARGIN`, preferred standard/non-abliterated weights over `uncen`/`abliterated` variants on equal scores, and forwarded `force=True` through `sync_auto_aliases()`.

## [0.61.2] - 2026-12-20

### Co-Located Cluster CA Parity & Benchmark Script Fixes
- **Co-Located Agent Auto-Signing (`backend/shared/tls.py`):** In `resolve_tls_files(..., role="agent")`, when `agent.crt`/`agent.key` are absent but local `cluster-ca.pem` + `cluster-ca.key` exist on the same host, automatically generate `agent.key` + CSR and sign `agent.crt` locally via `sign_agent_csr()`.
- **CLI & Installer CA Parity (`backend/cli.py`, `install.sh`, `install.ps1`):** Upgraded `splitch tls init` to initialize the Cluster Root CA (`cluster-ca.pem` + `0600 cluster-ca.key`) and CA-signed `router.crt`/`router.key` via `ensure_router_cert()`, updated `splitch tls status` to check `router.crt` → `agent.crt` → `splitch-selfsigned.crt`, and removed the obsolete OpenSSL warning from `install.ps1` (pure ASCII).
- **Thinking-Model TTFT & KV `ok` Verification (`scripts/bench_compare.py`, `scripts/bench_kv_resume.py`):** Counted `delta.reasoning_content` / `delta.reasoning` alongside `delta.content` when recording `ttft_ms` (plus reasoning token fallback estimate when `usage` is omitted), and checked `ok is False` on HTTP 200 responses from `/api/kv/nodes/{node_id}/save` and `/restore`.

## [0.61.1] - 2026-12-20

### Reload Router HTTP Clients After CSR Signing
- **Live Cluster CA Trust Reload (`backend/router/app.py`, `backend/router/settings_api.py`):** Called `await cluster.reload_http_clients()` immediately after `sign_agent_csr()` in `POST /api/nodes` and `POST /api/system/tls/sign-csr` so a freshly bootstrapped Cluster Root CA is trusted by the router's polling/proxy clients without requiring a manual router restart.

## [0.61.0] - 2026-12-20

### Router-as-Cluster-CA & Worker CSR Signing (Pure-Python `cryptography.x509`)
- **Pure-Python Cluster Root CA Engine (`backend/shared/tls.py`):**
  - Eliminated the `openssl` CLI dependency across Linux, macOS, and Windows by implementing CA, CSR, leaf cert generation, and certificate inspection with pure-Python `cryptography.x509` (ECDSA P-256).
  - Added `ensure_cluster_ca()` (`cluster-ca.pem` + `0600 cluster-ca.key`, backing up legacy self-signed bundles to `cluster-ca.legacy.pem`), `ensure_router_cert()` (`router.crt` / `router.key` signed by the Cluster CA), `generate_agent_csr()`, and `sign_agent_csr()` (verifies CSR signature, rejects wildcards/invalid SANs, enforces `CA:FALSE` + `serverAuth`).
- **Automatic Router CA Trust & CSR Endpoints (`backend/router/telemetry.py`, `backend/router/app.py`, `backend/router/settings_api.py`, `backend/shared/models/`):**
  - Updated `ClusterState.httpx_verify` to automatically trust `cluster-ca.pem` using `ssl.create_default_context(cafile=...)` (eliminating `httpx` `verify=<str>` warnings) and added `reload_http_clients()`.
  - Added `csr_pem` support to `POST /api/nodes` (`NodeRegisterResponse` returns `agent_cert_pem` + `ca_bundle_pem` without persisting them in `ClusterState`), added authenticated `POST /api/system/tls/sign-csr`, and updated `POST /api/auth/rotate-tls` to rotate `router.crt` by default (`{"rotate_ca": true}` to rotate the root CA).
- **Worker Enrollment CLI & Join Integration (`backend/cli.py`, `backend/shared/cluster_join.py`, `docs/wiki/API-Reference.md`):**
  - Added `splitch tls enroll <router_url>` (local `agent.key` + CSR → signed `agent.crt` + `cluster-ca.pem` → service restart) and wired automatic CSR enrollment into `splitch join` and `splitch agent --join`.

## [0.60.0] - 2026-12-20

### P2 Reproducible Benchmarks, KV Resume Harness & Support Matrix
- **Routing Strategy Comparison Harness (`scripts/bench_compare.py`):** Standalone runnable script comparing `Splitch Auto` (`auto`), `Always-Largest` (`heavy`), and `Always-Fastest` (`fast`) across mixed Q&A, code, long-prompt, tool-call, and JSON adherence workloads, plus optional `--concurrency`, `--include-gaming-yield`, `--ca-bundle`, and `--insecure`. Emits JSON + Markdown tables.
- **KV-Prefix Resume Benchmark (`scripts/bench_kv_resume.py`):** Standalone script measuring cold prefill TTFT vs. warm KV save/restore TTFT via `/api/kv/nodes/{node_id}/save` and `/api/kv/nodes/{node_id}/restore`, snapshot size, speedup, optional `--unload-between` and `--test-trim-branch`, emitting JSON + Markdown + Mermaid `xychart-beta`.
- **Support Matrix & Benchmarks Docs (`docs/wiki/Support-Matrix.md`, `docs/wiki/_Sidebar.md`, `docs/wiki/Benchmarks.md`):** Published OS × GPU Vendor × Engine compatibility table (`CI-tested` / `hand-tested` / `untested`, distinguishing AMD ROCm detection vs. inference) and Feature Maturity table (`Core` / `Beta` / `Experimental`), plus reproduction commands in `Benchmarks.md`.

## [0.59.0] - 2026-12-20

### P2 Trust, Provenance, Verified Capabilities & Swarm Durability
- **Fail-Closed Binary Audit & Provenance (`backend/shared/engines.py`, `backend/router/security_audit.py`):**
  - Recorded `source_url`, `platform`, `asset_sha256`, and `verified_upstream_digest` in managed `llama.cpp` and `sd.cpp` metadata.
  - Hardened `audit_installed_binaries()` to audit `llama-server`, `sd.cpp`, and `strata` (`read_strata_engine_meta()`) fail-closed: missing binary → `medium`, missing SHA-256 → `high` unverified finding, hash mismatch → `critical`, missing upstream digest → `low`.
- **Discovered vs. Verified Capabilities (`backend/shared/models/telemetry.py`, `backend/agent/model_files.py`, `backend/agent/telemetry_poller.py`, `backend/agent/main.py`, `backend/router/auto_aliases.py`, `backend/router/policy.py`, `dashboard/src/types.ts`):**
  - Added `verified_capabilities` and `capability_source` (`discovered` | `verified`) strictly from paired `mmproj`, GGUF metadata, MLX vision config, Ollama `/api/show`, or engine modality declarations.
  - Awarded `+18.0` verified-vision bonus in `score_candidate()` and added prefer-verified-with-fallback routing in `policy.py` for multimodal image requests.
- **Empirical Scheduler Feedback Loop (`backend/router/trace_store.py`, `backend/router/auto_aliases.py`):**
  - Aggregated `avg_load_ms` (from `model_load` cluster events), `peak_vram_mb`, and `ttft_p95_ms` in `TraceStore.node_model_stats()`.
  - Applied empirical VRAM fit sizing and a decoupled cold-load penalty on unloaded `fast` candidates.
- **Swarm Durability & Recovery (`backend/router/chat_store.py`, `backend/router/swarm.py`, `backend/router/app.py`, `dashboard/src/components/chat/SwarmCard.tsx`, `dashboard/src/components/chat/SwarmInspectorPane.tsx`):**
  - Added `ChatStore.recover_interrupted_swarms()` invoked on router startup, stale file-lock eviction in `acquire_file_lock()`, hardened `cancel_run()`, and explicit `Experimental` badges in the Swarm UI.

## [0.58.0] - 2026-12-20

### P1 Standalone → Worker Conversion, Pre-1.0 `owner` Schema & Chat Context UI Redesign
- **Graceful Standalone → Worker Node Switch (`backend/shared/cluster_join.py`, `backend/router/app.py`, `backend/cli.py`, `dashboard/src/components/settings/NodesProvisionPane.tsx`, `docs/wiki/API-Reference.md`):**
  - Added `X-Splitch-Router-Public-Key` response header on `POST /api/nodes` so joining nodes pin the target router's Ed25519 key automatically.
  - Added `splitch join <router_url>` CLI and `POST /api/system/join-cluster` endpoint + **Join Existing Cluster** Settings UI card. Fails fast on rejected registration with zero local side effects; otherwise stops/disables local standalone router, flips `install_meta.json` to `agent_only: true`, repoints `desktop.json`, archives unused router DBs/files (`--purge-router-data` optional), and always preserves `models/`.
- **Pre-1.0 Schema Prep (`backend/router/chat_store.py`, `backend/router/memory_store.py`, `backend/router/trace_store.py`, `backend/shared/models/`, `dashboard/src/types.ts`):**
  - Added `owner TEXT NOT NULL DEFAULT 'local'` with idempotent `ALTER TABLE` migrations and composite indexes to `conversations`, `artifacts`, `memories`, and `traces`.
  - Added a dedicated `workspaces` SQLite table (`owner TEXT NOT NULL DEFAULT 'local'`, `UNIQUE(node_id, subpath)`) with automatic idempotent backfill from `conversations.workspace_subpath`.
- **Chat Context Dialog & Usage Meter UI Redesign (`dashboard/src/components/ContextRing.tsx`, `dashboard/src/components/chat/ChatDialogs.tsx`, `dashboard/src/styles/chat.css`):**
  - Replaced the cramped `32px` circular percentage ring with a clean horizontal `<progress>` usage meter card with legible tabular tokens and percentage readout. Restructured the modal header (title, Close button, tab bar) and grouped Context Budget + `Auto-Compact` + `Compact Now` into a dedicated card.

## [0.57.0] - 2026-12-20

### P1 Stability, Aliases & Agent Lifecycle
- **Node Health Hysteresis (`backend/router/config.py`, `backend/router/telemetry.py`, `backend/shared/models/telemetry.py`, `splitch.example.toml`):** Added configurable `health_offline_threshold` (default `3`) and `health_online_threshold` (default `2`) to stop single-poll flapping, while keeping cold-start discovery instant.
- **Stale `loading` Watchdog & Model Load-Time Profiling (`backend/agent/main.py`, `backend/shared/models/telemetry.py`, `backend/router/telemetry.py`, `dashboard/src/components/ModelsTab.tsx`):** Tracked `loading_since_ts`, `loading_stalled`, `last_load_ms`, and `last_load_kind` (`cold`/`warm`) across `POST /models/load` and `poll_once()`. Models stuck in `loading` past `SPLITCH_STALE_LOADING_TIMEOUT_S` (default `180s`) are flagged and receive a single cooldown-guarded (120s) watchdog unload. Recorded `model_load` events in `TraceStore` and surfaced elapsed loading / stalled / load-time badges in **Models & Aliases**.
- **Alias Churn Elimination & Deleted Alias Tombstones (`backend/router/auto_aliases.py`, `backend/router/telemetry.py`, `backend/router/models_api.py`, `dashboard/src/components/ModelsTab.tsx`, `docs/wiki/API-Reference.md`):**
  - Stopped cosmetic `auto_score`/`auto_reason` drift from rewriting `aliases.json` or emitting `auto_aliases_updated` events; decoupled `inventory_signature` from transient `loading` flicker; smoothed the `TraceStore` sample ramp; added 15s cooldown and structured re-rank logs; sorted alias rows deterministically.
  - Persisted tombstones in `deleted_aliases.json` on `DELETE /api/aliases/{name}` so upgrades/restarts/recomputes never resurrect deleted defaults. Added `POST /api/aliases/restore-defaults` and a **Restore Defaults** toolbar button.
- **Cross-Platform `splitch-agent` Restart on Update (`backend/cli.py`, `backend/shared/updater.py`):** Recorded `agent.pid` + `agent_launch.json` (`0600` on POSIX) on `splitch agent` startup and expanded `_restart_active_services()` across Linux (`systemd --user` and system units as root), macOS (`launchd`), and detached/Windows `agent.pid` respawns (spawning replacement before exiting when self-restarting).

## [0.56.0] - 2026-12-20

### P0 Security Items 6–9: `SECURITY.md`, Trust Model, Single-Use WS Tickets & SSRF IP Pinning
- **`SECURITY.md` (`SECURITY.md`):** Added private vulnerability reporting policy (`security/advisories/new`), supported versions, 72h acknowledgement SLA, and core security invariants.
- **Trust Model, Uncensored-Model Guidance & Fail-Closed Host Sandbox (`backend/router/chat_context.py`, `backend/router/chat_stream_runner.py`, `docs/wiki/Security-and-Troubleshooting.md`):** Documented `turbo_safe`/`full_auto` sandbox trust boundaries and uncensored/abliterated model prompt-injection guidance; updated `requires_tool_approval` to fail closed (require human approval) whenever `target_sandbox` is `none` or `host`.
- **Single-Use WebSocket Tickets & Tray Migration (`backend/router/auth.py`, `backend/router/app.py`, `backend/shared/models/platform.py`, `backend/desktop/tray.py`, `docs/wiki/API-Reference.md`):** Added `POST /api/auth/ws-ticket` (`wst_...`, 30s TTL, strictly single-use) and updated the desktop tray to exchange its Bearer key for a short-lived ticket (falling back to `Authorization: Bearer` headers, never placing API keys in `?token=` query strings).
- **SSRF DNS-Rebinding Hardening (`backend/router/web_search.py`):** Added `_resolve_public_url` (blocking IPv4-mapped IPv6 private/loopback/link-local addresses) and `_build_pinned_url` so `execute_web_fetch` pins the resolved public IP per redirect hop with `Host` and TLS `sni_hostname`.

## [0.55.0] - 2026-12-20

### P0 Security Hardening: Always-On Auth, Always-HTTPS, CSRF Guard, `web_fetch` Taint & Safe Rollback
- **Always-Authenticated Auto-Generated Keys & Live Rotation (`backend/router/auth.py`, `backend/router/app.py`, `backend/cli.py`, `dashboard/src/components/settings/SecuritySystemPane.tsx`, `install.sh`, `install.ps1`):**
  - Eliminated keyless router startup: `install.sh`, `install.ps1`, `splitch up`, `splitch router`, and router startup auto-generate a `sp_...` API key (`0600` salted `scrypt` hash) and Ed25519 agent keypair if missing.
  - Added `POST /api/auth/rotate-key` (revokes other sessions, returns new key once), `POST /api/auth/rotate-agent-keys`, `POST /api/auth/rotate-tls`, CLI commands `splitch secret init-keys|show-key|rotate-key`, and a **Key & Certificate Management** card in **Settings → Security & System**.
- **Always-HTTPS Default (`backend/shared/tls.py`, `backend/desktop/shortcuts.py`, `backend/cli.py`):**
  - Auto-generates ECDSA P-256 SAN TLS certificates at install/startup (`--http` / `--behind-proxy` / `SPLITCH_ALLOW_HTTP=1` explicit opt-out for reverse proxies), defaults `DesktopConfig.router_url` and CLI URLs to `https://127.0.0.1:8080`, and auto-upgrades stale `http://` entries in `desktop.json`.
- **CSRF Defense-in-Depth & FastAPI Pin (`backend/router/app.py`, `pyproject.toml`, `tests/test_csrf_guard.py`):**
  - Applied `Origin`, `Sec-Fetch-Site: cross-site`, and browser-simple content-type (`text/plain`, `application/x-www-form-urlencoded`, `multipart/form-data`) checks to both `"open"` and `"cookie"` mutating `/v1/*`, `/api/*`, and `/infill` routes; pinned `fastapi>=0.115.12`.
- **`web_fetch` Exfiltration Hardening (`backend/router/chat_context.py`, `backend/router/chat_stream_runner.py`, `backend/router/swarm.py`):**
  - Expanded turn taint tracking across `read_file`, `grep_search`, `list_dir`, `run_command`, `git_*`, `mcp__*`, `vault_*`, and `@` mentions in both Agent Chat and Swarm, and required approval for `web_fetch` URLs not explicitly typed by the user.
- **Safe Rollback & Signed-Update TOCTOU Fix (`backend/shared/updater.py`, `backend/shared/models/platform.py`, `backend/cli.py`):**
  - Added dirty-tree guard to `perform_rollback` (with `--force` / `force=True` override) and fixed `perform_update` (`SPLITCH_REQUIRE_SIGNED_UPDATES=1`) to verify and fast-forward directly to an immutable commit SHA.
- **OpenAPI Auth/CSRF/Installer Matrix (`tests/test_auth_matrix.py`, `tests/test_csrf_guard.py`, `tests/test_security.py`, `tests/test_ui_e2e.py`):**
  - Added OpenAPI-generated auth/CSRF sweeps, GET-only & zero-secret `/install.sh` + `/install.ps1` assertions, key/cert rotation tests, and Chromium E2E test for **Rotate API Key**.

## [0.54.1] - 2026-12-20

### Inno Setup Brace Escaping Fix
- **Windows Setup `.exe` Build Fix (`infra/windows/splitch.iss`):** Escaped the PowerShell script block `{` as `{{` in `[Run]` so Inno Setup 6 compiles `Splitch-Setup-vX.Y.Z-win-x64.exe` cleanly on GitHub Actions `windows-latest`.

## [0.54.0] - 2026-12-20

### Zero-Prerequisite Windows Installer, Native `.exe` Setup & 3-Tier Uninstaller
- **Zero-Prerequisite Fresh Windows 11 Install (`install.ps1`):** Automatically checks and installs missing Visual C++ 2015–2022 Redistributable (`Microsoft.VCRedist.2015+.x64`/`.arm64`) and Git for Windows (`Git.Git`) via `winget` (with automatic session `PATH` refresh and a zero-git GitHub `.zip` archive fallback when `winget` is unavailable), tracking Splitch-installed components in `install_meta.json`.
- **Interactive & Scripted 3-Tier Windows Uninstaller (`install.ps1`, `%LOCALAPPDATA%\splitch\uninstall.ps1`):** Registers **Splitch AI Orchestrator** in Windows Settings → Installed Apps (`HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\Splitch`), stops lingering Splitch/engine processes, removes User `PATH` entries, and offers 3 modes (`-KeepAll`, `-KeepModels`, `-Purge`, plus `-UninstallPrereqs` to optionally remove Splitch-installed `winget` prerequisites).
- **Native Windows Setup `.exe` (`infra/windows/splitch.iss`, `.github/workflows/release-windows.yml`):** Builds `Splitch-Setup-vX.Y.Z-win-x64.exe` via Inno Setup wrapping the PyInstaller standalone bundle with VC++ check, automatic `llama.cpp` install task, User `PATH` registration, Start Menu/Desktop shortcuts, and the matching 3-tier uninstaller (`/KEEPALL`, `/KEEPMODELS`, `/PURGE`), published alongside `splitch-vX.Y.Z-win-x64.zip` and `SHA256SUMS-win-x64.txt`.
- **Docs & Prerequisites (`README.md`, `docs/wiki/Installation-and-Deployment.md`, `docs/wiki/CLI-and-Updater-Reference.md`, `tests/test_installer.py`):** Documented prerequisites (explicitly noting Splitch auto-installs all missing prerequisites), Windows `.exe` vs. `install.ps1` workflows, and 3-tier uninstall flags.

## [0.53.1] - 2026-12-20

### Windows PowerShell 5.1 Installer Parse Fix
- **BOM-Free Pure-ASCII `install.ps1` (`install.ps1`, `scripts/preflight.sh`, `.github/workflows/ci.yml`, `tests/test_installer.py`):** Stripped the leading UTF-8 BOM (`U+FEFF`) and replaced non-ASCII em-dashes (`—`) with ASCII `-` so `irm ... | iex` parses cleanly under Windows PowerShell 5.1 without the `"The ampersand (&) character is not allowed"` cascade. Enforced BOM-free pure-ASCII invariants in `preflight.sh`, `tests/test_installer.py`, and Windows PowerShell 5.1 AST parsing in GitHub Actions `windows-latest` CI.

## [0.53.0] - 2026-12-16

### UI/UX Precision, Components Separation, Settings Unification & Docs Sync
- **Centered Left Rail & 75% Active Indicator (`dashboard/src/App.tsx`, `dashboard/src/styles/base.css`):** Removed the horizontal `.tablist` class leak from `.nav-rail__tabs`, centered `.nav-rail__sep`, and styled the selected rail icon indicator as a centered `75%`-width bottom border.
- **Node Models vs. Components Separation (`dashboard/src/components/ModelsTab.tsx`, `dashboard/src/styles/panels.css`):** Moved sidecar components (`mmproj`, `t5`, `vae`, `clip`, `imatrix`) out of runnable `Node Models` (and its node filter counts / `Select All`) into a collapsible `Model Components & Projectors` disclosure below the table.
- **`Aliases` Layout & Inline Auto-Score/Reasoning (`dashboard/src/components/ModelsTab.tsx`, `dashboard/src/App.tsx`, `dashboard/src/styles/panels.css`):** Bounded `col-alias` (`22rem` default / `20rem` manage) with `vertical-align: top` and restored the muted `.alias-reason` subline (`score · reason`) under `Auto` aliases.
- **Unified Settings Inputs & Subcards (`dashboard/src/styles/panels.css`, `dashboard/src/styles/studio-settings.css`, `dashboard/src/components/settings/SecuritySystemPane.tsx`):** Styled all text, number, URL, search, and password inputs uniformly with `:focus-visible` accent rings and recessed `var(--bg)` surfaces inside `.settings-subcard`.
- **Docs & Screenshots (`scripts/capture-screenshots.py`, `docs/wiki/Security-and-Troubleshooting.md`, `docs/assets/screenshots/`):** Updated screenshot generator selectors for the `v0.50+` layout, refreshed screenshots, and updated Security wiki docs.

## [0.52.0] - 2026-12-16

### Supply-Chain, OSV.dev CVE & Binary Integrity Security Audit
- **OSV.dev CVE, MCP, Skill & Binary Auditor (`backend/router/security_audit.py`, `backend/router/app.py`, `backend/router/skills_api.py`):**
  - Added on-demand `GET`/`POST /api/security/audit` cross-checking installed Python (`PyPI`), dashboard (`npm` lockfile), and `npx`/`uvx` MCP server packages against `OSV.dev` (`/v1/querybatch`), with an offline static-only mode (`include_cve=false`).
  - Added static MCP auditing (unpinned `@latest`/unversioned `npx`/`uvx`, shell wrappers, plaintext remote `http://`, inline secret env vars) and `SKILL.md` scanning (`curl | sh`, obfuscated `base64 -d | sh`, credential paths, prompt-injection bypass phrases), surfacing `risk_level` / `risk_count` on `SkillItem`.
- **Fail-Closed Engine Binary Digest Verification (`backend/shared/engines.py`):**
  - Verified GitHub Release `asset["digest"]` (`sha256:...`) during `llama-server` and `sd.cpp` downloads (unlinking and failing closed on mismatch) and persisted `binary_sha256` into `llama-install.json` / `sd-install.json` for on-disk drift detection.
- **Dashboard Audit UI (`dashboard/src/components/settings/SecuritySystemPane.tsx`, `dashboard/src/components/SkillsTab.tsx`, `dashboard/src/styles/panels.css`, `tests/test_security_audit.py`, `tests/test_ui_e2e.py`):**
  - Added the `Supply-Chain & CVE Audit` panel in `Settings → Security & System` and risk badges on flagged skills in `Skills Library`.

## [0.51.0] - 2026-12-16

### Auto-`mmproj` Vision Pairing, Sticky Icon Rail & Return-to-Top
- **Automatic Companion `mmproj` Download & Pairing (`backend/router/models_api.py`, `backend/agent/downloads.py`, `backend/agent/model_files.py`, `backend/agent/main.py`, `dashboard/src/components/models/HfCatalogPane.tsx`, `dashboard/src/components/ModelsTab.tsx`):**
  - HF GGUF file listings now detect and attach the best companion `mmproj*.gguf` from the same repo (preferring stem token match + `BF16` -> `F16` -> `Q8_0` -> `F32`) and surface `+ mmproj (X.XX GB)` inline.
  - `POST /api/models/pull` auto-populates `mmproj_filename` when omitted, and `run_hf_download()` stores vision GGUFs + companion `mmproj` inside a dedicated per-model subdirectory (`<storage>/<model-stem>/`) so `llama-server --models-dir` natively auto-pairs them without filename collisions or false `vision` tags on flat text models.
  - `scan_local_ggufs()`, `_dir_mtime_sig()`, and `_delete_single_model_file()` support 1-level managed subdirectories and cleanly remove companion `mmproj*.gguf` + empty subdirectories on delete.
- **Sticky Locked Icon Rail & Return-to-Top (`dashboard/src/styles/base.css`, `dashboard/src/components/ScrollToTopButton.tsx`, `dashboard/src/App.tsx`, `tests/test_ui_e2e.py`):**
  - Locked `.nav-rail` (all tab icons + `Lock` and `Settings`) to the viewport with `position: sticky` across all tabs.
  - Added `<ScrollToTopButton>` on all scrollable pages (`Overview`, `Models & Aliases`, `MCP Servers`, `Skills Library`, `Media Studio`) when scrolled past `360px`.

## [0.50.0] - 2026-12-16

### Slim Left Icon Rail, Unboxed `Node Models`, Quiet Chat Chrome & Humanized Errors
- **Slim Left Icon Rail (`dashboard/src/App.tsx`, `dashboard/src/styles/base.css`, `tests/test_ui_e2e.py`):** Moved primary navigation from the horizontal top bar into a `52px` vertical icon rail separating daily workspaces (`Agent Chat`, `Media Studio`) from cluster management (`Overview`, `Models & Aliases`, `MCP Servers`, `Skills Library`) with `Lock` and `Settings` anchored at the bottom.
- **Unboxed `Node Models` & Parsed Model Titles (`dashboard/src/components/ModelsTab.tsx`, `dashboard/src/utils/paths.ts`, `dashboard/src/styles/panels.css`):** Added `parseModelDisplayMeta()` for clean model titles and quant suffixes, collapsed `Node Models` to 5 default columns (`Node | Model | Size | Status | Action`) hiding `Location` until `Manage` is toggled, moved engine/capabilities into a quiet borderless subline, and replaced boxed status pills with dot+text indicators.
- **Agent Chat Chrome Reduction (`dashboard/src/components/chat/ChatToolbar.tsx`, `dashboard/src/components/chat/ChatComposer.tsx`, `dashboard/src/styles/chat.css`):** Collapsed `Single | Split | Tile` and `Compare` into a single `Layout` popover with active indicators, unboxed toolbar capability tags, and converted idle composer chips to borderless ghost controls.
- **Humanized Error Banner (`dashboard/src/components/ErrorBanner.tsx`, `dashboard/src/App.tsx`, `dashboard/src/styles/base.css`):** Added `humanizeErrorMessage()` and `<ErrorBanner>` translating raw upstream JSON errors (`mmproj`, OOM/VRAM, connection, auth) into plain-English summaries with actionable hints, collapsible raw `Details`, and a dismiss button.

## [0.49.0] - 2026-12-16

### Aliases UI Redesign & Anti-Badge-Soup Hierarchy
- **2-Column Default + Manage Cogwheel (`dashboard/src/components/ModelsTab.tsx`, `dashboard/src/styles/panels.css`, `tests/test_ui_e2e.py`):** Collapsed the `Aliases` table to `Alias | Routing Targets` by default, moving `Edit`, `Reset`, and `Delete` actions behind a header `Manage` / `Done` cogwheel toggle matching `Node Models`.
- **Clean Typographic Hierarchy & Native Popover Scoring (`dashboard/src/components/ModelsTab.tsx`, `dashboard/src/App.tsx`, `dashboard/src/styles/panels.css`):** Replaced stacked boxed badges in the `Alias` and `Routing Targets` columns with unboxed bold alias names, deduplicated muted task kinds, subtle `Auto` dot / `Manual` indicators, unboxed monospace model names, and a native HTML `popover="auto"` breakdown for auto-alias scores and selection reasons.

## [0.48.3] - 2026-12-15

### Vision Preflight Guard & Accurate `auto` Vision Badge
- **Fail-Fast Vision Check in `auto` Chat (`backend/router/chat_stream_runner.py`, `tests/test_auto_aliases.py`):** When `auto` is given an image and the resolved target model lacks `"vision"` capability (e.g. a stale/manual `vision` alias or text-only GGUF without `mmproj`), Splitch now returns a clear actionable error instead of forwarding to `llama-server` for an opaque HTTP 500.
- **Accurate `auto` Vision Badge (`dashboard/src/components/ChatTab.tsx`):** Only displays the `vision` badge on `auto` when the `vision` alias's primary or fallback model actually reports `"vision"` capability.

## [0.48.2] - 2026-12-15

### Post-Stop GPU Cooldown Grace Window
- **Prevent False GPU Cooldown After Stopping Heavy Prompts (`backend/router/policy.py`, `tests/test_policy.py`):** Increased `SPLITCH_POST_WORK_GRACE_S` from `10.0s` to `35.0s` so lingering `llama-server` GPU utilization after stopping a chat does not falsely trigger `gaming_yield` and a 60s `gpu_cooldown`, while real non-LLM VRAM spikes (`non_llm_vram_mb >= threshold`) still yield immediately.

## [0.48.1] - 2026-12-15

### Vision Modality Accuracy, Reclaimable LLM VRAM Routing & Clean Chat Shard Labels
- **Accurate Vision Capability Detection (`backend/shared/model_capabilities.py`, `backend/agent/model_files.py`, `backend/agent/telemetry_poller.py`):** Respected `llama-server`'s `architecture.input_modalities` and on-disk `mmproj` presence so standalone text-only `.gguf` models (e.g., `Qwen3.8` without `mmproj`) no longer receive false `"vision"` tags or fail image requests after `auto` routing.
- **Reclaimable Idle LLM VRAM in Auto-Routing (`backend/router/policy.py`):** Counted idle LLM process VRAM (`gpu_processes` where `is_llm=True`) as reclaimable when no other active slot holds that model, allowing `auto` chat routing to swap away from a loaded large model instead of rejecting the node with `vram_low`.
- **Clean Chat Dropdown Shard Labels (`dashboard/src/utils/paths.ts`, `dashboard/src/components/ChatTab.tsx`):** Stripped `-00001-of-0000N` shard suffixes from Chat model dropdown labels via `formatModelDisplayName()` and filtered non-first shards on the client as defense-in-depth.

## [0.48.0] - 2026-12-15

### Accurate Xet Progress, Strata Update Recovery, Rebalanced Auto-Aliases & Split-Model Shard UI
- **Xet Download Counting & Smooth Progress (`backend/agent/downloads.py`, `backend/agent/main.py`, `backend/router/models_api.py`, `DownloadsDock.tsx`, `ModelsTab.tsx`, `panels.css`):** Ignored `reconstructing file` and non-byte `tqdm` bars in `make_job_tqdm()` to eliminate ~2× overcounting on Xet downloads; replaced bursty speed sampling with a 3s sliding-window `DownloadSpeedTracker`; added lightweight `GET /api/models/downloads` (`600ms` active-download polling) and GPU-composited `scaleX` `role="progressbar"` with `tabular-nums`.
- **Strata CLI Extraction Fix & Update Indicator (`backend/shared/archive.py`, `backend/shared/strata_manager.py`, `backend/agent/strata_routes.py`, `backend/shared/models/strata.py`, `StrataPane.tsx`):** Gated case-insensitive archive member collision checks to case-insensitive OSes (`win32`, `darwin`) so Linux `terminfo` entries in Strata releases extract cleanly while exact duplicates remain blocked everywhere; added cached `get_latest_strata_version()` and surfaced `Update available` / `Up to date` pills and job errors in `StrataPane`.
- **Rebalanced Auto-Aliases & Telemetry Normalization (`backend/router/auto_aliases.py`, `backend/agent/telemetry_poller.py`, `backend/agent/main.py`):** Reduced `loaded_bonus` on quality roles (`heavy`, `coder`, `reasoning`, `vision`) to `4.0`, penalized `<= 5B` models on `heavy` (`-15.0`), and added explicit VRAM/unified-memory fit scoring (`+14.0` / `-22.0`); filtered non-first GGUF shards and normalized `"failed"` status to `"unloaded"` in `_normalize_models()`; enriched polled `LoadedModel` metadata from `ModelInventoryCache`.
- **Split-Model Shard Breakdown, Clear Results & Stuck-Loading Recovery (`backend/shared/models/telemetry.py`, `backend/agent/model_files.py`, `backend/router/models_api.py`, `ModelsTab.tsx`, `HfCatalogPane.tsx`, `types.ts`):** Added `ModelShardInfo` (`shards`) with per-shard filenames and sizes, an expandable `.shard-list` disclosure in Node Models and Hugging Face results, a `Clear results` button in Hugging Face search, a manual-alias preservation notice on `Recompute Auto`, and an actionable `Cancel` (`unload`) button when an engine reports `status: loading`.

## [0.47.0] - 2026-12-13

### Instant Model Inventory, Zero-Overflow Aliases UI, Design System Guardrails & WebSocket Header Auth
- **Instant Cached Model Inventory (`backend/agent/model_files.py`, `backend/agent/main.py`, `backend/router/models_api.py`, `ModelsTab.tsx`):** Extracted local GGUF/MLX scanning into `backend/agent/model_files.py`, added a single-flight `ModelInventoryCache` (30s TTL + O(1) directory `mtime` fingerprinting + startup warming + `?refresh=1` bypass), replaced deep `rglob("*")` sizing with shallow `os.scandir()`, and added an in-flight request guard with 15s idle polling in `ModelsTab` so Node Models load instantaneously instead of stalling under overlapping scans.
- **Zero-Overflow Aliases & Model Tables (`ModelsTab.tsx`, `App.tsx`, `panels.css`, `paths.ts`):** Consolidated `Aliases` into a 3-column fixed-layout table (`Alias | Routing Targets | Actions`) stacking Primary + `↳` Fallback targets, added `truncateMiddle()` to preserve both model family prefix and quantization suffix without horizontal scrolling, and unified the Overview `Logical Model Aliases` table to match.
- **Structural UI/UX Consistency Gate (`dashboard/DESIGN_SYSTEM.md`, `AGENTS.md`, `scripts/preflight.sh`, `tests/test_ui_e2e.py`):** Documented the dashboard design contract, added a preflight gate banning raw `#rrggbb` hex colors in dashboard components, and added a Headless Chromium E2E assertion verifying zero horizontal overflow on the Aliases table.
- **WebSocket Header Auth & SPA Fallback Guard (`backend/router/app.py`, `tests/test_auth_matrix.py`, `docs/wiki/Security-and-Troubleshooting.md`):** Accepted `Authorization: Bearer` and `X-API-Key` headers on `/ws/status` and `/ws/swarm/{run_id}` alongside session cookies, documented the `?token=` reverse-proxy log tradeoff, and added a regression test ensuring unknown `/api/*` and `/v1/*` paths never fall through to the SPA HTML.

## [0.46.2] - 2026-12-13

### OpenAPI/Docs Auth Gating, Live Route Sweep & WebSocket Auth Matrix
- **Gate OpenAPI & Docs When Auth Enabled (`backend/router/app.py`):** Protected `/openapi.json`, `/docs`, `/docs/oauth2-redirect`, and `/redoc` behind router auth when an API key is configured.
- **Unauthenticated Route Sweep & WebSocket Auth Matrix (`tests/test_auth_matrix.py`):** Replaced prefix-only route classification with a live unauthenticated HTTP sweep across every mounted `Route`, added `/openapi.json`/`/docs`/`/redoc` to the auth matrix, and added WebSocket auth/Origin close-code `1008` tests for `/ws/status` and `/ws/swarm/{run_id}`.
- **Cleanup (`backend/router/swarm.py`):** Moved `logger` initialization below all imports.

## [0.46.1] - 2026-12-13

### Security Hardening, Auth Modularity & Docs Hygiene
- **GGUF Nested-Array Recursion Cap (`backend/shared/model_metadata.py`, `tests/test_model_metadata.py`):** Capped `_skip_gguf_array()` recursion at `_MAX_ARRAY_DEPTH = 4` so hostile GGUF files cannot trigger `RecursionError`.
- **Auth Module Extraction & Route-Class Security Matrix (`backend/router/auth.py`, `backend/router/app.py`, `tests/test_auth_matrix.py`):** Extracted session/API-key/CSRF helpers into `backend/router/auth.py` and added a table-driven route-class × auth-method matrix test verifying every mounted route is classified and enforced.
- **Exception Logging & Docs Hygiene (`backend/router/swarm.py`, `README.md`, `CHANGELOG.md`, `docs/CHANGELOG-ARCHIVE.md`):** Logged WebSocket frame send failures in `SwarmManager._send_ws_frame()`, clearly labeled `v0.38.0` benchmarks as historical baseline in `README.md`, and archived pre-`v0.40.0` changelog entries into `docs/CHANGELOG-ARCHIVE.md`.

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

---

> Earlier releases (`v0.1.0` – `v0.39.2`) are archived in [docs/CHANGELOG-ARCHIVE.md](docs/CHANGELOG-ARCHIVE.md).
