# API Reference

All Router endpoints are served by `splitch-router` (default `:8080`). When `SPLITCH_API_KEY` is configured, include `Authorization: Bearer <key>` (or `X-API-Key: <key>`) on `/v1/*`, `/api/*`, and `/infill`, and pass `?token=<key>` on `/ws/status`.

---

## 1. OpenAI, Responses, Anthropic & FIM Inference API

| Method | Path | Description |
| --- | --- | --- |
| `GET` | `/v1/models` | Lists `auto`, all logical aliases, and `<node>/<model>` targets across online nodes. |
| `POST` | `/v1/chat/completions` | OpenAI Chat Completions (`stream: true` or JSON) routed through Splitch policy. |
| `POST` | `/v1/responses` | OpenAI Responses API passthrough (Codex CLI, OpenAI Agents SDK) routed through Splitch policy. |
| `POST` | `/v1/messages` | Anthropic Messages API passthrough (Claude Code, Anthropic SDK) forwarding `anthropic-version` / `anthropic-beta` headers. |
| `POST` | `/v1/messages/count_tokens` | Anthropic token-counting passthrough for Claude Code and Anthropic SDKs. |
| `POST` | `/v1/completions` | Legacy text completions proxied through Splitch policy. |
| `POST` | `/v1/embeddings` | Embeddings requests (defaults to `embed` alias when `model: "auto"`). |
| `POST` | `/infill` | `llama.cpp`-compatible Fill-in-the-Middle (FIM) completion endpoint. |

```bash
curl http://localhost:8080/v1/models
```

---

## 2. Cluster Health, Control & Dynamic Nodes

| Method | Path | Description |
| --- | --- | --- |
| `GET` | `/health` | Unauthenticated liveness probe returning `version`, `online_nodes`, `gaming_mode`, `force_node`. |
| `GET` | `/api/auth/status` | Check authentication status, `key_source` (`env` \| `auto_generated` \| `none`), `can_rotate`, and `agent_public_key`. |
| `POST` | `/api/auth/login` | Validate `{"api_key": "..."}` and set an `HttpOnly`, `SameSite=Strict` session cookie for the Web UI. |
| `POST` | `/api/auth/logout` | Clear the Web UI session cookie. |
| `POST` | `/api/auth/rotate-key` | Rotate the auto-generated router API key (`sp_...`, `0600` scrypt hash), revoke other sessions, and return the new key once. |
| `POST` | `/api/auth/rotate-agent-keys` | Regenerate the router Ed25519 signing keypair and reload `agent_public_key` live. |
| `POST` | `/api/auth/rotate-tls` | Regenerate the self-signed ECDSA SAN TLS certificate and private key (`0600`). |
| `POST` | `/api/auth/ws-ticket` | Mint a short-lived single-use WebSocket ticket (`wst_...`, 30s TTL) for `/ws/status` and `/ws/swarm/{run_id}` without placing API keys in URLs. |
| `GET` | `/api/status` | Full `DashboardSnapshot` (control state, node telemetry, aliases, recent routing traces). |
| `GET` | `/api/system/doctor?check_updates=false` | Structured environment diagnostics (Python, `uv`, Node, GPU, engine binary, local engines, SQLite, auth). |
| `GET` | `/api/security/audit?refresh=false` | Return the cached or fresh offline supply-chain, MCP, Skill, and binary integrity audit report. |
| `POST` | `/api/security/audit` | Run an on-demand supply-chain, OSV.dev CVE (`include_cve=true`), MCP, Skill, and binary integrity audit. |
| `GET` | `/api/system/engine?check_remote=false&channel=tested` | Hardware accelerator detection, installed engines & managed runtimes (`uv`, `Node.js`), `installed_backend`, `backend_mismatch`, `supported_backends`, and version status against `tested` (CI-verified ceiling) or `latest` channel. |
| `POST` | `/api/system/engine/install` | Install or switch managed inference/media engine backend (`llama.cpp` / `sd.cpp`, `auto`/`cuda`/`rocm`/`vulkan`/`sycl`/`metal`/`cpu`). |
| `GET` | `/api/system/logs?target=agent&tail=200&node_id=` | Read trailing lines (`1..1000`) from `router`, `agent`, `llama`, or `tray` logs (with `journalctl --user` fallback on Linux). Optional `node_id` proxies to a registered worker agent's `/system/logs`. Every line is scrubbed via `redact_secrets()` on the host before returning. |
| `GET` | `/api/system/services?node_id=` | Inspect persistent background service status (`router`, `agent`, `llama`) across `systemd --user`, `launchd`, and Windows Task Scheduler. Optional `node_id` proxies to a registered worker agent's `/system/services`. |
| `POST` | `/api/system/services/{target}/restart?node_id=` | Restart an allowlisted background service (`router`, `agent`, or `llama`); gated by `_assert_ui_update_allowed` and CSRF protection. Optional `node_id` proxies to a registered worker agent (`router` target rejected on agents). |
| `GET` | `/api/system/posture` | Aggregate sandbox backend and workspace ACL posture across the router host and all registered worker nodes in parallel (`ClusterPostureResponse`). |
| `GET` | `/api/system/update-status?fetch=false&branch=` | Current version, git branch/SHA, dirty status, and upstream commit diff (`fetch=true` runs `git fetch`; optional `branch=main\|dev` targets that branch). |
| `POST` | `/api/control` | Update `gaming_mode` (`bool`) and/or `force_node` (`"auto"` or node ID). |
| `POST` | `/api/nodes` | Dynamically register or update a compute node (`NodeRegisterRequest`). |
| `DELETE` | `/api/nodes/{node_id}` | Remove a compute node from the cluster registry. |
| `POST` | `/api/nodes/{node_id}/models/{action}` | Load or unload a model (`action` = `load` \| `unload`, body `{"model": "..."}`). |
| `GET` | `/api/nodes/{node_id}/dirs?subpath=...` | Browse sandboxed subdirectories inside a node's `SPLITCH_WORKSPACE_ROOT`. |
| `WS` | `/ws/status` | Real-time push stream of `DashboardSnapshot` JSON frames on telemetry/control updates. |

