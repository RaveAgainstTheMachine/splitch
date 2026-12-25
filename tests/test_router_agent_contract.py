"""Permanent Starlette Route.matches() contract test verifying zero phantom router -> agent routes.

Scans every `backend/router/*.py` module via AST for:
  1. Direct HTTP client calls (`client.get/post/put/delete/patch/stream/request`) targeting
     `agent_url` / `node_url` f-strings (or variables assigned from them).
  2. Proxy helper calls (`_proxy_agent`, `_proxy_node_post`, `_call_worker_agent_system`,
     `_proxy_get`, `_proxy_post`, `_proxy_node`, `_call_agent`) passing literal agent paths.
  3. Agent media/inference proxy base URLs (`/strata/proxy{endpoint}`, `/mlx/proxy{endpoint}`,
     `/media/proxy`, `/jeveration/proxy`).

Every discovered `(method, path)` is verified against the real `backend.agent.main.app.router.routes`
using Starlette's `route.matches(scope)` (`Match.FULL`).
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from starlette.routing import Match

from backend.agent import main as agent_main

ROUTER_DIR = Path(__file__).resolve().parents[1] / "backend" / "router"

PROXY_HELPER_METHODS: dict[str, str] = {
    "_proxy_agent": "ARG1",
    "_proxy_node_post": "POST",
    "_call_worker_agent_system": "POST",
    "_proxy_get": "GET",
    "_proxy_post": "POST",
    "_proxy_node": "ANY",
    "_call_agent": "ANY",
}

KNOWN_PROXY_ENDPOINT_TEMPLATES: dict[str, tuple[str, ...]] = {
    "/strata/proxy{endpoint}": ("GET", "POST"),
    "/mlx/proxy{endpoint}": ("GET", "POST"),
}

KNOWN_PROXY_BASE_SUFFIXES: dict[str, str] = {
    "/media/proxy": "/v1/images/generations",
    "/jeveration/proxy": "/v1/text-to-image",
}


def _joined_str_template(node: ast.JoinedStr) -> str:
    parts: list[str] = []
    for val in node.values:
        if isinstance(val, ast.Constant):
            parts.append(str(val.value))
        elif isinstance(val, ast.FormattedValue):
            parts.append("{" + ast.unparse(val.value) + "}")
    return "".join(parts)


def _extract_agent_path(template: str) -> str | None:
    match = re.match(r"^\{[^}]*(?:agent_url|node_url)[^}]*\}(/.*)$", template)
    if not match:
        return None
    return match.group(1).split("?", 1)[0]


def discover_router_agent_calls(router_dir: Path = ROUTER_DIR) -> list[tuple[str, int, str, str]]:
    """Return list of `(file_rel, lineno, method, agent_path)` across `backend/router/*.py`."""
    discovered: list[tuple[str, int, str, str]] = []

    for py_file in sorted(router_dir.glob("*.py")):
        src = py_file.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(py_file))
        rel_name = py_file.name

        var_paths: dict[str, str] = {}
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
            ):
                var_name = node.targets[0].id
                if isinstance(node.value, ast.JoinedStr):
                    p = _extract_agent_path(_joined_str_template(node.value))
                    if p:
                        var_paths[var_name] = p
                elif isinstance(node.value, ast.IfExp):
                    for branch in (node.value.body, node.value.orelse):
                        if isinstance(branch, ast.JoinedStr):
                            p = _extract_agent_path(_joined_str_template(branch))
                            if p:
                                var_paths.setdefault(var_name, p)

        for node in ast.walk(tree):
            if isinstance(node, ast.JoinedStr):
                p = _extract_agent_path(_joined_str_template(node))
                if p in KNOWN_PROXY_ENDPOINT_TEMPLATES:
                    for proxy_method in KNOWN_PROXY_ENDPOINT_TEMPLATES[p]:
                        discovered.append((rel_name, node.lineno, proxy_method, p))
                elif p in KNOWN_PROXY_BASE_SUFFIXES:
                    discovered.append(
                        (rel_name, node.lineno, "POST", p + KNOWN_PROXY_BASE_SUFFIXES[p])
                    )

            if not isinstance(node, ast.Call):
                continue
            func = node.func

            # 1. Direct httpx client calls: client.get/post/put/delete/patch/stream/request(...)
            if isinstance(func, ast.Attribute) and func.attr in (
                "get",
                "post",
                "put",
                "delete",
                "patch",
                "stream",
                "request",
            ):
                http_method = func.attr.upper()
                url_arg: ast.expr | None = None
                if func.attr in ("stream", "request"):
                    if len(node.args) >= 2:
                        if isinstance(node.args[0], ast.Constant) and isinstance(
                            node.args[0].value, str
                        ):
                            http_method = node.args[0].value.upper()
                        else:
                            http_method = "ANY"
                        url_arg = node.args[1]
                elif node.args:
                    url_arg = node.args[0]

                if url_arg is not None:
                    path: str | None = None
                    if isinstance(url_arg, ast.JoinedStr):
                        path = _extract_agent_path(_joined_str_template(url_arg))
                    elif isinstance(url_arg, ast.Name) and url_arg.id in var_paths:
                        path = var_paths[url_arg.id]
                    if path:
                        discovered.append((rel_name, node.lineno, http_method, path))

            # 2. Proxy helper calls passing literal agent_path strings
            helper_name = (
                func.id
                if isinstance(func, ast.Name)
                else (func.attr if isinstance(func, ast.Attribute) else None)
            )
            if helper_name in PROXY_HELPER_METHODS:
                if helper_name == "_proxy_agent" and len(node.args) >= 3:
                    if (
                        isinstance(node.args[1], ast.Constant)
                        and isinstance(node.args[1].value, str)
                        and isinstance(node.args[2], ast.Constant)
                        and isinstance(node.args[2].value, str)
                    ):
                        discovered.append(
                            (
                                rel_name,
                                node.lineno,
                                node.args[1].value.upper(),
                                node.args[2].value,
                            )
                        )
                else:
                    method = PROXY_HELPER_METHODS[helper_name]
                    for arg in node.args:
                        if (
                            isinstance(arg, ast.Constant)
                            and isinstance(arg.value, str)
                            and arg.value.startswith("/")
                        ):
                            discovered.append((rel_name, node.lineno, method, arg.value))
                            break

    return discovered


def _materialize_agent_path(raw_path: str) -> str:
    if raw_path in KNOWN_PROXY_ENDPOINT_TEMPLATES:
        return raw_path.replace("{endpoint}", "/v1/models")
    path = re.sub(r"\{action\}", "unload", raw_path)
    return re.sub(r"\{[^}]+\}", "test-id", path)


def matches_agent_route(method: str, raw_path: str) -> bool:
    """Verify `(method, raw_path)` resolves to Match.FULL on `backend.agent.main.app`."""
    path = _materialize_agent_path(raw_path)
    methods_to_check = (
        ["GET", "POST", "PUT", "DELETE", "PATCH"] if method == "ANY" else [method.upper()]
    )
    for http_method in methods_to_check:
        scope = {"type": "http", "method": http_method, "path": path, "root_path": ""}
        for route in agent_main.app.router.routes:
            match, _ = route.matches(scope)
            if match == Match.FULL:
                return True
    return False


def test_router_agent_contract_zero_phantom_routes() -> None:
    calls = discover_router_agent_calls()
    distinct_calls = sorted({(method, path) for _, _, method, path in calls})

    assert len(distinct_calls) >= 30, (
        f"Expected at least 30 distinct router -> agent calls, found {len(distinct_calls)}"
    )

    phantom: list[tuple[str, int, str, str]] = [
        (fname, lineno, method, path)
        for fname, lineno, method, path in calls
        if not matches_agent_route(method, path)
    ]
    assert not phantom, (
        "Phantom router -> agent routes detected (no Match.FULL on backend.agent.main:app):\n"
        + "\n".join(f"  {f}:{ln} {m} {p}" for f, ln, m, p in phantom)
    )


def test_router_agent_matcher_failure_injection_and_parameterized_routes() -> None:
    # Known phantom route must be rejected
    assert matches_agent_route("POST", "/workspace/run_command") is False
    # Wrong HTTP method on a real route must be rejected
    assert matches_agent_route("DELETE", "/health") is False
    # Parameterized route substitution must match real FastAPI APIRoute
    assert matches_agent_route("POST", "/models/unload") is True
    assert matches_agent_route("POST", "/models/{action}") is True
    assert matches_agent_route("DELETE", "/workspace/worktree/{ag.id}") is True
    # Mounted proxy sub-routes must match
    assert matches_agent_route("GET", "/strata/proxy{endpoint}") is True
    assert matches_agent_route("POST", "/mlx/proxy{endpoint}") is True
