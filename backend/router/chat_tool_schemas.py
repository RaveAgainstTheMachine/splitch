"""Native OpenAI JSON tool schemas for Agent Chat, Media, Discovery, and Swarm."""

from __future__ import annotations

from typing import Any

MEDIA_TOOLS_SCHEMA: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "generate_image",
            "description": (
                "Generate an image locally on a Splitch GPU/media node (sd-server / ComfyUI / Jeveration). "
                "Returns the saved /api/media/files/... URL and metadata."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "prompt": {"type": "string", "description": "Detailed visual prompt"},
                    "negative_prompt": {"type": "string", "description": "Optional negative prompt"},
                    "width": {"type": "integer", "description": "Image width in pixels (default 1024)"},
                    "height": {"type": "integer", "description": "Image height in pixels (default 1024)"},
                    "steps": {"type": "integer", "description": "Sampling steps (default 20)"},
                    "model": {"type": "string", "description": "Optional checkpoint/model override (or 'jeveration')"},
                    "engine": {
                        "type": "string",
                        "enum": ["sd-server", "comfyui", "jeveration"],
                        "description": "Optional media engine override ('jeveration' for 1-pass 512x512)",
                    },
                    "jeveration_task": {
                        "type": "string",
                        "enum": ["t2i", "hed", "depth", "colorize", "anime", "ghibli", "watercolor", "dense"],
                        "description": "Jeveration task mode when engine='jeveration'",
                    },
                },
                "required": ["prompt"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "generate_video",
            "description": (
                "Generate a short video clip locally on a Splitch GPU/media node (ComfyUI / sd-server). "
                "Returns the saved /api/media/files/... URL and metadata."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "prompt": {"type": "string", "description": "Detailed video motion prompt"},
                    "negative_prompt": {"type": "string", "description": "Optional negative prompt"},
                    "width": {"type": "integer", "description": "Video width (default 768)"},
                    "height": {"type": "integer", "description": "Video height (default 512)"},
                    "frames": {"type": "integer", "description": "Number of frames (default 16)"},
                    "fps": {"type": "integer", "description": "Frames per second (default 8)"},
                    "model": {"type": "string", "description": "Optional checkpoint/model override"},
                },
                "required": ["prompt"],
            },
        },
    },
]

WORKSPACE_TOOLS_SCHEMA: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "list_dir",
            "description": "List files and directories inside the active workspace.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Relative directory path (default '.')",
                    }
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a text file from the workspace with line numbers.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative file path"},
                    "start_line": {"type": "integer", "description": "1-based start line"},
                    "end_line": {"type": "integer", "description": "1-based inclusive end line"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Create or overwrite a file inside the workspace (automatically runs post-edit syntax/lint verification).",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative file path"},
                    "content": {"type": "string", "description": "Complete file contents"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_file",
            "description": "Surgically replace a target text block inside an existing workspace file (supports exact, trailing-whitespace, and indentation-flexible matching; automatically runs post-edit syntax/lint verification).",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative file path"},
                    "target": {"type": "string", "description": "Existing text block to replace"},
                    "replacement": {"type": "string", "description": "New replacement string"},
                    "start_line": {
                        "type": "integer",
                        "description": "Optional 1-based start line to restrict the search window",
                    },
                    "end_line": {
                        "type": "integer",
                        "description": "Optional 1-based inclusive end line to restrict the search window",
                    },
                    "replace_all": {
                        "type": "boolean",
                        "default": False,
                        "description": "If true, replace all matching occurrences instead of rejecting ambiguous matches",
                    },
                },
                "required": ["path", "target", "replacement"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "grep_search",
            "description": "Search for a text pattern across workspace files.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search string"},
                    "path": {"type": "string", "description": "Optional relative subdir"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": "Run a shell command inside the workspace (default 20s timeout; OS-sandboxed when available).",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Shell command to run"},
                    "cwd": {"type": "string", "description": "Optional relative working dir"},
                    "timeout_s": {
                        "type": "number",
                        "description": "Optional timeout in seconds (1-180, default 20). Use 60-120 for test/build commands.",
                    },
                },
                "required": ["command"],
            },
        },
    },
]

APPROVAL_REQUIRED_TOOLS = {
    "write_file",
    "edit_file",
    "run_command",
    "vault_write",
    "vault_add_todo",
}

