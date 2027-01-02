# AGENTS.md — Splitch Engineering & Agent Harness Guide

This repository contains **Splitch** (`v0.92.2`), a multi-node local AI orchestrator, OpenAI/Anthropic-compatible gateway, 3-column Agent Chat IDE, and Media Studio.

## 1. Mandatory Pre-Flight Harness

Before committing, opening a PR, or deploying code changes, run the workspace pre-flight verification harness:

```bash
./scripts/preflight.sh
```

**Docs-Only Fast Path:** Commits that modify **only** documentation (`README.md`, `AGENTS.md`, `CHANGELOG.md`, `docs/wiki/*.md`) or static assets (`docs/assets/screenshots/*`) may skip `./scripts/bump-version.sh`, full `./scripts/preflight.sh`, and new release tags. Only ensure zero private data leaks and valid internal links before committing and pushing.

**`dev`-First CI Gate & Hold-on-`dev` Policy:** Always push feature/fix commits to `dev` first and wait for all GitHub Actions runners (`Linux`, `Headless Chromium`, `macos-latest`, `windows-latest`) to pass green (`gh run watch --exit-status`). **Never auto-FF-merge `dev` → `main`:** keep work on `dev` by default (test locally from `dev`) and only FF-merge `dev` → `main` + tag `vX.Y.Z` when the user explicitly approves a release (`Reviewed-By:` trailer enforced by `./scripts/check-release-gate.sh main`). Because `ci.yml` triggers push CI on `dev` (not `main`), FF-merging an already-green `dev` commit to `main` avoids duplicate CI runs.

`scripts/preflight.sh` enforces:
1. **Public-Repo Zero-Leak & Strict SemVer 2.0.0 Gate:** Scans all tracked files (`git ls-files`) for personal LAN IPs, private usernames, local mount paths, and secret tokens, asserts strict SemVer parity across `backend/version.py`, `pyproject.toml`, and `dashboard/package.json`, and **enforces SemVer progression** against the latest `vX.Y.Z` git tag (`feat:` → `MINOR` bump, `fix:`/code changes → `PATCH` bump). Use `./scripts/bump-version.sh patch|minor|major` to bump all manifests atomically.
1b. **Docs, Wiki & Example Parity Gate:** Validates `splitch.example.toml` against `SplitchConfig`, asserts `AGENTS.md` and `CHANGELOG.md` match the current `vX.Y.Z` version, and checks all internal Markdown links in `README.md`, `AGENTS.md`, and `docs/wiki/*.md`.
2. **POSIX Installer Syntax:** Validates `sh -n install.sh`, `sh -n scripts/preflight.sh`, and `sh -n scripts/bump-version.sh`.
3. **Anti-Internal-Mock Gate:** Bans `unittest.mock` / internal `backend.*` `monkeypatch` in `tests/`.
4. **Python Static Analysis:** Runs `uv run --no-sync ruff check backend tests`.
5. **Frontend Type, Anti-Pill & Bundle Check:** Bans `999px`/`9999px`/`rounded-full` in `dashboard/src/` and runs `(cd dashboard && npm run build)` (`tsc -b && vite build`).
6. **Automated Test Suite:** Runs `uv run --no-sync pytest -q` across unit, integration, and headless Chromium E2E tests.

## 2. Architecture & Cross-Boundary Schema Invariants

- **Producer -> Router -> Frontend Parity:**
  - Shared Pydantic models live in `backend/shared/models/`.
  - Frontend TypeScript interfaces live in `dashboard/src/types.ts`.
  - Whenever a serialized field is added or modified on a backend response model, update `dashboard/src/types.ts` and verify all 3 layers (`backend/agent` -> `backend/router` -> `dashboard/src`).
- **Non-Blocking Hot Paths:**
  - `splitch-agent` (`backend/agent/main.py`) refreshes hardware/GPU/engine telemetry on a background asyncio loop (`poll_once()`). `/metrics` and `/health` must return cached state immediately without spawning subprocesses on the request thread.
  - SQLite operations in `backend/router/chat_api.py` (`ChatStore`) must execute via `asyncio.to_thread` with WAL mode enabled.
- **Sandboxed Workspace Tools & Post-Edit Verification:**
  - Workspace filesystem tools (`list_dir`, `read_file`, `write_file`, `edit_file`, `grep_search`, `run_command`) in `backend/agent/main.py` are opt-in (`--enable-tools` / `SPLITCH_ENABLE_TOOLS=1`) and strictly confined to `WORKSPACE_ROOT` via `Path.resolve().is_relative_to(...)`.
  - `write_file` and `edit_file` automatically trigger `_run_post_edit_verification()` so syntax/lint diagnostics are returned in the tool result payload for immediate self-correction.
- **Public Repository Hygiene:**
  - Never commit personal LAN IPs, hostnames, usernames, or machine-specific mount paths to tracked files. Keep local cluster overrides in gitignored `splitch.local.toml` and `scripts/deploy-local.sh`.

