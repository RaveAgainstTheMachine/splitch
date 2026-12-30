# Support Matrix & Feature Maturity

This document tracks **verified** compatibility across operating systems, GPU vendors, inference engines, and Splitch features.

Status legend:
- **CI-tested**: Automated checks pass on every push across GitHub Actions runners.
- **hand-tested**: Verified interactively on real hardware.
- **untested**: Code path exists or is planned, not yet validated on real hardware.

---

## OS × GPU Vendor × Engine Matrix

| OS | GPU Vendor | `llama.cpp` | `ollama` | `mlx-lm` | `sd.cpp` | `strata` | Notes |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :--- |
| **Linux (x86_64)** | NVIDIA (CUDA) | hand-tested | hand-tested | n/a | hand-tested | hand-tested | Primary cluster node OS; full telemetry & gaming yield. |
| **Linux (x86_64)** | AMD (ROCm / Vulkan) | untested | untested | n/a | untested | untested | **Mixed-GPU DRM/sysfs, `vulkan-radeon`, & `rocm-smi` 10.2 JSON telemetry** hand-tested on Radeon 610M (`gfx1036`) + RTX 4090 (`v0.89.2`); discrete AMD ROCm inference build still untested. |
| **Linux (x86_64)** | Intel / CPU | CI-tested | untested | n/a | untested | untested | Core router & CPU fallback tested in CI. |
| **macOS (arm64)** | Apple Silicon (Metal) | hand-tested | untested | hand-tested | untested | untested | Unified memory telemetry (`unified` role) verified on M-series Mac. |
| **Windows 11 (x64)** | NVIDIA (CUDA) | CI-tested | untested | n/a | untested | untested | Hybrid laptop CUDA detection, `install.ps1` + Inno Setup `.exe`, Win32 AppContainer + NTFS ACLs & pytest CI-tested; live CUDA inference pending hand-test. |
| **Windows 11 (x64)** | Intel (Vulkan iGPU) / CPU | hand-tested | untested | n/a | untested | untested | Hand-tested live on Windows 11 Intel UHD (`v0.77.0`): zero-prereq `install.ps1`, live Win32 PDH GPU telemetry, `splitch up` auto-starting managed `llama-server.exe` (`--fit on`), managed `/engine/runtime-config`, Win32 Job Object clean shutdown, and tray auto-auth. |

> **Python CI Matrix:** Linux (`3.11`, `3.12`, `3.13`), macOS (`3.12`), Windows (`3.12`), plus Headless Chromium E2E UI suite.

---

## Feature Maturity Table

| Feature | Maturity | Notes |
| :--- | :---: | :--- |
| **OpenAI & Anthropic Compatible Gateway** (`/v1/*`) | Core | Streaming SSE, tool calls, JSON mode, API key auth, CSRF guard. |
| **Multi-Node Routing & Gaming-Mode Auto-Yield** | Core | Hysteresis, circuit breaker, empirical VRAM/load scoring, failover. |
| **Native HTTPS & Key Management** | Core | Self-signed SAN ECDSA cert by default, key/cert rotation API & UI. |
| **Standalone → Worker Switch (`splitch join`)** | Beta | Fail-fast registration, Ed25519 key pinning, safe DB archival. |
| **Tiered KV-Prefix Paging, KV-Aware Routing & Migration** (`/api/kv/*`) | Core / Beta | Slot-0 save/restore (`--slot-save-path`), shared `pfx_*` snapshots, and cross-node failover migration. |
| **Universal Engine Backend Switcher** | Core | Auto-detects hardware-vs-installed backend mismatches (`cpu` on `vulkan`/`cuda`/`rocm`/`metal`), auto-upgrades via `doctor --fix` / `update`, and provides 1-click UI switching (`POST /api/system/engine/install`). |
| **Harness Resilience (Edit, Undo Turn, Walkthroughs)** | Core | Multi-pass `edit_file`, tool-arg JSON repair, parallel read fan-out, rolling output decay, non-destructive Git checkpoints + 1-click Undo Turn, and post-task Walkthroughs. |
| **Agent Chat IDE, Artifacts & Memory** | Beta | SQLite WAL + FTS5 hybrid memory, workspace sandboxing (`bwrap` / Seatbelt / Win32 AppContainer), taint tracking. |
| **Scheduled & Repeating Tasks** (`/api/schedules/*`) | Beta | Zero-dependency `once` / `interval` / 5-field `cron` runner (`ZoneInfo`), Gaming-Mode & idle-GPU deferral, fail-closed `read_only` execution into clickable Agent Chat transcripts. |
| **Media Studio (`sd.cpp` / ComfyUI / Jeveration)** | Beta | Optional sidecar runtime management. |
| **Markdown Knowledge Vault, Vision Relay & HITL Capture** | Experimental (Opt-In) | Strictly opt-in (`SPLITCH_VAULT_PATH`, explicit capture consent, tainted context injection). |
| **Multi-Agent Swarm** | Experimental | Startup recovery, stale lock eviction, and fault-injection tests added in `v0.59.0`; labeled Experimental in UI. |