```bash
# Register a node over HTTP
curl -X POST http://localhost:8080/api/nodes \
  -H "Content-Type: application/json" \
  -d '{
    "id": "gpu-rig",
    "display_name": "GPU Workstation",
    "role": "gpu",
    "yield_on_gaming": true,
    "agent_url": "http://192.168.1.50:8090",
    "engine_url": "http://192.168.1.50:8081"
  }'
```

---

## 3. Agent Chat API (`/api/chat`)

### Conversations, Pinning, Bulk Actions & Trash

| Method | Path | Description |
| --- | --- | --- |
| `GET` | `/api/chat/conversations` | List active conversations (`ORDER BY pinned DESC, updated_at DESC`). |
| `GET` | `/api/chat/scopes` | Get Global (`global_scope`) and Per-Project Workspace (`workspaces`) default Skills & MCPs. |
| `PUT` | `/api/chat/scopes/global` | Update global default Skills & MCPs (`{"skills": [...], "mcps": [...]}`). |
| `PUT` | `/api/chat/scopes/workspace` | Update per-workspace project Skills & MCPs (`{"workspace": "...", "skills": [...], "mcps": [...]}`). |
| `POST` | `/api/chat/conversations` | Create a new conversation (`ConversationCreate`). |
| `PATCH` | `/api/chat/conversations/{conv_id}` | Update title, model, exec_node, workspace, toggles, `auto_compact`, `pinned`, skills, MCPs, system prompt. |
| `DELETE` | `/api/chat/conversations/{conv_id}` | Soft-delete conversation into Trash bin (`deleted_at` set). |
| `POST` | `/api/chat/conversations/bulk-delete` | Soft-delete multiple conversations (`{"ids": [...]}`). |
| `POST` | `/api/chat/conversations/bulk-restore` | Restore multiple trashed conversations (`{"ids": [...]}`). |
| `POST` | `/api/chat/conversations/bulk-permanent-delete` | Permanently erase multiple conversations (`{"ids": [...]}`). |
| `GET` | `/api/chat/trash` | List soft-deleted conversations in Trash. |
| `POST` | `/api/chat/conversations/{conv_id}/restore` | Restore a single conversation from Trash. |
| `DELETE` | `/api/chat/conversations/{conv_id}/permanent` | Permanently delete a conversation and its messages. |
| `DELETE` | `/api/chat/trash` | Permanently empty all conversations in Trash. |

### Messages, Compaction, Streaming & Approvals