VAULT_TOOLS_SCHEMA: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "vault_search",
            "description": "Search notes in the configured Obsidian-compatible Markdown Knowledge Vault.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search keywords"},
                    "limit": {"type": "integer", "description": "Max results (default 10)"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "vault_read",
            "description": "Read a Markdown note from the configured Knowledge Vault.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative note path (e.g. '20-Projects/Notes.md')"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "vault_write",
            "description": "Create or update a Markdown note in the Knowledge Vault (approval-gated, secret-scrubbed).",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative note path"},
                    "content": {"type": "string", "description": "Full Markdown note content"},
                    "overwrite": {"type": "boolean", "description": "Overwrite if exists (default true)"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "vault_add_todo",
            "description": "Append a `- [ ] ...` checklist item to a Knowledge Vault note (approval-gated, secret-scrubbed).",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative note path"},
                    "item": {"type": "string", "description": "Todo item text"},
                },
                "required": ["path", "item"],
            },
        },
    },
]

MCP_DISCOVERY_TOOLS_SCHEMA: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "suggest_mcp",
            "description": (
                "Search installed (including inactive) MCP servers and the live MCP Registry when a task "
                "would benefit from an external or specialized MCP tool. Renders an interactive card with "
                "Enable in Chat / Open in MCP Tab actions."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Capability or server keyword (e.g. 'postgres', 'github', 'playwright')",
                    },
                    "reason": {
                        "type": "string",
                        "description": "Concise explanation of how this MCP server helps the current task",
                    },
                },
                "required": ["query"],
            },
        },
    }
]

SKILL_DISCOVERY_TOOLS_SCHEMA: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "suggest_skill",
            "description": (
                "Search installed (including inactive) SKILL.md workflows and the skills.sh registry when "
                "a task would benefit from a specialized engineering skill. Renders an interactive card with "
                "Enable in Chat / Install in Skills Tab actions."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Workflow or technology keyword (e.g. 'nextjs', 'playwright', 'postgres')",
                    },
                    "reason": {
                        "type": "string",
                        "description": "Concise explanation of how this skill helps the current task",
                    },
                },
                "required": ["query"],
            },
        },
    }
]

SWARM_TOOLS_SCHEMA: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "spawn_agent",
            "description": (
                "Spawn an asynchronous worker agent in the active swarm run to execute a focused "
                "subtask in parallel (e.g. across cluster nodes). Returns the worker's agent_id immediately."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "role": {
                        "type": "string",
                        "description": "Short worker role label, e.g. 'Researcher', 'Coder', 'Verifier'",
                    },
                    "task": {
                        "type": "string",
                        "description": "Clear, self-contained task prompt and expected output for the worker",
                    },
                    "model": {
                        "type": "string",
                        "description": "Optional model or alias override (e.g. 'auto', 'fast', 'heavy'). Defaults to 'auto'.",
                    },
                    "node_id": {
                        "type": "string",
                        "description": "Optional target node ID (e.g. 'pc', 'mac') for tool/inference affinity.",
                    },
                    "readonly": {
                        "type": "boolean",
                        "description": "If true (default), worker cannot call write_file/edit_file/run_command.",
                    },
                    "depends_on": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional peer roles or agent IDs that must finish/wait before this worker starts.",
                    },
                    "keep_alive": {
                        "type": "boolean",
                        "description": "If true, worker transitions to 'waiting' after finishing so it can be steered via board @mentions or user messages.",
                    },
                    "workspace_mode": {
                        "type": "string",
                        "enum": ["shared", "worktree"],
                        "description": "Use 'worktree' for isolated git worktree editing without file collisions; 'shared' (default) uses advisory file locks.",
                    },
                },
                "required": ["role", "task"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "wait_agents",
            "description": (
                "Wait for spawned worker agents in the current swarm run to finish and return their results."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "agent_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional list of agent_ids to wait on; omit to wait for all active workers in the run.",
                    },
                    "timeout_s": {
                        "type": "number",
                        "description": "Maximum seconds to wait (default 180).",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_agents",
            "description": "List all worker agents in the current swarm run with their status, node, and step progress.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "cancel_agent",
            "description": "Cancel a queued or running worker agent in the current swarm run.",
            "parameters": {
                "type": "object",
                "properties": {
                    "agent_id": {"type": "string", "description": "ID of the worker agent to cancel"}
                },
                "required": ["agent_id"],
            },
        },
    },
]

