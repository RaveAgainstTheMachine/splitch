"""Table-driven route-class × auth-method security matrix tests."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from backend.router import app as router_mod

_KNOWN_PUBLIC_PATHS = {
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
    "/openapi.json",
    "/docs",
    "/docs/oauth2-redirect",
    "/redoc",
}


def test_every_mounted_router_route_is_explicitly_classified() -> None:
    """Guard against adding a new route outside the middleware's protected prefixes."""
    unclassified: list[str] = []
    for route in router_mod.app.routes:
        path = getattr(route, "path", "")
        if not path:
            continue
        if (
            path in _KNOWN_PUBLIC_PATHS
            or path.startswith(("/api/", "/v1/", "/ws/", "/assets"))
            or path in ("/infill", "/metrics")
            or path == "/{full_path:path}"
        ):
            continue
        unclassified.append(path)
    assert unclassified == [], f"Unclassified router paths: {unclassified}"


@pytest.mark.parametrize(
    ("method", "path", "route_class"),
    [
        ("GET", "/health", "public"),
        ("GET", "/api/auth/status", "public"),
        ("GET", "/api/status", "protected_read"),
        ("GET", "/api/aliases", "protected_read"),
        ("GET", "/v1/models", "protected_read"),
        ("GET", "/metrics", "protected_read"),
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