| Method | Path | Description |
| --- | --- | --- |
| `GET` | `/api/chat/conversations/{conv_id}/messages` | List all messages in chronological order (includes compacted history). |
| `DELETE` | `/api/chat/messages/{message_id}` | Trim/branch conversation from a message onward (auto-invalidates stale compaction). |
| `POST` | `/api/chat/conversations/{conv_id}/fork` | Non-destructively fork a conversation up through `from_message_id` and clone its `.kv` snapshot via `/kv/fork` (`ForkConversationResponse`). |
| `GET` | `/api/chat/tool-output/{output_id}` | Retrieve the uncompressed raw output of a semantically compressed tool call from the bounded ring buffer. |
| `POST` | `/api/chat/conversations/{conv_id}/compact?keep_recent=4` | Manually compact older turns non-destructively with KV-snapshot boundary alignment (`CompactResponse`). |
| `DELETE` | `/api/chat/conversations/{conv_id}/compact` | Clear compacted summary and restore full-history sending. |
| `GET` | `/api/chat/conversations/{conv_id}/artifacts` | List persistent versioned artifacts (`plan`, `report`, `diagram`, `html`, `code`) for a conversation. |
| `GET` | `/api/chat/conversations/{conv_id}/artifacts/{art_id}/versions` | List version history (`v1`, `v2`, …) for a conversation artifact. |
| `PATCH` / `DELETE` | `/api/chat/conversations/{conv_id}/artifacts/{art_id}` | Inline edit (creating a new version) or delete a conversation artifact. |
| `GET` | `/api/chat/conversations/{conv_id}/artifacts/{art_id}/export` | Export an artifact as YAML-frontmatter `.md` (or `.html`). |
| `POST` | `/api/chat/conversations/{conv_id}/artifacts/{art_id}/approve` | Approve an `awaiting_approval` plan artifact and flip conversation `agent_mode` to `"build"`. |
| `POST` | `/api/chat/conversations/{conv_id}/artifacts/{art_id}/comment` | Submit inline revision feedback on an artifact while remaining in Plan Mode. |
| `POST` | `/api/chat/conversations/{conv_id}/send` | Send user message (`content`, optional `images[]`, `temperature`) and stream SSE events. |
| `POST` | `/api/chat/approvals/{approval_id}` | Resolve a pending HITL tool approval (`{"approved": true | false}`). |
| `POST` | `/api/chat/swarms/agents/{agent_id}/cancel` | Cancel an active Swarm worker agent. |
| `POST` | `/api/chat/swarm/{run_id}/agents/{agent_id}/message` | Steer a waiting or completed Swarm worker agent with a follow-up message. |
| `GET` / `POST` | `/api/chat/swarm/{run_id}/board` | List or post messages (`update`, `artifact`, `decision`, `blocker`, `handoff`) on the shared swarm blackboard. |
| `GET` | `/api/chat/swarm/{run_id}/worktrees` | Aggregate modified files, `+N/-M` deltas, and cross-worker file overlaps for `worktree` swarm workers. |
| `POST` | `/api/chat/swarm/{run_id}/worktrees/{agent_id}/merge` | Merge an isolated worker's git worktree (`squash` or `ff`) back into the main working tree with conflict detection. |
| `DELETE` | `/api/chat/swarm/{run_id}/worktrees/{agent_id}` | Discard and remove an isolated worker's git worktree and temporary branch. |
| `WS` | `/ws/swarm/{run_id}` | Multiplexed WebSocket streaming live Swarm worker tokens, tool calls, board posts, and snapshots. |
| `GET` | `/api/chat/swarms/agents/{agent_id}/messages` | Fetch message/tool transcript for a Swarm worker agent. |

#### SSE Events Emitted by `POST /api/chat/conversations/{conv_id}/send`
Each event is formatted as `event: <name>\ndata: <json>\n\n`:
- `user_message` — persisted user message record
- `compacting` / `compacted` — auto-compaction started / completed (includes token counts & summary)
- `route` — resolved node, model, and optional fallback reason
- `reasoning` — incremental `reasoning_content` token delta
- `token` — incremental assistant content token delta
- `tool_call` — tool invocation request (`id`, `name`, `arguments`)
- `approval_required` — pauses mutating tool awaiting `POST /api/chat/approvals/{approval_id}`
- `tool_result` — tool execution output, exit code, and optional unified diff
- `done` — final persisted assistant message + real token usage & speed metrics
- `error` — error detail if inference failed

```bash
# Pin a conversation to the top
curl -X PATCH http://localhost:8080/api/chat/conversations/<conv_id> \
  -H "Content-Type: application/json" \
  -d '{"pinned": true}'

# Trigger manual non-destructive compaction
curl -X POST "http://localhost:8080/api/chat/conversations/<conv_id>/compact?keep_recent=4"
```

---

## 4. Models & Aliases API (`/api`)

