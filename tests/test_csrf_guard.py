"""CSRF / ambient-authority sweep: no state-changing route may accept a cross-origin browser request.

Covers both keyless loopback ("open") and cookie-authenticated sessions across every mutating
operation in the OpenAPI schema and mounted Starlette routes.
"""

from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient
from starlette.routing import Route

from backend.router import app as router_mod

_PATH_PARAM_RE = re.compile(r"\{[^}]+\}")
_MUTATING = {"POST", "PUT", "PATCH", "DELETE"}
_BASE = "http://127.0.0.1:8080"
_EVIL = {"Origin": "https://evil.example"}
_CSRF_DETAILS = (
    "Cross-origin mutation blocked",
    "Cross-site mutation blocked",
    "Unsupported content type",
)


def _mutating_routes() -> list[tuple[str, str]]:
    """Every mutating operation in the OpenAPI schema plus any extra mounted Route."""
    found: set[tuple[str, str]] = set()
    for path, ops in router_mod.app.openapi().get("paths", {}).items():
        if not path.startswith(("/api/", "/v1/")) and path != "/infill":
            continue
        for method in ops:
            if method.upper() in _MUTATING:
                found.add((method.upper(), _PATH_PARAM_RE.sub("test-id", path)))
    for route in router_mod.app.routes:
        if isinstance(route, Route) and (
            route.path.startswith(("/api/", "/v1/")) or route.path == "/infill"
        ):
            for method in (route.methods or set()) & _MUTATING:
                found.add((method, _PATH_PARAM_RE.sub("test-id", route.path)))
    return sorted(found)


def _is_csrf_block(resp) -> bool:
    return resp.status_code in (403, 415) and any(d in resp.text for d in _CSRF_DETAILS)


@pytest.fixture
def keyless(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(router_mod, "API_KEY", "")
    monkeypatch.setattr(router_mod, "API_KEY_HASH", "")
    with TestClient(router_mod.app, base_url=_BASE) as client:
        yield client


def test_sweep_foreign_origin_blocked_on_every_mutating_route_keyless(keyless) -> None:
    routes = _mutating_routes()
    assert len(routes) >= 40, f"sweep too small: {len(routes)}"
    leaks = []
    for method, path in routes:
        r = keyless.request(
            method, path, headers={**_EVIL, "Content-Type": "application/json"}, content="{}"
        )
        if not _is_csrf_block(r):
            leaks.append(f"{method} {path} -> {r.status_code}")
    assert leaks == [], f"cross-origin mutation accepted: {leaks}"


def test_sweep_cross_site_fetch_metadata_without_origin_blocked(keyless) -> None:
    leaks = []
    for method, path in _mutating_routes():
        r = keyless.request(method, path, headers={"Sec-Fetch-Site": "cross-site"})
        if not _is_csrf_block(r):
            leaks.append(f"{method} {path} -> {r.status_code}")
    assert leaks == [], f"cross-site mutation accepted: {leaks}"


@pytest.mark.parametrize(
    "ctype",
    [
        "text/plain",
        "text/plain;charset=UTF-8",
        "application/x-www-form-urlencoded",
        "multipart/form-data; boundary=----splitch",
    ],
)
def test_browser_simple_content_types_rejected_even_without_origin(keyless, ctype: str) -> None:
    r = keyless.post("/v1/chat/completions", headers={"Content-Type": ctype}, content="{}")
    assert r.status_code == 403 and "content type" in r.text.lower()


def test_same_origin_and_non_browser_clients_still_work(keyless) -> None:
    assert keyless.post("/api/auth/logout", headers={"Origin": _BASE}).status_code == 200
    assert keyless.post("/api/auth/logout").status_code == 200
    r = keyless.post("/api/auth/logout", headers={"Sec-Fetch-Site": "same-origin"})
    assert r.status_code == 200


def test_opaque_null_origin_blocked(keyless) -> None:
    r = keyless.post("/api/auth/logout", headers={"Origin": "null"})
    assert r.status_code == 403


def test_cookie_session_foreign_origin_blocked_on_every_mutating_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(router_mod, "API_KEY", "csrf-sweep-key")
    monkeypatch.setattr(router_mod, "API_KEY_HASH", "")
    with TestClient(router_mod.app, base_url=_BASE) as client:
        assert client.post("/api/auth/login", json={"api_key": "csrf-sweep-key"}).status_code == 200
        leaks = []
        for method, path in _mutating_routes():
            if path == "/api/auth/login":
                continue
            r = client.request(
                method, path, headers={**_EVIL, "Content-Type": "application/json"}, content="{}"
            )
            if not _is_csrf_block(r):
                leaks.append(f"{method} {path} -> {r.status_code}")
        assert leaks == [], f"cookie session accepted cross-origin mutation: {leaks}"


def test_bearer_header_auth_exempt_from_browser_csrf(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(router_mod, "API_KEY", "csrf-bearer-key")
    monkeypatch.setattr(router_mod, "API_KEY_HASH", "")
    with TestClient(router_mod.app, base_url=_BASE) as client:
        r = client.post(
            "/api/auth/logout",
            headers={
                "Authorization": "Bearer csrf-bearer-key",
                **_EVIL,
                "Content-Type": "application/json",
            },
            content="{}",
        )
        assert r.status_code == 200
