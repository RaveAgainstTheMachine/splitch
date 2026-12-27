# Agent Chat Guide

Splitch includes a full-featured, local-first **Agent Chat** workspace backed by SQLite WAL — built specifically for the realities of local models (`8k–32k` context windows, multi-node routing, workspace tools, and fast iteration).

![Splitch Agent Chat with Inline Sandboxed Preview](../assets/screenshots/chat-preview.png)

---

## 1. Pre-Prompt Configuration & Toolbar

Every control in the chat toolbar is immediately clickable **before** sending your first prompt (draft settings automatically persist when the thread is created):

- **Model:** Choose `auto`, any logical alias (`heavy`, `fast`), or a pinned `<node>/<model>`.
- **Tools Node:** Select which tools-enabled compute node executes workspace tools (`Auto` selects the first online tools-enabled node).
- **Workspace Subpath + Browse:** Scope agent filesystem & shell commands to a specific subfolder inside the node's `SPLITCH_WORKSPACE_ROOT`. Click **Browse** to navigate directories visually without typing paths manually.
- **Tools:** Enable native tool calling (`list_dir`, `read_file`, `grep_search`, `write_file`, `run_command`).
- **Auto-Approve & Tiered Approval Policies:** When **Auto-Approve** is OFF (default), mutating tools pause according to **Settings → Agent & Chat → Approval Policy** (`ask`, `auto_edits`, `turbo_safe` with `shell_allowlist`, or `full_auto`). Commands matching `shell_denylist` (e.g. `rm -rf`, `sudo`, `git push`) **always** force an interactive **Allow / Deny** prompt.
- **Sampling & Reasoning Popover:** Click **Sampling** in the composer bar to apply 1-click presets (**Coding**, **Balanced**, **Creative**, **Reasoning**) or tune `temperature`, `top_p`, `top_k`, `min_p`, `repeat_penalty`, `max_tokens`, `seed`, `stop`, `reasoning_effort`, and `enable_thinking`.
- **Context (Sliders icon):** Configure a per-chat **System Prompt** (or apply a saved **Prompt Persona**), inspect/edit the project's **`AGENTS.md`**, and assign **Skills** & **MCP Servers** across 3 scopes:
  - **This Chat** — active only in the current conversation.
  - **Project (`<workspace_subpath>`)** — automatically active in every conversation using that project workspace folder.
  - **Global (All Chats)** — automatically active across all conversations in Splitch.
  - Displays `local` vs `ext` privacy badges on every MCP server, shows an **Ext MCP** warning pill in the bottom bar whenever an external/remote MCP is active, and pauses external MCP tool calls for **Allow / Deny** confirmation.
- **Rules & Runtime Guardrails Proof (`Rules (N)`):** Automatically discovers and injects workspace `AGENTS.md` and `.splitch/rules.md` alongside Global User Rules and the session System Prompt. Click **`Rules (N)`** in the chat toolbar (`GET /api/chat/rules/audit`) to inspect loaded prompt sources (token counts, short SHA-256 hashes) and live runtime guardrails (`Workspace Sandbox`, `Plan Mode Read-Only`, `HITL Approvals`, `Shell Guard`, `Post-Edit Verification`), with persisted per-turn audit badges on assistant replies.
- **Export (`.md`):** Download the entire conversation (including reasoning and tool calls) as a clean Markdown file.
- **Resizable 3-Column Layout:** Drag either the left sidebar splitter (`180px`–`520px`, persisted in `localStorage`) or the right inspector splitter (`double-click` to reset, `ArrowLeft`/`ArrowRight` keyboard support).
- **Local Media Generation Tool (`generate_image` / `generate_video`):** When a media engine (`sd-server`, `ComfyUI`, or `Jeveration`) is healthy, Agent Chat can generate images inline — including single-pass `512×512` `engine="jeveration"` with `jeveration_task` (`t2i`, `hed`, `depth`, `colorize`, `anime`, `ghibli`, `watercolor`, `dense`).

---

## 2. Bottom Composer Bar: Web Search, Context Ring & Compaction

Right beneath the composer sit the live session controls:

### Web Search Toggle
Toggle **Web Search** to expose `web_search` and `web_fetch` tools to the model. Splitch selects the highest-priority configured backend automatically:
1. `SPLITCH_SEARXNG_URL` (self-hosted SearXNG JSON API — private & unlimited)
2. `BRAVE_API_KEY` (Brave Search API)
3. `TAVILY_API_KEY` (Tavily Search API)
4. Zero-key open fallback (DuckDuckGo Instant Answer + Wikipedia API + Hacker News Algolia)

> Every `web_fetch` call enforces an SSRF guard rejecting `localhost`, RFC1918 private LAN IPs, link-local metadata endpoints (`169.254.169.254`), and non-HTTP schemes.

### Context Progress Ring
Displays real-time active token utilization against the active node's `n_ctx` context window (seeded from real upstream `stream_options: {"include_usage": true}` counts plus live composer token delta):
- **Green (< 65%)**, **Amber (65–84%)**, **Red (>= 85%)**.

### Non-Destructive Auto-Compact & Manual Compact
Local models typically run 8k–32k `n_ctx`; multi-round tool calls fill context rapidly. Splitch solves this **without deleting your chat history**:
- **Auto-Compact (ON by default):** When active context crosses **80%**, Splitch automatically summarizes older turns before sending (preferring your `fast` alias if configured), emits live `compacting` / `compacted` SSE indicators, and visibly drops the Context Ring.
- **Manual Compact:** Click **Compact** beside the Context Ring anytime to condense older turns on demand.
- **100% Non-Destructive:** All original messages stay preserved in SQLite and remain visible above a collapsible **Compacted context** summary divider. Click **Clear Summary** to revert to full-history sending anytime. Branching/trimming a message before the compaction watermark automatically invalidates stale summaries.

---

## 3. Contextual Right Split Artifact Pane ("Run in Place")

Whenever the model outputs a runnable **`html`**, **`htm`**, or **`svg`** fenced code block — or writes an `.html` / `.svg` file via `write_file` — Splitch renders a clickable inline artifact chip (`gpu-telemetry-card.html • Click to inspect`), and any fenced code block includes a **Split Pane** button:

- **Contextual 3rd-Column Split Inspector:** Clicking an artifact chip opens the right-hand **Artifact Split Pane** (`Preview | Code | Console (N)`) with a draggable vertical resize splitter (automatically collapsing the left conversation sidebar on viewports `< 1380px`).
- **Preview / Code / Console Tabs:** Run interactive HTML/CSS/JS/SVG inside an isolated `<iframe sandbox="allow-scripts">`, inspect raw source code, or monitor captured `console.log`/`warn`/`error` output and runtime exceptions.
- **Reload, Copy & Expand:** Reset sandbox state, copy source code, or expand the preview into a fullscreen native `<dialog>` modal.