| Method | Path | Description |
| --- | --- | --- |
| `GET` | `/api/models/search?q=...&sort=downloads&direction=-1` | Search Hugging Face GGUF repositories (with `parameters_b`, `architecture`, `context_length`, `est_min_gb`, `est_q4_gb`, and `fits_nodes`). |
| `GET` | `/api/models/details?repo_id=...` | Fetch cleaned Hugging Face `README.md` description, `base_model`, `architecture`, `context_length`, `parameters_b`, and per-node/multi-GPU GGUF file list concurrently. |
| `GET` | `/api/models/files?repo_id=...` | List GGUF files in repo with per-node and multi-GPU hardware fit estimates. |
| `GET` | `/api/models/recommendations?node_id=...` | Hardware-aware model & GGUF/MLX quant recommendations per role (`fast`, `coder`, `heavy`, `vision`, `embed`) based on each node's real VRAM, unified RAM, and GPU backend (`NodeModelRecommendations`). |
| `GET` | `/api/models/inventory` | Aggregate on-disk GGUF inventory and active download jobs across online nodes. |
| `GET` | `/api/models/downloads` | Poll active/recent download jobs across online nodes without scanning model files. |
| `POST` | `/api/models/pull` | Start streaming GGUF download on target node (`node_id`, `repo_id`, `filename`). |
| `DELETE` | `/api/models/{node_id}/{filename}` | Delete a managed GGUF file from a node (auto-refreshes `llama-server` index). |
| `POST` | `/api/models/{node_id}/bulk-delete` | Bulk-delete multiple managed GGUF/MLX models on a node (`{"filenames": [...]}`). |
| `GET` | `/api/aliases` | List all configured routing aliases (including `managed_by`, `auto_score`, `auto_reason`). |
| `PUT` | `/api/aliases/{alias_name}` | Create or update an alias (automatically locks `managed_by: "manual"` and hot-reloads). |
| `POST` | `/api/aliases/recompute` | Re-score models across all online nodes and refresh auto-managed canonical aliases. |
| `POST` | `/api/aliases/{alias_name}/reset` | Release a manual pin and re-compute the alias automatically from cluster capabilities. |
| `POST` | `/api/aliases/restore-defaults` | Clear deleted alias tombstones and recompute canonical auto-managed aliases. |
| `DELETE` | `/api/aliases/{alias_name}` | Delete an alias and record a tombstone so upgrades/restarts do not resurrect it. |
| `GET` | `/api/theme` | Retrieve persisted UI appearance theme (`scheme`, `accent`, `surface`, `resolved_light`). |
| `PATCH` | `/api/theme` | Persist UI appearance theme, broadcast over `/ws/status`, and sync `/favicon.svg`, system tray, and desktop/menu icons. |
| `GET` | `/api/media/hf/search?q=...&kind=image\|video` | Search Hugging Face for `.gguf` and `.safetensors` image/video diffusion repositories. |
| `GET` | `/api/media/hf/files?repo_id=...` | List `.gguf` and `.safetensors` files with sizes inside a Hugging Face media repository. |

---

## 5. MCP Servers API (`/api/mcp`)

| Method | Path | Description |
| --- | --- | --- |
| `GET` | `/api/mcp/search?q=...&source=registry\|npm` | Live search across Official MCP Registry or npm. |
| `GET` | `/api/mcp` | List registered MCP servers. |
| `POST` | `/api/mcp` | Create or update an MCP server config. |
| `POST` | `/api/mcp/{server_id}/toggle` | Enable/disable an MCP server. |
| `DELETE` | `/api/mcp/{server_id}` | Delete an MCP server config. |
| `POST` | `/api/mcp/{server_id}/test` | Run live JSON-RPC `initialize` + `tools/list` probe. |
| `GET` | `/api/mcp/export/{client}` | Generate client config JSON (`opencode` or `zed`). |
| `POST` | `/api/mcp/import-json` | Bulk-import standard `mcpServers` JSON snippets. |
| `POST` | `/api/mcp/build` | Generate & register a custom zero-dependency Python stdio MCP server. |
| `GET` | `/api/mcp/{server_id}/script` | Retrieve source code of a generated custom MCP script. |
| `POST` | `/api/mcp/sync/{node_id}/{client}` | Push merged client config (and custom scripts) to an online node. |

---

## 6. Skills API (`/api/skills`)

| Method | Path | Description |
| --- | --- | --- |
| `GET` | `/api/skills/search?q=...` | Search community skills on `skills.sh`. |
| `POST` | `/api/skills/install-registry` | Install a skill directly from `skills.sh`. |
| `GET` | `/api/skills` | List local canonical skills (`SKILL.md`). |
| `POST` | `/api/skills` | Create or update a skill. |
| `POST` | `/api/skills/{skill_id}/toggle` | Enable/disable a skill. |
| `DELETE` | `/api/skills/{skill_id}` | Delete a skill from library. |
| `POST` | `/api/skills/import` | Import a `SKILL.md` from a GitHub URL. |
| `POST` | `/api/skills/sync` | Manifest-synced push of enabled skills to all online nodes. |

---

## 7. Node Agent API (`splitch-agent`, default `:8090`)

Authenticated with `SPLITCH_AGENT_TOKEN` when configured:

