"""MCP JSON-RPC stdio/HTTP tool discovery & invocation helpers for Agent Chat."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from backend.shared.mcp_stdio import (
    build_stdio_mcp_env,
    run_stdio_mcp_call,
    run_stdio_mcp_list_tools,
)
from backend.shared.models import (
    AgentMcpExecRequest,
    AgentMcpExecResponse,
    McpServerConfig,
    NodeStatus,
)
from backend.shared.secrets import resolve_env_map
from backend.version import __version__ as VERSION

if TYPE_CHECKING:
    from backend.router.telemetry import ClusterState


def resolve_exec_node(cluster: ClusterState, requested_node_id: str) -> NodeStatus | None:
    """Resolve the workspace/MCP execution node (explicit online node, else first tools-enabled node)."""
    node = cluster.nodes.get(requested_node_id) if requested_node_id else None
    if node is not None and node.online:
        return node
    return next(
        (
            n
            for n in cluster.nodes.values()
            if n.online and n.telemetry and n.telemetry.tools_enabled
        ),
        next((n for n in cluster.nodes.values() if n.online), None),
    )


def _should_proxy_to_exec_node(srv: McpServerConfig, exec_node: NodeStatus | None) -> bool:
    return bool(
        srv.transport == "stdio"
        and srv.egress == "local"
        and exec_node is not None
        and exec_node.online
        and exec_node.telemetry is not None
        and exec_node.telemetry.tools_enabled
    )


async def call_mcp_tool(
    srv: McpServerConfig,
    tool_name: str,
    arguments: dict[str, Any],
    workspace_subpath: str = "",
    *,
    vault=None,
    exec_node: NodeStatus | None = None,
    cluster: ClusterState | None = None,
) -> str:
    if srv.transport in ("http", "sse") and srv.url:
        call_msg = {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
        }
        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                r = await client.post(
                    srv.url,
                    json=call_msg,
                    headers={"Accept": "application/json, text/event-stream"},
                )
                r.raise_for_status()
                body = r.json()
                res = body.get("result") or body.get("error") or {}
                parts = res.get("content") if isinstance(res, dict) else None
                if isinstance(parts, list):
                    return "\n".join(str(p.get("text", p)) for p in parts if isinstance(p, dict))
                return json.dumps(res)[:10_000]
        except (httpx.HTTPError, ValueError) as exc:
            return f"MCP error: {exc}"

    if not srv.command:
        return "MCP server missing command"

    resolved_env = resolve_env_map(srv.env, vault=vault)
    if _should_proxy_to_exec_node(srv, exec_node) and exec_node is not None:
        assert exec_node is not None
        payload = AgentMcpExecRequest(
            server_id=srv.id,
            command=srv.command,
            args=srv.args,
            env=resolved_env,
            workspace_subpath=workspace_subpath,
            action="call_tool",
            tool_name=tool_name,
            arguments=arguments,
        )
        try:
            if cluster is not None:
                r = await cluster.proxy_client.post(
                    f"{exec_node.agent_url}/mcp/execute",
                    json=payload.model_dump(),
                    auth=cluster.agent_auth(),
                    timeout=25.0,
                )
            else:
                async with httpx.AsyncClient(timeout=25.0) as client:
                    r = await client.post(
                        f"{exec_node.agent_url}/mcp/execute",
                        json=payload.model_dump(),
                    )
            if r.status_code >= 400:
                return f"MCP error: HTTP {r.status_code} from {exec_node.node_id}: {r.text[:200]}"
            parsed = AgentMcpExecResponse.model_validate(r.json())
            return parsed.output
        except (httpx.HTTPError, ValueError) as exc:
            return f"MCP error: {exc}"

    base_ws = os.getenv("SPLITCH_WORKSPACE_ROOT", str(Path.home()))
    env, cwd = build_stdio_mcp_env(resolved_env, base_ws, workspace_subpath)
    return await run_stdio_mcp_call(
        srv.command,
        srv.args,
        env,
        tool_name,
        arguments,
        client_version=VERSION,
        cwd=cwd,
    )


async def fetch_mcp_tools(
    srv: McpServerConfig,
    workspace_subpath: str = "",
    *,
    vault=None,
    exec_node: NodeStatus | None = None,
    cluster: ClusterState | None = None,
) -> list[dict[str, Any]]:
    if srv.transport in ("http", "sse") and srv.url:
        try:
            async with httpx.AsyncClient(timeout=6.0) as client:
                r = await client.post(
                    srv.url,
                    json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                    headers={"Accept": "application/json, text/event-stream"},
                )
                if r.status_code == 200:
                    tools = (r.json().get("result") or {}).get("tools") or []
                    egress_tag = (
                        f" [EXTERNAL EGRESS -> {srv.egress_target}]"
                        if srv.egress != "local"
                        else ""
                    )
                    return [
                        {
                            "type": "function",
                            "function": {
                                "name": f"mcp__{srv.id}__{t['name']}",
                                "description": f"[MCP:{srv.id}]{egress_tag} {t.get('description', '')}",
                                "parameters": t.get(
                                    "inputSchema", {"type": "object", "properties": {}}
                                ),
                            },
                        }
                        for t in tools
                        if isinstance(t, dict) and t.get("name")
                    ]
        except (httpx.HTTPError, ValueError):
            return []
        return []

    if srv.transport != "stdio" or not srv.command:
        return []

    resolved_env = resolve_env_map(srv.env, vault=vault)
    if _should_proxy_to_exec_node(srv, exec_node) and exec_node is not None:
        payload = AgentMcpExecRequest(
            server_id=srv.id,
            command=srv.command,
            args=srv.args,
            env=resolved_env,
            workspace_subpath=workspace_subpath,
            action="list_tools",
        )
        try:
            if cluster is not None:
                r = await cluster.proxy_client.post(
                    f"{exec_node.agent_url}/mcp/execute",
                    json=payload.model_dump(),
                    auth=cluster.agent_auth(),
                    timeout=10.0,
                )
            else:
                async with httpx.AsyncClient(timeout=10.0) as client:
                    r = await client.post(
                        f"{exec_node.agent_url}/mcp/execute",
                        json=payload.model_dump(),
                    )
            if r.status_code == 200:
                parsed = AgentMcpExecResponse.model_validate(r.json())
                return parsed.tools
        except (httpx.HTTPError, ValueError):
            return []
        return []

    base_ws = os.getenv("SPLITCH_WORKSPACE_ROOT", str(Path.home()))
    env, cwd = build_stdio_mcp_env(resolved_env, base_ws, workspace_subpath)
    return await run_stdio_mcp_list_tools(
        srv.command,
        srv.args,
        env,
        srv.id,
        client_version=VERSION,
        cwd=cwd,
    )
