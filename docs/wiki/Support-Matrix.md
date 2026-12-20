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
| **Linux (x86_64)** | AMD (ROCm) | untested | untested | n/a | untested | untested | **GPU detection** (`rocm-smi` / sysfs) implemented; full ROCm inference build not yet hand-tested. |
| **Linux (x86_64)** | Intel / CPU | CI-tested | untested | n/a | untested | untested | Core router & CPU fallback tested in CI. |
| **macOS (arm64)** | Apple Silicon (Metal) | hand-tested | untested | hand-tested | untested | untested | Unified memory telemetry (`unified` role) verified on M-series Mac. |
| **Windows 11 (x64)** | NVIDIA (CUDA) | untested | untested | n/a | untested | untested | Installer (`install.ps1` + Inno Setup `.exe`) & pytest CI-tested; live CUDA inference pending hand-test. |
| **Windows 11 (x64)** | Intel / CPU | CI-tested | untested | n/a | untested | untested | Zero-prereq installer (`winget` VC++ / Git + SHA-256 `uv` & `Node.js`) CI-tested. |

> **Python CI Matrix:** Linux (`3.11`, `3.12`, `3.13`), macOS (`3.12`), Windows (`3.12`), plus Headless Chromium E2E UI suite.

---

## Feature Maturity Table

| Feature | Maturity | Notes |
| :--- | :---: | :--- |
| **OpenAI & Anthropic Compatible Gateway** (`/v1/*`) | Core | Streaming SSE, tool calls, JSON mode, API key auth, CSRF guard. |
| **Multi-Node Routing & Gaming-Mode Auto-Yield** | Core | Hysteresis, circuit breaker, empirical VRAM/load scoring, failover. |
| **Native HTTPS & Key Management** | Core | Self-signed SAN ECDSA cert by default, key/cert rotation API & UI. |
| **Standalone → Worker Switch (`splitch join`)** | Beta | Fail-fast registration, Ed25519 key pinning, safe DB archival. |
| **Tiered KV-Prefix Paging** (`/api/kv/nodes/*`) | Beta | Supported for `llama-server` slot 0 (`--slot-save-path`). |
| **Agent Chat IDE, Artifacts & Memory** | Beta | SQLite WAL + FTS5 hybrid memory, workspace sandboxing, taint tracking. |
| **Media Studio (`sd.cpp` / ComfyUI / Jeveration)** | Beta | Optional sidecar runtime management. |
| **Multi-Agent Swarm** | Experimental | Startup recovery, stale lock eviction, and fault-injection tests added in `v0.59.0`; labeled Experimental in UI. |
