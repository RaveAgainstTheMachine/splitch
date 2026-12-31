# Splitch Roadmap

Splitch is in **Public Beta (`v0.90.0`)** with **`v0.91.0`** in active development on `dev`.

This roadmap is organized by **milestone and maturity — not calendar dates**. Items under **Planned / Exploring** represent where we are taking local-first multi-node AI; priorities shift based on community hardware reports and real-world usage.

---

## Shipped — `v0.90.0` Public Beta

- **Hardware-Aware Multi-Node Routing & Gaming-Mode Auto-Yield:** Live VRAM/RAM telemetry across Linux, macOS (Apple Silicon), and Windows 11 (`hand-tested` CUDA), early-yield before PCIe spill, automatic failover, and explainable routing traces.
- **KV & Context Lifecycle:** NVMe KV-prefix paging (`13×–81×` resume), KV-aware routing, shared static prefix snapshots, conversation branching as KV fork, KV-aware compaction, and cross-node KV migration on failover.
- **Unified Gateway & Agent IDE:** OpenAI (`/v1/chat/completions`, `/v1/responses`), Anthropic (`/v1/messages`), and Ollama-compatible endpoints; 3-column Agent Chat with OS-enforced sandboxes (`bwrap`, `seatbelt`, Win32 `AppContainer` + Job Object), HITL approvals, Cross-Model Second Opinion, Automatic Vision Relay, Obsidian-compatible Markdown Vault, Media Studio, and Scheduled Tasks.
- **Security by Default:** Pure-Python Cluster Root CA (native HTTPS + signed worker CSRs), Ed25519 request & approval signing, AES-256-GCM secret vault, CSRF guards, single-use WebSocket tickets, and supply-chain CVE/binary audit.

---

## In Progress — `v0.91.0` (on `dev`)

- **Backend Modularization:** Split monolithic `engines.py`, `updater.py`, and `cli.py` into focused packages (`backend/shared/engines/`, `backend/shared/updater/`, `backend/cli_commands/`) with strict release-gate coverage.
- **Scoped Settings Overhaul & Remote Node System Ops:** Grouped 4-section / 11-tab Settings dialog with explicit scope clarity (`Cluster-Wide` vs `Router Host` vs `Node` vs `This Browser`), live health-hysteresis controls, agent-proxied Services & Logs across every cluster node, and a cluster-wide **Node Sandbox & Workspace ACL Posture** audit table.

---

## Next — Game-Changing Local-First Capabilities (`v0.9x` → `v1.0`)

Features uniquely possible when you own a multi-node local cluster instead of renting stateless cloud APIs:

### 1. Next-Gen Local Agent Harness
- **Dead-End Rewind (KV + Git Time-Travel):** When an agent hits consecutive test failures or a loop, rewind *both* the raw KV-cache snapshot and an ephemeral git checkpoint back to pre-attempt state — injecting only a 3-line dead-end tombstone so failed attempts never poison context.
- **Zero-Latency Idle-Node Shadow Reviewer:** While your primary GPU streams or waits on user input, silently run a cold, different-family diff audit against `SECURITY-INVARIANTS.md` / `AGENTS.md` on an idle secondary node (e.g., Mac Mini or second GPU), surfacing warnings only on real findings.
- **Hard-Enforced Spec-First TDD Firewall:** Context + OS Workspace ACL firewall where Model Family A writes failing tests from the spec alone, Model Family B gets read-only ACL on `tests/` to make them pass, and the harness proves tests actually fail on a temporary revert.
- **KV-Forked Speculative Execution & Intra-Turn Tiering:** Fork a warm KV prefix into two isolated `git worktree` attempts (or two model families), run sandboxed verification on both, and keep the passing diff; tier `fast` scouting → `coder`/`heavy` edits → cross-family review within one turn.
- **Compiled Zero-Token Reflexes:** Promote recurring user corrections or failure traces into deterministic checks (`.splitch/reflexes.toml`) that run mechanically on post-edit verification at **0 context tokens** until violated.
- **Logprob-Entropy Mid-Turn Escalation:** Monitor per-token logprobs on a fast 9B model and seamlessly escalate mid-turn to a heavy 27B–70B model with collected tool outputs when uncertainty spikes.
- **Proof-Carrying Diffs & Harness Resilience:** Non-LLM-authored harness receipts proving read-before-edit coverage and post-final-edit test exit codes (auto-marked `stale` on subsequent edits), multi-pass fuzzy `edit_file`, parallel read-only tool fan-out, and Tree-sitter AST navigation.