| Method | Path | Description |
| --- | --- | --- |
| `GET` | `/health` | Node health, detected engine, and `tools_enabled` status. |
| `GET` | `/metrics` | Live `NodeTelemetry` (GPU/VRAM/non-LLM VRAM/RAM/CPU/disk/models). |
| `POST` | `/models/{action}` | Load or unload a model on the local engine (`llama-server` / Ollama). |
| `GET` | `/files/models` | List managed GGUF files and active pull progress. |
| `POST` | `/files/models/pull` | Download a Hugging Face `.gguf` or `.safetensors` file into `SPLITCH_STORAGE_PATH` (auto-refreshes `llama-server` index on `.gguf` completion). |
| `DELETE` | `/files/models/{filename}` | Delete a managed GGUF file (auto-refreshes `llama-server` index). |
| `POST` | `/media/engine/start` | Launch managed `sd-server` with single-file checkpoint or auto-wired multi-file DiT bundle (`model_file`, optional `vae`, `t5xxl`, `clip_l`, `llm`). |
| `POST` | `/media/video/generate` | Run native `sd-cli -M vid_gen` (Wan 2.1/2.2) and return WebM video bytes. |
| `POST` | `/sync/skills` | Apply manifest-tracked skills sync locally. |
| `POST` | `/sync/client-config` | Merge generated client config (`opencode`, `zed`, `hermes`, `codex`, `claude_code`, `aider`) into local user config path. |
| `POST` | `/sync/mcp-script` | Write a custom generated Python MCP script to local node. |
| `GET` | `/workspace/dirs` | List sandboxed subdirectories (requires `SPLITCH_ENABLE_TOOLS=1`). |
| `GET` | `/workspace/tree` | Lazy directory listing with file sizes (requires `SPLITCH_ENABLE_TOOLS=1`). |
| `GET` | `/workspace/files` | Search workspace file paths with ignored-dir pruning (requires `SPLITCH_ENABLE_TOOLS=1`). |
| `GET` | `/workspace/file` | Read-only file viewer (256 KB cap, binary detection, language inference). |
| `GET` | `/workspace/git/status` | Git branch, ahead/behind, and staged/unstaged/untracked changes. |
| `GET` | `/workspace/git/diff` | Unified diff for staged or working-tree/untracked files. |
| `POST` | `/workspace/git/stage` | Stage selected workspace paths (`git add --`). |
| `POST` | `/workspace/git/unstage` | Unstage selected workspace paths (`git restore --staged --`). |
| `POST` | `/workspace/git/discard` | Discard working-tree changes or remove untracked files. |
| `POST` | `/workspace/git/commit` | Commit staged changes with message. |
| `GET` | `/workspace/git/graph` | Topological Git commit graph with parent hashes and branch/remote/tag refs. |
| `GET` | `/workspace/git/commit` | Commit metadata, changed files, and truncated patch for a specific commit hash. |
| `POST` | `/workspace/git/sync` | Run safe remote sync (`fetch`, `pull --ff-only`, or `push`). |
| `POST` | `/system/update` | Signed self-update endpoint for worker node agents (`splitch-router` → `splitch-agent`). |
| `POST` | `/system/rollback` | Signed rollback endpoint for worker node agents. |
| `POST` | `/desktop/sync-theme` | Signed router → agent push to sync local desktop/app-menu/`.icns`/`.lnk` icons. |
| `GET` | `/strata/status` | Inspect node's managed Strata CLI install, sidecar `:8085` health, presets & active job. |
| `POST` | `/strata/install` | Background SHA-256-verified install/update of Strata CLI. |
| `POST` | `/strata/plan` | Run `strata launch --plan --output json` dry-run preview. |
| `POST` | `/strata/launch` | Launch/switch managed Strata model on loopback `:8085` (optional primary VRAM eviction). |
| `POST` | `/strata/calibrate` | Run exclusive-GPU Quick/Thorough Tune (`--tune quick\|thorough`). |
| `POST` | `/strata/stop` | Terminate active Strata job/server and release VRAM + RAM. |
| `ANY` | `/strata/proxy/{path}` | Signed zero-copy SSE streaming proxy to loopback `strata-server`. |
| `GET` | `/jeveration/status` | Inspect node's Jeveration Python 3.12 CUDA venv, 6.5 GB weights, and `:8084` worker health. |
| `POST` | `/jeveration/install` | Background provisioning of isolated Python 3.12 CUDA venv + `Carol-lyh/Jeveration`. |
| `POST` | `/jeveration/pull-weights` | Background pull of `linlinlinlinsdada/Jeveration` weights into `SPLITCH_STORAGE_PATH/media/jeveration`. |
| `POST` | `/jeveration/start` | Launch Jeveration single-pass worker on loopback `:8084` (with optional primary VRAM eviction). |
| `POST` | `/jeveration/stop` | Stop Jeveration worker and release GPU VRAM. |
| `ANY` | `/jeveration/proxy/{path}` | Allowlisted signed proxy to loopback Jeveration worker (`health`, `v1/text-to-image`, `v1/image-to-image`, `v1/dense-predict`). |
| `POST` | `/tools/execute` | Execute a sandboxed Agent Chat workspace tool (requires `SPLITCH_ENABLE_TOOLS=1`). |

---

## 8. Runtime Settings, Connect Clients & Node Provisioning

| Method | Path | Description |
| --- | --- | --- |
| `GET` | `/api/settings` | Read live runtime guards, router thresholds, search, TLS & security settings. |
| `PATCH` | `/api/settings` | Live-update and persist runtime settings to `SPLITCH_DATA_DIR/settings.json` (`0600`). |
| `POST` | `/api/clients/probe` | Live protocol verification against `/v1/models`, `/v1/chat/completions`, `/v1/responses`, or `/v1/messages`. |
| `POST` | `/api/clients/push` | Push generated client config (`hermes`, `claude_code`, `codex`, `opencode`, `aider`, `zed`) to an online node. |
| `GET` | `/install.sh` | Self-hosted Linux/macOS installer script (auth-exempt for LAN bootstrap). |
| `GET` | `/install.ps1` | Self-hosted Windows PowerShell installer script (auth-exempt for LAN bootstrap). |
| `POST` | `/api/provision/join-token` | Mint a single-use short-lived Join Token + ready-to-paste Linux/macOS & Windows bootstrap commands. |
| `GET` | `/api/provision/join-tokens` | List active unconsumed join tokens (prefix ID & expiry only; never exposes secret). |
| `DELETE` | `/api/provision/join-tokens/{id}` | Revoke an active join token. |
| `POST` | `/api/provision/ssh/test` | Preflight SSH connectivity, OS, and GPU check (`BatchMode=yes`, requires auth or `SPLITCH_ENABLE_REMOTE_PROVISION=1`). |
| `POST` | `/api/provision/ssh` | Stream SSE live `[1/7]`–`[7/7]` remote node install & auto-join over SSH (`BatchMode=yes`). |

