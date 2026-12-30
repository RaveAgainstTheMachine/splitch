"""Shared stdio MCP JSON-RPC helpers used by both router and node agents."""

from __future__ import annotations

import asyncio
import contextlib
import json
from pathlib import Path
from typing import Any

_DANGEROUS_MCP_ENV_PREFIXES = ("LD_", "DYLD_", "PYTHON", "BASH_FUNC_")
_DANGEROUS_MCP_ENV_KEYS = {
    "PATH",
    "NODE_OPTIONS",
    "ENV",
    "BASH_ENV",
    "CDPATH",
    "IFS",
    "SHELLOPTS",
    "BASHOPTS",
    "PERL5OPT",
    "RUBYOPT",
    "SPLITCH_AGENT_TOKEN",
    "SPLITCH_API_KEY",
}


def _is_safe_mcp_env_key(key: str) -> bool:
    upper = key.strip().upper()
    if not upper or upper in _DANGEROUS_MCP_ENV_KEYS:
        return False
    return not upper.startswith(_DANGEROUS_MCP_ENV_PREFIXES)


def build_stdio_mcp_env(
    extra_env: dict[str, str] | None,
    workspace_root: str,
    workspace_subpath: str = "",
) -> tuple[dict[str, str], Path | None]:
    """Build scrubbed subprocess env (with GRAPHIFY_WORKSPACE) and resolved workspace cwd."""
    from backend.agent.tools import build_scrubbed_sandbox_env

    env = build_scrubbed_sandbox_env()
    base = Path(workspace_root or str(Path.home())).expanduser().resolve()
    resolved_ws: Path | None = base if base.is_dir() else None
    if workspace_subpath:
        env["SPLITCH_WORKSPACE_SUBPATH"] = workspace_subpath
        candidate = (base / workspace_subpath.lstrip("/")).resolve()
        if candidate.is_relative_to(base):
            env["GRAPHIFY_WORKSPACE"] = str(candidate)
            if candidate.is_dir():
                resolved_ws = candidate
    elif resolved_ws is not None:
        env["GRAPHIFY_WORKSPACE"] = str(resolved_ws)
    if extra_env:
        for k, v in extra_env.items():
            if _is_safe_mcp_env_key(k):
                env[k] = v
    return env, resolved_ws


async def _stdio_handshake(
    proc: asyncio.subprocess.Process,
    *,
    client_version: str,
) -> None:
    assert proc.stdin is not None and proc.stdout is not None
    init = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "splitch-chat", "version": client_version},
        },
    }
    proc.stdin.write((json.dumps(init) + "\n").encode("utf-8"))
    await proc.stdin.drain()
    for _ in range(20):
        line = await proc.stdout.readline()
        if not line:
            break
        with contextlib.suppress(ValueError):
            if json.loads(line.decode("utf-8", errors="replace")).get("id") == 1:
                break
    proc.stdin.write(
        (json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n").encode(
            "utf-8"
        )
    )


async def run_stdio_mcp_call(
    command: str,
    args: list[str],
    env: dict[str, str],
    tool_name: str,
    arguments: dict[str, Any],
    *,
    client_version: str,
    cwd: Path | None = None,
    timeout_s: float = 20.0,
) -> str:
    """Spawn a stdio MCP server, run initialize + tools/call, and return text output."""
    if not command:
        return "MCP server missing command"
    proc: asyncio.subprocess.Process | None = None
    from backend.shared.subproc import win_async_subprocess_kwargs

    try:
        proc = await asyncio.create_subprocess_exec(
            command,
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=env,
            cwd=str(cwd) if cwd is not None else None,
            limit=4 * 1024 * 1024,
            **win_async_subprocess_kwargs(),
        )
        assert proc.stdin is not None and proc.stdout is not None

        async def _run() -> str:
            await _stdio_handshake(proc, client_version=client_version)
            call_msg = {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": arguments},
            }
            proc.stdin.write((json.dumps(call_msg) + "\n").encode("utf-8"))
            await proc.stdin.drain()
            for _ in range(30):
                line = await proc.stdout.readline()
                if not line:
                    break
                with contextlib.suppress(ValueError):
                    msg = json.loads(line.decode("utf-8", errors="replace"))
                    if msg.get("id") == 2:
                        res = msg.get("result") or msg.get("error") or {}
                        parts = res.get("content") if isinstance(res, dict) else None
                        if isinstance(parts, list):
                            return "\n".join(
                                str(p.get("text", p)) for p in parts if isinstance(p, dict)
                            )
                        return json.dumps(res)[:10_000]
            return "MCP server returned no tools/call response"

        return await asyncio.wait_for(_run(), timeout=timeout_s)
    except (FileNotFoundError, TimeoutError, OSError, ValueError) as exc:
        return f"MCP error: {exc}"
    finally:
        if proc is not None and proc.returncode is None:
            proc.terminate()
            with contextlib.suppress(TimeoutError, ProcessLookupError):
                await asyncio.wait_for(proc.wait(), timeout=2.0)


async def run_stdio_mcp_list_tools(
    command: str,
    args: list[str],
    env: dict[str, str],
    server_id: str,
    *,
    client_version: str,
    cwd: Path | None = None,
    timeout_s: float = 6.0,
) -> list[dict[str, Any]]:
    """Spawn a stdio MCP server, run initialize + tools/list, and return OpenAI tool schemas."""
    if not command:
        return []
    proc: asyncio.subprocess.Process | None = None
    from backend.shared.subproc import win_async_subprocess_kwargs

    try:
        proc = await asyncio.create_subprocess_exec(
            command,
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=env,
            cwd=str(cwd) if cwd is not None else None,
            limit=4 * 1024 * 1024,
            **win_async_subprocess_kwargs(),
        )
        assert proc.stdin is not None and proc.stdout is not None

        async def _discover() -> list[dict[str, Any]]:
            await _stdio_handshake(proc, client_version=client_version)
            proc.stdin.write(
                (
                    json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
                    + "\n"
                ).encode("utf-8")
            )
            await proc.stdin.drain()
            for _ in range(25):
                line = await proc.stdout.readline()
                if not line:
                    break
                with contextlib.suppress(ValueError):
                    msg = json.loads(line.decode("utf-8", errors="replace"))
                    if msg.get("id") == 2 and "result" in msg:
                        tools = msg["result"].get("tools") or []
                        return [
                            {
                                "type": "function",
                                "function": {
                                    "name": f"mcp__{server_id}__{t['name']}",
                                    "description": f"[MCP:{server_id}] {t.get('description', '')}",
                                    "parameters": t.get(
                                        "inputSchema", {"type": "object", "properties": {}}
                                    ),
                                },
                            }
                            for t in tools
                            if isinstance(t, dict) and t.get("name")
                        ]
            return []

        return await asyncio.wait_for(_discover(), timeout=timeout_s)
    except (FileNotFoundError, TimeoutError, OSError):
        return []
    finally:
        if proc is not None and proc.returncode is None:
            proc.terminate()
            with contextlib.suppress(TimeoutError, ProcessLookupError):
                await asyncio.wait_for(proc.wait(), timeout=2.0)