## 3. Browser Support & UI/UX Consistency Policy

- **Browser Support:** Allow Newly Available web platform features (`<dialog closedby="any">`, Popover API, `<input type="checkbox" switch>`, CSS `light-dark()`, CSS Grid Subgrid, container scroll-state queries) with the progressive-enhancement polyfills bundled in `dashboard/src/main.tsx`.
- **UI/UX Consistency Contract (`dashboard/DESIGN_SYSTEM.md`):** All dashboard components must use CSS tokens (`var(--...)`), follow the zero-pill (`4px–8px`) and `1.75rem`/`2rem` control-height rhythm, use `table-layout: fixed` + `truncateMiddle()` / `.code-truncate` so action buttons never clip or horizontally scroll at `1280px`, and keep layout styles in `dashboard/src/styles/*.css` rather than ad-hoc JSX `style={{ ... }}`.

## 4. Independent Verification, Security Invariants & Anti-Mock Policy

- **Security Invariants:** Read [SECURITY-INVARIANTS.md](docs/SECURITY-INVARIANTS.md) before changing any feature that touches files, secrets, tools, auth, approvals, vault, updater/installer, or outbound requests.
- **Human / Cross-Family Stop (`scripts/check-release-gate.sh` enforced):** Changes to auth, approvals, sandbox, updater, installer, secrets, vault, workspace ACLs, or outbound data wait on `dev` for human or cross-family review (`Reviewed-By:` trailer). Never auto-merge sensitive changes to `main`.
- **Spec-First Independent Verification:** The agent implementing a feature or fix must **not** be the sole author of its acceptance tests. Invoke an independent verifier subagent (`invoke_subagent`) given **only the specification and public signatures/schemas first** to write acceptance tests before seeing the diff; then let the verifier inspect the diff for adversarial edge cases and verify at least one failure-injection check (deliberately break an invariant and confirm the test fails). Record `Verified-By:` in commit/PR metadata.
- **Splitch Is Not an External Boundary:** Tests of router → agent calls must run against the real `backend.agent.main:app` (via `httpx.ASGITransport` or a real loopback `uvicorn` process). Never hand-write a fake of our own routes. Loopback stubs are for external binaries/services only (`llama-server`, Ollama, Hugging Face, external MCP servers).
- **Claims Need Tests:** Every security or reliability claim in `CHANGELOG.md` must name the test file (e.g., `tests/test_vault_security.py`) that enforces it.
- **Mandatory Coverage Contract (No Blind Spots):**
  - **Every New/Modified Route:** Every added or changed HTTP/WebSocket endpoint must have a direct test (never skip lifecycle routes like `/install`, `/pull-weights`, `/start`, or `/stop`).
  - **Background Task Execution:** Any endpoint that spawns `asyncio.create_task(...)` must be awaited/polled in tests until terminal state, asserting zero unhandled task exceptions.
  - **Real Process Lifecycle:** Routes that spawn child processes (`/start`, `/install`) must be tested with real temporary child processes (pipe/log handling, startup timeout, non-zero exit capture) — never bypassed solely by an in-process stub server.
  - **Headless Chromium E2E for UI Changes:** Any new or modified interactive UI workflow in `dashboard/src/components/` must include a headless Chromium state-transition assertion in `tests/test_ui_e2e.py` (not just `tsc && vite build`).
  - **Active Live Smoke Test:** Before reporting a deployed engine/runtime feature complete, execute the real API lifecycle (`start` → `generate`/infer → `stop`) on the target cluster node in addition to 30s multi-cycle health polling.
- **Zero Internal Mocks (`preflight.sh` enforced):**
  - `unittest.mock` (`Mock`, `MagicMock`, `AsyncMock`, `patch`) is forbidden in `tests/`.
  - `monkeypatch.setattr` on internal `backend.*` functions/methods is forbidden in new/modified tests; test against real `TestClient`, loopback HTTP/WebSocket servers, SQLite WAL databases, and headless Chromium E2E (`tests/test_ui_e2e.py`).
  - Only runtime config/auth constants (e.g. `API_KEY`, `WORKSPACE_ROOT`, `STORAGE_PATH`, `AGENT_TOKEN`) and true external network/OS boundaries (`httpx`, `websockets`, `subprocess`, `Path.home`, `sys.platform`) may be stubbed.

## 5. Dogfooding via Local Splitch Delegation

- **Continuous Live Integration Testing:** When a local Splitch cluster is running alongside development, agents should delegate bounded, read-only dev tasks — `summarize-log`, `review-diff`, `check-docs`, `draft-tests`, and `smoke` — through the local Splitch delegation helper/MCP (`splitch-delegate`) to save frontier tokens and exercise live cluster routing continuously.
- **Strict Boundaries:** Never send raw secrets, `.env` files, or Vaultwarden dumps to local delegation; security audits, architecture decisions, and `§4` spec-first independent verification remain strictly on frontier models.