---

## Unified Media Generation (Image & Video)

| Method | Path | Description |
| --- | --- | --- |
| `GET` | `/api/media/backends` | List nodes with detected `sd-server` (`:8082`), `ComfyUI` (`:8188`), `Jeveration` (`:8084`), or OpenAI image engines & models. |
| `GET` | `/api/media/nodes/{node_id}/engine` | Inspect node's managed `sd-server` install status, running state, local `.safetensors`/`.gguf` files, and active pulls. |
| `POST` | `/api/media/nodes/{node_id}/install` | 1-click background install of hardware-matched `stable-diffusion.cpp` (`sd-server`) on target node. |
| `POST` | `/api/media/nodes/{node_id}/start` | Launch supervised `sd-server` on target node (`:8082`) with selected local checkpoint. |
| `POST` | `/api/media/nodes/{node_id}/stop` | Stop managed `sd-server` on target node. |
| `POST` | `/api/media/nodes/{node_id}/pull` | Stream a Hugging Face `.safetensors` or `.gguf` diffusion checkpoint directly onto target node. |
| `GET` | `/api/media/jeveration/status` | Poll cluster-wide Jeveration CUDA venv, weights, and `:8084` worker status across online nodes. |
| `POST` | `/api/media/nodes/{node_id}/jeveration/{install\|pull-weights\|start\|stop}` | Manage Jeveration Python 3.12 CUDA sidecar lifecycle and 6.5 GB weight downloads on target node. |
| `POST` | `/api/media/generate` | Start an async image or video generation job (with automatic GPU LLM VRAM eviction). |
| `GET` | `/api/media/jobs` | List active and historical media generation jobs / gallery items. |
| `GET` | `/api/media/jobs/{job_id}` | Poll single job status and progress percentage. |
| `DELETE` | `/api/media/jobs/{job_id}` | Delete a job and its generated file from local storage. |
| `GET` | `/api/media/files/{filename}` | Serve generated PNG/JPEG/WebP/MP4/WebM artifacts safely. |
| `POST` | `/v1/images/generations` | OpenAI-compatible synchronous image generation (`b64_json` or `url`). |
| `POST` | `/v1/videos/generations` | Synchronous video generation via `ComfyUI` or video-enabled `sd-server`. |

---

## 9. Cluster Self-Update, Rollback & Workspace Git Explorer

| Method | Path | Description |
| --- | --- | --- |
| `POST` | `/api/system/update-cluster` | Update all online worker nodes first, roll back siblings on partial failure, then update router (requires auth, loopback, or `SPLITCH_ALLOW_UI_UPDATE=1`). |
| `POST` | `/api/system/rollback-cluster` | Roll back online worker nodes and router to their previous git revision. |
| `POST` | `/api/system/join-cluster` | Convert a standalone install into a worker node joined to an existing cluster router (archives unused local router data, preserves `models/`). |
| `GET` | `/api/system/update-cluster/status` | Poll live per-node progress for the active cluster update/rollback job. |
| `GET` | `/api/nodes/{node_id}/workspace/tree` | Proxy lazy directory tree listing for a tools-enabled node. |
| `GET` | `/api/nodes/{node_id}/workspace/files` | Proxy workspace file path search for `@` mention autocomplete. |
| `GET` | `/api/nodes/{node_id}/workspace/file` | Proxy read-only file content for a tools-enabled node. |
| `GET` | `/api/nodes/{node_id}/git/status` | Proxy Git repository status for a tools-enabled node. |
| `GET` | `/api/nodes/{node_id}/git/diff` | Proxy unified diff for a file (`staged=true\|false`). |
| `POST` | `/api/nodes/{node_id}/git/stage` | Stage selected paths on target node. |
| `POST` | `/api/nodes/{node_id}/git/unstage` | Unstage selected paths on target node. |
| `POST` | `/api/nodes/{node_id}/git/discard` | Discard uncommitted changes on target node. |
| `POST` | `/api/nodes/{node_id}/git/commit` | Commit staged changes on target node. |
| `GET` | `/api/nodes/{node_id}/git/graph` | Proxy topological Git commit graph and refs for target node. |
| `GET` | `/api/nodes/{node_id}/git/commit` | Proxy commit metadata, changed files, and patch diff for target node. |
| `POST` | `/api/nodes/{node_id}/git/sync` | Proxy Git `fetch`, `pull --ff-only`, or `push` on target node. |
| `POST` | `/api/nodes/{node_id}/git/generate-commit-message` | Summarize staged/working diff into a Conventional Commit message via `/v1/chat/completions`. |