> **Security:** Preview iframes never receive `allow-same-origin`, enforce `connect-src 'none'` via CSP (no access to Splitch's API or local network), send `referrerPolicy="no-referrer"`, disable focus-stealing (`focus-without-user-activation 'none'`), and validate `postMessage` frames via opaque origin pinning (`Origin.from(event)` / `event.source`).

---

## 4. Workspace File Tree & Git Review Explorer

Switch the left sidebar between **Chats**, **Files**, and **Changes (N)** to inspect and manage the active `--enable-tools` node's workspace without leaving Splitch:

- **Lazy File Tree (`Files`):** Expands folders on demand (skipping `node_modules`, `.venv`, `.git`, `dist`, `__pycache__`), shows inline Git status badges (`M`, `A`, `D`, `U`), and provides a 1-click **`@`** button on every file to attach `@relative/path` to the composer.
- **Read-Only File & Diff Viewer (Right Split Pane):** Clicking any file in **Files** opens a line-numbered, syntax-aware viewer with **Copy** and **Attach `@path`**. Clicking any file in **Changes** opens a colorized unified diff viewer with a **Staged / Working Tree** toggle.
- **Safe Local Git Actions (`Changes`):** View current branch + ahead/behind counts, **Stage / Unstage** individual or all files, **Discard** uncommitted changes (with confirmation), **Commit**, and click **Generate** to draft a Conventional Commit message from your diff using the router's active/fast model. (`git push` and `reset --hard` are intentionally excluded.)
- **Auto-Refresh:** Git status automatically refreshes after every completed agent turn.

### Harness Resilience: Multi-Pass Edits, Undo Turn & Walkthroughs
Splitch hardens Agent Chat specifically for local models:
- **Resilient Multi-Pass `edit_file`:** Matches exact text first, then falls back to trailing-whitespace/CRLF-tolerant (`rstrip`, preserving original EOL) and indentation-flexible (`indent_flex`) matching, with optional `start_line`/`end_line` and `replace_all`. On miss, returns up to 10 numbered nearest lines so local models self-correct in one round.
- **Deterministic Tool-Arg JSON Repair:** Repairs markdown fences, trailing commas, raw control characters, truncated closing delimiters, and Python-style single-quoted dicts before failing closed with property hints.
- **Parallel Read-Only Fan-Out & Output Decay:** Runs concurrent read-only tool batches (`read_file`, `list_dir`, `grep_search`) while preserving sequential barriers for mutating/approval-gated tools, and compacts verbose tool outputs from older rounds once in-flight tool text exceeds 24,000 chars (archiving raw text cleanly).
- **Per-Turn Ephemeral Git Checkpoints & 1-Click Undo Turn:** Before mutating turns in a git repo, Splitch creates an ephemeral `git stash create` checkpoint (without modifying your stash list). Click **Undo Turn** on any assistant reply to restore changed files non-destructively (saves a safety backup stash; refuses moved `HEAD` unless forced).
- **Post-Task Walkthroughs:** When all checklist steps finish after file edits, Splitch recommends a `walkthrough` artifact and appends a deterministic verification receipt footer.

---

## 5. Scheduled, Timed & Repeating Tasks (`Schedules` Tab)

Open the **Schedules** tab (`/api/schedules/*`) to run recurring or delayed prompts automatically without leaving your terminal open:
- **Zero-Dependency Triggers:** Supports `once` (ISO-8601 timestamp), `interval` (`60s`–`365d`), and DST-safe 5-field `cron` expressions evaluated with Python's stdlib `ZoneInfo`.
- **Gaming-Mode & Idle-GPU Aware:** Enable **Yield during Gaming Mode** and **Idle GPU Only** so unattended runs defer cleanly while you play games or run interactive inference.
- **Fail-Closed Read-Only Execution:** Unattended scheduled runs always execute in `read_only` (`plan`) mode with `auto_approve=False` and zero mutating tool approvals. Every run writes to a clickable Agent Chat transcript with optional desktop notifications and run history.

---

## 6. Organizing Chats: Pinning, Multi-Select Bulk Delete & Trash Bin

- **Pin to Top:** Click the **Pin** icon on any conversation in the sidebar to keep important threads anchored at the top. Unpinning preserves the original `updated_at` timestamp so the thread returns smoothly to its exact chronological slot.
- **Multi-Select Bulk Actions:** Click **Select** next to **New Chat** (press `Esc` or **Done** to exit):
  - Check individual threads, toggle **All** (tri-state checkbox respects active search filter), or **`Shift+Click`** to select a contiguous range in one click.
  - In **Chats:** Click **Delete (N)** to confirm and move all selected threads to Trash.
  - In **Trash:** Click **Restore (N)** or **Erase (N)** (permanent delete with confirmation).
- **Recoverable Trash Bin:** Single and bulk deletes are soft-deletes. Switch to the **Trash** tab in the sidebar to recover any deleted chat, permanently erase individual/selected chats, or **Empty Trash**.
- **Scroll-to-Bottom & Latest Pill:** Opening any conversation jumps straight to the newest message while respecting manual upward scrolling — a floating **↓ Latest** pill appears whenever you scroll up.
- **Edit / Branch & Regenerate:** Hover or click **Edit** on any prior user turn to revise and re-run from that point, or **Regenerate** on an assistant turn.

---

## 7. Appearance & Theme Customization

![Splitch Appearance and Theme Customizer](../assets/screenshots/appearance.png)

Click the **Palette** icon in the top-right header bar to customize Splitch's appearance (persisted in `localStorage` with zero flash-of-unstyled-content on reload):
- **Color Mode:** System, Dark, or Light.
- **Accent Color:** 6 curated presets (Violet, Cyan, Emerald, Amber, Rose, Cobalt) or any custom color via the native color picker.
- **Dark Surface Palette:** Midnight, OLED Black, Nordic Slate, or Warm Graphite.

---

Next: **[Models, MCP & Skills →](Models-MCP-and-Skills.md)**
