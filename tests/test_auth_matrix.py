"""Table-driven route-sweep, HTTP auth-matrix, and WebSocket auth security tests."""

from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient
from starlette.routing import Route
from starlette.websockets import WebSocketDisconnect

from backend.router import app as router_mod

_PUBLIC_HTTP_ALLOWLIST = {
    "/",
    "/health",
    "/favicon.ico",
    "/favicon.svg",
    "/apple-touch-icon.png",
    "/manifest.webmanifest",
    "/icons",
    "/theme-init.js",
    "/sw.js",
    "/api/auth/status",
    "/api/auth/login",
    "/api/auth/logout",
    "/{full_path:path}",
}

_PATH_PARAM_RE = re.compile(r"\{[^}]+\}")


def test_unauthenticated_sweep_every_mounted_http_route_requires_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hit every mounted HTTP route unauthenticated with API_KEY set and assert 401 unless allowlisted."""
    monkeypatch.setattr(router_mod, "API_KEY", "sweep-secret-key-123")
    monkeypatch.setattr(router_mod, "API_KEY_HASH", "")

    checked = 0
    failures: list[str] = []
    with TestClient(router_mod.app, base_url="http://127.0.0.1:8080") as client:
        for route in router_mod.app.routes:
            if not isinstance(route, Route):
                continue
            raw_path = route.path
            if raw_path in _PUBLIC_HTTP_ALLOWLIST:
                continue
            concrete_path = _PATH_PARAM_RE.sub("test-id", raw_path)
            for method in sorted(route.methods or ()):
                if method in ("HEAD", "OPTIONS"):
                    continue
                checked += 1
                resp = client.request(method, concrete_path)
                if resp.status_code != 401:
                    failures.append(f"{method} {raw_path} -> HTTP {resp.status_code}")

    assert checked >= 30, f"Expected broad route sweep, only checked {checked}"
    assert failures == [], f"Protected routes returned non-401 without auth: {failures}"


@pytest.mark.parametrize(
    ("method", "path", "route_class"),
    [
        ("GET", "/health", "public"),
        ("GET", "/api/auth/status", "public"),
        ("GET", "/api/status", "protected_read"),
        ("GET", "/api/aliases", "protected_read"),
        ("GET", "/v1/models", "protected_read"),
        ("GET", "/metrics", "protected_read"),
        ("GET", "/openapi.json", "protected_read"),
        ("GET", "/docs", "protected_read"),
        ("GET", "/redoc", "protected_read"),
        ("POST", "/api/control", "protected_write"),
        ("POST", "/api/aliases/recompute", "protected_write"),
    ],
)
def test_auth_matrix_route_classes_vs_auth_methods(
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    path: str,
    route_class: str,
) -> None:
    secret = "matrix-test-api-key-999"
    monkeypatch.setattr(router_mod, "API_KEY", secret)
    monkeypatch.setattr(router_mod, "API_KEY_HASH", "")
    session_tok = router_mod._issue_session_token()
    expired_tok = router_mod._issue_session_token()
    router_mod._SESSION_TOKENS[expired_tok] = 1.0

    payload = {"gaming_mode": False} if path == "/api/control" else None

    try:
        with TestClient(router_mod.app, base_url="http://127.0.0.1:8080") as client:
            # 1. Unauthenticated
            r_none = client.request(method, path, json=payload)
            if route_class == "public":
                assert r_none.status_code == 200
            else:
                assert r_none.status_code == 401

            # 2. Invalid Bearer
            r_bad = client.request(
                method, path, headers={"Authorization": "Bearer wrong-key"}, json=payload
            )
            if route_class == "public":
                assert r_bad.status_code == 200
            else:
                assert r_bad.status_code == 401

            # 3. Valid Bearer API key
            r_bearer = client.request(
                method, path, headers={"Authorization": f"Bearer {secret}"}, json=payload
            )
            assert r_bearer.status_code == 200

            # 4. Valid X-API-Key header
            r_xkey = client.request(
                method, path, headers={"X-API-Key": secret}, json=payload
            )
            assert r_xkey.status_code == 200

            # 5. Expired session cookie
            r_exp = client.request(
                method,
                path,
                headers={"Cookie": f"{router_mod.SESSION_COOKIE_NAME}={expired_tok}"},
                json=payload,
            )
            if route_class == "public":
                assert r_exp.status_code == 200
            else:
                assert r_exp.status_code == 401

            # 6. Valid session cookie + same-origin Origin
            r_cookie_ok = client.request(
                method,
                path,
                headers={
                    "Cookie": f"{router_mod.SESSION_COOKIE_NAME}={session_tok}",
                    "Origin": "http://127.0.0.1:8080",
                },
                json=payload,
            )
            assert r_cookie_ok.status_code == 200

            # 7. Valid session cookie + evil cross-origin Origin
            r_cookie_evil = client.request(
                method,
                path,
                headers={
                    "Cookie": f"{router_mod.SESSION_COOKIE_NAME}={session_tok}",
                    "Origin": "https://evil.example",
                },
                json=payload,
            )
            if route_class == "protected_write":
                assert r_cookie_evil.status_code == 403
            else:
                assert r_cookie_evil.status_code == 200

            # 8. Valid session cookie + unconfigured localhost port
            r_cookie_loopback = client.request(
                method,
                path,
                headers={
                    "Cookie": f"{router_mod.SESSION_COOKIE_NAME}={session_tok}",
                    "Origin": "http://127.0.0.1:59999",
                },
                json=payload,
            )
            if route_class == "protected_write":
                assert r_cookie_loopback.status_code == 403
            else:
                assert r_cookie_loopback.status_code == 200
    finally:
        router_mod._SESSION_TOKENS.pop(session_tok, None)
        router_mod._SESSION_TOKENS.pop(expired_tok, None)


@pytest.mark.parametrize("ws_path", ["/ws/status", "/ws/swarm/test-run"])
def test_websocket_auth_matrix(
    monkeypatch: pytest.MonkeyPatch,
    ws_path: str,
) -> None:
    """Verify WebSocket endpoints enforce auth and Origin checks with close code 1008."""
    secret = "ws-matrix-secret-777"
    monkeypatch.setattr(router_mod, "API_KEY", secret)
    monkeypatch.setattr(router_mod, "API_KEY_HASH", "")
    session_tok = router_mod._issue_session_token()

    try:
        with TestClient(router_mod.app, base_url="http://127.0.0.1:8080") as client:
            # 1. Unauthenticated -> rejected with 1008
            with (
                pytest.raises(WebSocketDisconnect) as exc_none,
                client.websocket_connect(ws_path, headers={"Origin": "http://127.0.0.1:8080"}),
            ):
                pass
            assert exc_none.value.code == 1008

            # 2. Invalid session cookie -> rejected with 1008
            with (
                pytest.raises(WebSocketDisconnect) as exc_bad,
                client.websocket_connect(
                    ws_path,
                    headers={
                        "Origin": "http://127.0.0.1:8080",
                        "Cookie": f"{router_mod.SESSION_COOKIE_NAME}=bogus-token",
                    },
                ),
            ):
                pass
            assert exc_bad.value.code == 1008

            # 3. Valid cookie + evil Origin -> rejected with 1008
            with (
                pytest.raises(WebSocketDisconnect) as exc_origin,
                client.websocket_connect(
                    ws_path,
                    headers={
                        "Origin": "https://evil.example",
                        "Cookie": f"{router_mod.SESSION_COOKIE_NAME}={session_tok}",
                    },
                ),
            ):
                pass
            assert exc_origin.value.code == 1008

            # 4. Valid cookie + same-origin Origin -> accepted & receives snapshot
            with client.websocket_connect(
                ws_path,
                headers={
                    "Host": "127.0.0.1:8080",
                    "Origin": "http://127.0.0.1:8080",
                    "Cookie": f"{router_mod.SESSION_COOKIE_NAME}={session_tok}",
                },
            ) as ws:
                data = ws.receive_json()
                assert isinstance(data, dict)

            # 5. Valid Authorization: Bearer header + same-origin Origin -> accepted
            with client.websocket_connect(
                ws_path,
                headers={
                    "Host": "127.0.0.1:8080",
                    "Origin": "http://127.0.0.1:8080",
                    "Authorization": f"Bearer {secret}",
                },
            ) as ws:
                data = ws.receive_json()
                assert isinstance(data, dict)

            # 6. Valid X-API-Key header + same-origin Origin -> accepted
            with client.websocket_connect(
                ws_path,
                headers={
                    "Host": "127.0.0.1:8080",
                    "Origin": "http://127.0.0.1:8080",
                    "X-API-Key": secret,
                },
            ) as ws:
                data = ws.receive_json()
                assert isinstance(data, dict)

            # 7. Valid query ?token= (legacy fallback) + same-origin Origin -> accepted
            with client.websocket_connect(
                f"{ws_path}?token={secret}",
                headers={
                    "Host": "127.0.0.1:8080",
                    "Origin": "http://127.0.0.1:8080",
                },
            ) as ws:
                data = ws.receive_json()
                assert isinstance(data, dict)
    finally:
        router_mod._SESSION_TOKENS.pop(session_tok, None)


@pytest.mark.parametrize("unknown_path", ["/api/does-not-exist", "/v1/does-not-exist"])
def test_unknown_api_and_v1_paths_never_fall_through_to_spa(
    monkeypatch: pytest.MonkeyPatch,
    unknown_path: str,
) -> None:
    """Unknown /api/* and /v1/* paths must return 401 (unauth) or 404 JSON (auth), never SPA HTML."""
    secret = "spa-guard-secret-555"
    monkeypatch.setattr(router_mod, "API_KEY", secret)
    monkeypatch.setattr(router_mod, "API_KEY_HASH", "")

    with TestClient(router_mod.app, base_url="http://127.0.0.1:8080") as client:
        r_unauth = client.get(unknown_path)
        assert r_unauth.status_code == 401
        assert "text/html" not in r_unauth.headers.get("content-type", "")

        r_auth = client.get(unknown_path, headers={"Authorization": f"Bearer {secret}"})
        assert r_auth.status_code == 404
        assert "text/html" not in r_auth.headers.get("content-type", "")