---

## 10. Strata Sparse-MoE Control Plane

| Method | Path | Description |
| --- | --- | --- |
| `GET` | `/api/strata/catalog` | Curated Strata MoE catalog enriched with live 4-tier per-node fit assessments. |
| `GET` | `/api/strata/status` | Aggregate `NodeStrataStatus` across all online nodes. |
| `POST` | `/api/strata/nodes/{node_id}/install` | Trigger SHA-256-verified Strata CLI install/update on target node. |
| `POST` | `/api/strata/nodes/{node_id}/plan` | Dry-run `strata launch --plan` preview on target node. |
| `POST` | `/api/strata/nodes/{node_id}/launch` | Launch/switch a Strata MoE model on target node's loopback `:8085` sidecar. |
| `POST` | `/api/strata/nodes/{node_id}/calibrate` | Run 1-click Quick Tune (`--tune quick`) or Thorough Tune on target node. |
| `POST` | `/api/strata/nodes/{node_id}/stop` | Stop Strata sidecar or active calibration job on target node. |
| `POST` | `/api/strata/nodes/{node_id}/import-plan` | Preview importing local GGUF shards inside `SPLITCH_STORAGE_PATH` into Strata. |

---

## 11. Settings, Vault Secrets, Engine Tuning, Cache & Agent Rules

| Method | Path | Description |
| --- | --- | --- |
| `POST` / `DELETE` | `/api/settings/secrets` | Write-only AES-256-GCM Vault storage/removal for `hf_token`, `brave_api_key`, `tavily_api_key`. |
| `GET` / `PATCH` | `/api/desktop/config` | Read or update `DesktopConfig` (`launch_mode`, `auto_tray`, `autostart`, `desktop_icon`). |
| `POST` | `/api/desktop/shortcuts/recreate` | Reinstall/recreate OS desktop & Start Menu/App Menu shortcuts using current `DesktopConfig`. |
| `POST` | `/api/system/tls/self-signed` | Generate SAN ECDSA self-signed TLS cert & key in `SPLITCH_DATA_ROOT/certs`. |
| `POST` | `/api/system/tls/sign-csr` | Sign a worker node's PKCS#10 CSR with the router's Cluster Root CA (`agent_cert_pem` + `ca_bundle_pem`). |
| `GET` | `/api/system/tls/ca-bundle` | Download the router's public Cluster Root CA / cert PEM for node enrollment (never private keys). |
| `PATCH` | `/api/nodes/{node_id}` | Live-edit node display name, role, GPU yield settings, or URLs (persists across restarts). |
| `GET` / `POST` | `/api/nodes/{node_id}/engine-config` | Read or update managed `llama-server` runtime flags (including `slot_save_path` for KV-prefix paging, persisted in `engine_runtime.json` across Linux/macOS/Windows and applied to systemd drop-in / launchd plist when present). |
| `GET` | `/api/nodes/{node_id}/storage/usage` | Inspect node model, cache, partial download, and free disk usage. |
| `POST` | `/api/nodes/{node_id}/storage/clean-cache` | Safely delete incomplete `.part` pulls and HF/llama cache blobs without touching completed models. |
| `GET` / `PUT` | `/api/chat/rules` | Read or save `global_rules` (injected into all chat turns) and reusable `PromptPersona` presets. |
| `GET` | `/api/chat/rules/audit` | Inspect deterministic prompt rule sources (tokens, short SHA-256) and enforced runtime guardrails (`Workspace Sandbox`, `Plan Mode Read-Only`, `HITL Approvals`, `Shell Guard`, `Post-Edit Verification`). |
| `GET` / `PUT` | `/api/nodes/{node_id}/workspace/agents-md` | Read or write sandboxed `AGENTS.md` inside the target node's workspace. |

---

## 12. Long-Term Memory, KV-Prefix Paging & Benchmarks