### 2. Audio Studio & Creative / DAW **Studio Mode**
- **Local Audio Studio:** OpenAI-compatible `/v1/audio/transcriptions` (`whisper.cpp`) and `/v1/audio/speech` (`Kokoro` / `Piper` offloaded to CPU or secondary node), plus optional ComfyUI Music/SFX generation, `Demucs` stem separation, and `DeepFilterNet` denoise.
- **Studio Mode (Generalizing Gaming Mode):** Automatically yield GPU/CPU inference whenever an active DAW, ASIO/CoreAudio session, DaVinci Resolve, or Blender render is detected — zero audio xruns and zero dropped frames.
- **Creative App MCP Bridges:** Opt-in loopback-only MCP bridges and Skills for Ableton Live, REAPER, Bitwig, Blender, DaVinci Resolve, and OBS.

### 3. **Splitch Pocket** (Mobile Companion PWA), Local Voice & IoT
- **Mobile Companion (`/m` PWA):** Clean mobile UI for away-from-desk HITL tool approvals, live task/swarm progress monitoring, cluster health, and push notifications (`Web Push` / `ntfy`).
- **Push-to-Talk Local Voice:** End-to-end local voice chat and Home Assistant Assist integration powered by Splitch's STT/TTS endpoints.
- **Embeddable Widgets & IoT / MQTT:** Clickjacking-safe read-only `/embed/*` widgets (`allowed_frame_ancestors` + scoped tokens), sub-1 KB `GET /api/iot/summary` for ESP32 / e-ink displays, and opt-in MQTT discovery.

### 4. Desktop Identity & Ambient UX
- **Two-Way OS Accent Sync & Palette Export:** Read desktop accent color on fresh install and export active Splitch theme tokens (JSON/CSS) for terminals, bars, and editors.
- **State-Tied Subtle Theme Shifts & Optional Ambient Lava Lamp:** Quiet visual cues on GPU yield or node offline, plus an opt-in GPU-composited ambient shader background.

---

## `v1.0.0` Milestone — "Trustworthy, Provable, Boring to Upgrade"

Before tagging `v1.0.0`, Splitch will meet a strict stability bar:
- **Stable Versioned Contracts:** Config file, HTTP/WebSocket API, SQLite schema, and on-disk KV format versioned with documented migrations.
- **Broad Hardware Validation:** Expand `hand-tested` coverage in the [Support Matrix](docs/wiki/Support-Matrix.md) across AMD ROCm (Linux & Windows), Intel Arc SYCL, and mixed-vendor rigs.
- **Boring Operations:** Zero-drama updates, clean automatic rollbacks, signed installers/checksums, and clear `splitch doctor` remediation for every failure mode.
- **Honest Maturity Labels:** Every feature clearly marked Core vs Experimental, with automatic behaviors independently switchable.

---

## Post-1.0 — Teams & Self-Hosted Enterprise (Exploring)

- Multi-user accounts and per-user ownership (building on the existing `owner` schema column).
- OIDC SSO (SAML / SCIM later) and role-based access control (RBAC) across models, tools, and approval policies.
- Append-only audit logs, per-user/team GPU quotas, and HA multi-router state.

---

## Explicit Non-Goals (For Now)

- **No managed cloud SaaS control plane** — Splitch stays local-first and self-hosted with zero telemetry.
- **No proprietary model lock-in** — bring any GGUF, MLX, or local engine you want.

---

## How You Can Help

- **Hardware testers wanted:** Have an **AMD ROCm**, **Intel Arc (SYCL)**, or **Windows 11 AMD** machine? Run `splitch doctor` + `splitch up` and share results against the [Support Matrix](docs/wiki/Support-Matrix.md).
- **Vote & propose:** Join [GitHub Discussions](https://github.com/RaveAgainstTheMachine/splitch/discussions) or open an issue to shape which `v0.9x` capabilities land first.
