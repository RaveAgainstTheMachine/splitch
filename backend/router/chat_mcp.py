"""MCP JSON-RPC stdio/HTTP tool discovery & invocation helpers for Agent Chat."""

from __future__ import annotations

import json
import os
import secrets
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
from backend.shared.secrets import resolve_env_map, sign_tool_approval_ed25519
from backend.shared.security import sign_tool_approval
from backend.version import __version__ as VERSION

if TYPE_CHECKING:
    from backend.router.telemetry import ClusterState


def _mcp_approval_headers(
    cluster: ClusterState | None,
    payload: AgentMcpExecRequest,
    *,
    target_node_id: str = "",
) -> dict[str, str]:
    nonce = secrets.token_hex(8)
    headers: dict[str, str] = {
        "X-Splitch-Router-Approved": "1",
        "X-Splitch-Approval-Nonce": nonce,
    }
    node_tag = target_node_id.strip()
    if node_tag:
        headers["X-Splitch-Approval-Node"] = node_tag
    if cluster is None:
        return headers
    args = {
        "server_id": payload.server_id,
        "command": payload.command,
        "args": payload.args,
        "env": payload.env,
        "action": payload.action,
        "tool_name": payload.tool_name,
        "arguments": payload.arguments,
    }
    if cluster.router_private_key is not None:
        ts_hdr, sig_hdr = sign_tool_approval_ed25519(
            cluster.router_private_key,
            "mcp_execute",
            args,
            payload.workspace_subpath,
            nonce=nonce,
            target_node_id=node_tag,
        )
        headers["X-Splitch-Approval-Ts"] = ts_hdr
        headers["X-Splitch-Approval-Sig"] = sig_hdr
    elif cluster.agent_token:
        ts_hdr, sig_hdr = sign_tool_approval(
            cluster.agent_token,
            "mcp_execute",
            args,
            payload.workspace_subpath,
            nonce=nonce,
            target_node_id=node_tag,
        )
        headers["X-Splitch-Approval-Ts"] = ts_hdr
        headers["X-Splitch-Approval-Sig"] = sig_hdr
    return headers


def resolve_exec_node(cluster: ClusterState, requested_node_id: str) -> NodeStatus | None:
    """Resolve the workspace/MCP execution node.

    STRICT BINDING: when `requested_node_id` is explicitly set, NEVER silently fall back
    to another node if it is offline or unknown — return None so callers fail loudly.
    """
    req_id = (requested_node_id or "").strip()
    if req_id:
        node = cluster.nodes.get(req_id)
        if node is not None and node.online:
            return node
        return None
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
            headers = _mcp_approval_headers(
                cluster,
                payload,
                target_node_id=(
                    exec_node.telemetry.node_id
                    if exec_node.telemetry and exec_node.telemetry.node_id
                    else exec_node.node_id
                ),
            )
            if cluster is not None:
                r = await cluster.proxy_client.post(
                    f"{exec_node.agent_url}/mcp/execute",
                    json=payload.model_dump(),
                    headers=headers,
                    auth=cluster.agent_auth(),
                    timeout=25.0,
                )
            else:
                async with httpx.AsyncClient(timeout=25.0) as client:
                    r = await client.post(
                        f"{exec_node.agent_url}/mcp/execute",
                        json=payload.model_dump(),
                        headers=headers,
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
            headers = _mcp_approval_headers(
                cluster,
                payload,
                target_node_id=(
                    exec_node.telemetry.node_id
                    if exec_node.telemetry and exec_node.telemetry.node_id
                    else exec_node.node_id
                ),
            )
            if cluster is not None:
                r = await cluster.proxy_client.post(
                    f"{exec_node.agent_url}/mcp/execute",
                    json=payload.model_dump(),
                    headers=headers,
                    auth=cluster.agent_auth(),
                    timeout=10.0,
                )
            else:
                async with httpx.AsyncClient(timeout=10.0) as client:
                    r = await client.post(
                        f"{exec_node.agent_url}/mcp/execute",
                        json=payload.model_dump(),
                        headers=headers,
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