| Method | Path | Description |
| --- | --- | --- |
| `GET` / `POST` | `/api/memories` | List (`?stale_only=true`), hybrid FTS5/vector search (`?q=`), or create persistent cross-session memories (`global`, `project:<ws>`, `chat:<id>`). |
| `GET` | `/api/traces/summary` | Rolling SQLite WAL observability summary (`?window=1h\|6h\|24h\|7d`): request/error/failover rates, p50/p95 TTFT, avg TPS, per-node & per-model rollups, and recent cluster events (`gaming_yield`, `circuit_open`, `node_offline`/`node_online`). |
| `GET` | `/metrics` | Native Prometheus / OpenMetrics (`0.0.4`) router exposition (`splitch_node_online`, `splitch_gpu_vram_*`, `splitch_reserved_vram_bytes`, `splitch_in_flight_requests`, `splitch_requests_total`, `splitch_failovers_total`, `splitch_gaming_yields_total`, `splitch_circuit_breaks_total`). |
| `DELETE` | `/api/memories/stale` | Purge unused auto-distilled memories older than 60 days (`?scope=` optional). |
| `PATCH` / `DELETE` | `/api/memories/{memory_id}` | Update or delete a memory record. |
| `GET` | `/api/memories/export` | Export memories as Obsidian-compatible Markdown. |
| `POST` | `/api/memories/export-markdown` | Export memories as Markdown (POST alias for automation/Obsidian sync). |
| `GET` | `/api/kv/status` | Aggregate `llama-server` KV-prefix snapshot cache status across online nodes. |
| `POST` | `/api/kv/nodes/{node_id}/save` | Snapshot a `llama-server` slot KV cache to disk on the target node. |
| `POST` | `/api/kv/nodes/{node_id}/restore` | Restore a saved KV-prefix snapshot into a `llama-server` slot. |
| `POST` | `/api/kv/nodes/{node_id}/fork` | Hardlink/clone an existing `.kv` snapshot under a new key with model-affinity and LRU budget enforcement (`KvSlotForkRequest`). |
| `POST` | `/api/kv/migrate` | Migrate a `.kv` snapshot between two `llama-server` nodes with strict SHA-256, engine-build, context-length, and model compatibility checks (`KvMigrateRequest`). |
| `GET` | `/api/review/candidates` | List online local models grouped by detected architecture family with diverse-family reviewer recommendations (`ReviewCandidatesResponse`). |
| `POST` | `/api/review/run` | Run N-family cold Second Opinion / Security Diff Review with optional sandboxed executable verification (outranks consensus), opt-in external reviewers (`SecretVault` key + `leaves_machine`), shared `pfx_*` KV reuse, and `TraceStore` provenance (`SecondOpinionResult`). |
| `GET` | `/api/review/history?limit=20` | List recent persisted Second Opinion review runs from `TraceStore` (`review_runs`). |
| `GET` | `/api/colibri/status` | Aggregate loopback Colibri engine sidecar status across online nodes (`ColibriNodeStatus`). |
| `GET` | `/api/colibri/nodes/{node_id}/fit?params_b=8&quant=Q4_K_M` | 4-tier hardware fit estimate for running a model under Colibri on `node_id` (`ColibriFitReport`). |
| `POST` | `/api/colibri/nodes/{node_id}/start` | Start the loopback-only (`127.0.0.1`) Colibri sidecar on `node_id` (`ColibriStartRequest`). |
| `POST` | `/api/colibri/nodes/{node_id}/stop` | Gracefully stop the Colibri sidecar on `node_id`. |
| `GET` | `/api/vault/status` | Report whether the opt-in Obsidian-compatible Markdown Knowledge Vault (`SPLITCH_VAULT_PATH`) is enabled and its note count. |
| `GET` | `/api/vault/search?q=...&limit=10` | Search Markdown notes inside the configured Knowledge Vault (symlink-confined). |
| `DELETE` | `/api/kv/nodes/{node_id}/entries/{key}` | Delete a specific saved KV-prefix snapshot on the target node. |
| `POST` | `/api/kv/nodes/{node_id}/clear` | Clear all saved KV-prefix snapshots on the target node. |
| `POST` | `/api/bench/run` | Run multi-node latency/throughput benchmark across aliases or nodes. |
| `GET` | `/api/bench/history` | List persisted benchmark run history. |
| `POST` | `/api/bench/kv/stream` | Run long-context (`8k`–`1M`) & KV compression benchmark sweep over SSE (`text/event-stream`), enforcing nonce, VRAM eviction proof, `POSIX_FADV_DONTNEED`, and 3-depth needle verification. |
| `POST` | `/api/bench/kv/cancel/{run_id}` | Cancel an active long-context KV benchmark run and restore any temporarily reconfigured `EngineRuntimeConfig`. |
| `GET` | `/api/bench/kv/history` | List persisted long-context KV benchmark reports (`KvBenchReport`). |
| `GET` | `/api/bench/kv/profiles` | List empirical per-node/engine/model/KV-recipe profiles (`KvBenchProfileSummary`) feeding Splitch routing and recommendations. |
| `GET` / `POST` | `/api/schedules` | List or create GPU/Gaming-Mode aware scheduled tasks (`once`, `interval`, `cron`; read-only unattended default). |
| `PATCH` / `DELETE` | `/api/schedules/{task_id}` | Update/pause/resume or delete a scheduled task (cascades run history). |
| `POST` | `/api/schedules/{task_id}/run-now` | Trigger an immediate unattended read-only run for a scheduled task. |
| `GET` | `/api/schedules/{task_id}/runs` | List run history for a scheduled task with clickable Agent Chat `conversation_id` links. |

---

Next: **[Security & Troubleshooting →](Security-and-Troubleshooting.md)**
