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

_PUBLIC_INSTALLER_GET_ONLY = {
    "/install.sh",
    "/install.ps1",
    "/ca.crt",
}

_PATH_PARAM_RE = re.compile(r"\{[^}]+\}")


def _iter_http_routes(app) -> list[tuple[str, frozenset[str]]]:
    """Enumerate all HTTP `(path, methods)` across mounted and included FastAPI routers."""
    seen: list[tuple[str, frozenset[str]]] = []
    try:
        from fastapi import routing as fa_routing

        iter_ctxs = getattr(fa_routing, "iter_route_contexts", None)
    except ImportError:
        iter_ctxs = None

    if callable(iter_ctxs):
        for ctx in iter_ctxs(app.routes):
            route = ctx.route
            if isinstance(route, Route):
                methods = frozenset(m.upper() for m in (route.methods or ()))
                seen.append((ctx.path, methods))
        return seen

    def _walk(routes, prefix: str = "") -> None:
        for route in routes:
            if isinstance(route, Route):
                methods = frozenset(m.upper() for m in (route.methods or ()))
                seen.append((f"{prefix}{route.path}", methods))
            else:
                ctx = getattr(route, "include_context", None)
                if ctx is not None and hasattr(ctx, "included_router"):
                    sub_prefix = prefix + (getattr(ctx, "prefix", "") or "")
                    _walk(ctx.included_router.routes, sub_prefix)
                elif hasattr(route, "routes"):
                    sub_prefix = prefix + (getattr(route, "path", "") or "")
                    _walk(route.routes, sub_prefix)

    _walk(app.routes)
    return seen


def _find_unauthenticated_non_401(
    client: TestClient,
    app,
) -> tuple[int, list[str], set[str]]:
    checked = 0
    failures: list[str] = []
    swept_paths: set[str] = set()
    for raw_path, methods in _iter_http_routes(app):
        if raw_path in _PUBLIC_HTTP_ALLOWLIST:
            continue
        concrete_path = _PATH_PARAM_RE.sub("test-id", raw_path)
        for method in sorted(methods):
            if method in ("HEAD", "OPTIONS"):
                continue
            if raw_path in _PUBLIC_INSTALLER_GET_ONLY and method == "GET":
                swept_paths.add(raw_path)
                continue
            checked += 1
            swept_paths.add(raw_path)
            resp = client.request(method, concrete_path)
            if resp.status_code != 401:
                failures.append(f"{method} {raw_path} -> HTTP {resp.status_code}")
    return checked, failures, swept_paths


def test_unauthenticated_sweep_every_mounted_http_route_requires_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hit every mounted & included HTTP route unauthenticated with API_KEY set and assert 401."""
    monkeypatch.setattr(router_mod, "API_KEY", "sweep-secret-key-123")
    monkeypatch.setattr(router_mod, "API_KEY_HASH", "")

    with TestClient(router_mod.app, base_url="http://127.0.0.1:8080") as client:
        checked, failures, swept_paths = _find_unauthenticated_non_401(client, router_mod.app)

    assert checked >= 180, f"Expected full included-router sweep, only checked {checked}"
    for required in (
        "/api/review/run",
        "/api/chat/conversations",
        "/api/vault/status",
        "/install.sh",
        "/install.ps1",
    ):
        assert required in swept_paths, f"Missing expected route in auth sweep: {required}"
    assert failures == [], f"Protected routes returned non-401 without auth: {failures}"


def test_unauthenticated_sweep_detects_unprotected_included_router_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Failure-injection: an unprotected route added via include_router() must fail the sweep."""
    from fastapi import APIRouter

    monkeypatch.setattr(router_mod, "API_KEY", "sweep-secret-key-123")
    monkeypatch.setattr(router_mod, "API_KEY_HASH", "")

    probe_router = APIRouter()

    @probe_router.get("/unprotected-included-probe")
    async def _probe() -> dict[str, bool]:
        return {"ok": True}

    orig_len = len(router_mod.app.routes)
    router_mod.app.include_router(probe_router)
    try:
        with TestClient(router_mod.app, base_url="http://127.0.0.1:8080") as client:
            _checked, failures, swept_paths = _find_unauthenticated_non_401(client, router_mod.app)
        assert "/unprotected-included-probe" in swept_paths
        assert any("/unprotected-included-probe" in f for f in failures), (
            f"Expected unprotected included route to fail sweep, got: {failures}"
        )
    finally:
        del router_mod.app.routes[orig_len:]
        if hasattr(router_mod.app.router, "_routes_version"):
            router_mod.app.router._routes_version += 1
        router_mod.app.openapi_schema = None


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

            # 7. Query ?token= must be rejected (Invariant 9: no API keys in URLs)
            with (
                pytest.raises(WebSocketDisconnect),
                client.websocket_connect(
                    f"{ws_path}?token={secret}",
                    headers={
                        "Host": "127.0.0.1:8080",
                        "Origin": "http://127.0.0.1:8080",
                    },
                ) as ws,
            ):
                ws.receive_json()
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


@pytest.mark.parametrize("script_path", ["/install.sh", "/install.ps1"])
def test_installer_routes_are_get_only_and_never_expose_secrets(
    monkeypatch: pytest.MonkeyPatch,
    script_path: str,
) -> None:
    """Installer routes must allow GET without leaking secrets and reject mutating methods."""
    secret = "installer-matrix-secret-888"
    monkeypatch.setattr(router_mod, "API_KEY", secret)
    monkeypatch.setattr(router_mod, "API_KEY_HASH", "")

    with TestClient(router_mod.app, base_url="http://127.0.0.1:8080") as client:
        r_get = client.get(script_path)
        assert r_get.status_code == 200
        assert secret not in r_get.text
        assert "spj_" not in r_get.text
        assert "router_api_key" not in r_get.text

        for method in ("POST", "PUT", "PATCH", "DELETE"):
            r_mut = client.request(method, script_path, headers={"Authorization": f"Bearer {secret}"})
            assert r_mut.status_code == 405, f"{method} {script_path} -> {r_mut.status_code}"


def test_openapi_generated_auth_matrix_sweep(monkeypatch: pytest.MonkeyPatch) -> None:
    """Sweep every OpenAPI /api/* and /v1/* route across unauth vs Bearer vs Cookie + foreign Origin."""
    secret = "openapi-matrix-secret-456"
    monkeypatch.setattr(router_mod, "API_KEY", secret)
    monkeypatch.setattr(router_mod, "API_KEY_HASH", "")
    session_tok = router_mod._issue_session_token()

    try:
        paths = router_mod.app.openapi().get("paths", {})
        checked = 0
        with TestClient(router_mod.app, base_url="http://127.0.0.1:8080") as client:
            for raw_path, ops in paths.items():
                if not raw_path.startswith(("/api/", "/v1/")) and raw_path != "/infill":
                    continue
                if raw_path in _PUBLIC_HTTP_ALLOWLIST:
                    continue
                path = _PATH_PARAM_RE.sub("test-id", raw_path)
                for method in ops:
                    m = method.upper()
                    if m not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
                        continue
                    checked += 1
                    r_unauth = client.request(m, path)
                    assert r_unauth.status_code == 401, f"unauth {m} {raw_path} -> {r_unauth.status_code}"
                    if m in ("POST", "PUT", "PATCH", "DELETE"):
                        r_cookie_evil = client.request(
                            m,
                            path,
                            headers={
                                "Cookie": f"{router_mod.SESSION_COOKIE_NAME}={session_tok}",
                                "Origin": "https://evil.example",
                                "Content-Type": "application/json",
                            },
                            content="{}",
                        )
                        assert r_cookie_evil.status_code == 403, (
                            f"cookie evil origin {m} {raw_path} -> {r_cookie_evil.status_code}"
                        )
        assert checked >= 60
    finally:
        router_mod._SESSION_TOKENS.pop(session_tok, None)


def test_auto_key_generation_and_live_rotation_endpoints(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """Verify ensure_router_api_key, rotate-key, rotate-agent-keys, and rotate-tls endpoints."""
    from backend.router.auth import ensure_router_api_key, read_stored_router_api_key

    raw1, hash1, created1 = ensure_router_api_key(tmp_path)
    assert created1 is True
    assert raw1 and raw1.startswith("sp_")
    assert hash1.startswith("sha256$")
    assert read_stored_router_api_key(tmp_path) == raw1

    raw2, hash2, created2 = ensure_router_api_key(tmp_path)
    assert created2 is False
    assert raw2 == raw1 and hash2 == hash1

    monkeypatch.setattr(router_mod, "API_KEY", "")
    monkeypatch.setattr(router_mod, "API_KEY_HASH", hash1)
    monkeypatch.delenv("SPLITCH_API_KEY", raising=False)
    monkeypatch.delenv("SPLITCH_API_KEY_HASH", raising=False)

    orig_data_dir = router_mod.DATA_DIR
    orig_key_source = router_mod._KEY_SOURCE
    router_mod.DATA_DIR = tmp_path
    router_mod._KEY_SOURCE = "auto_generated"
    try:
        with TestClient(router_mod.app, base_url="http://127.0.0.1:8080") as client:
            # Unauthenticated rejected
            assert client.get("/api/status").status_code == 401
            # Login with auto-generated key succeeds
            r_login = client.post("/api/auth/login", json={"api_key": raw1})
            assert r_login.status_code == 200
            # Status reports auto_generated & can_rotate
            r_st = client.get("/api/auth/status")
            assert r_st.status_code == 200
            assert r_st.json()["key_source"] == "auto_generated"
            assert r_st.json()["can_rotate"] is True

            # Rotate API key -> returns new key, old key stops working (verify without session cookie)
            r_rot = client.post("/api/auth/rotate-key")
            assert r_rot.status_code == 200
            new_key = r_rot.json()["api_key"]
            assert new_key.startswith("sp_") and new_key != raw1
            client.cookies.clear()
            assert client.get("/api/status", headers={"Authorization": f"Bearer {raw1}"}).status_code == 401
            assert client.get("/api/status", headers={"Authorization": f"Bearer {new_key}"}).status_code == 200

            # Rotate agent Ed25519 keys -> updates cluster public key
            r_ag = client.post("/api/auth/rotate-agent-keys", headers={"Authorization": f"Bearer {new_key}"})
            assert r_ag.status_code == 200
            pub = r_ag.json()["public_key"]
            assert pub.startswith("ed25519:")
            assert router_mod.cluster.router_public_key_compact == pub

            # Rotate TLS cert (if openssl present)
            import shutil
            if shutil.which("openssl"):
                r_tls = client.post("/api/auth/rotate-tls", headers={"Authorization": f"Bearer {new_key}"})
                assert r_tls.status_code == 200
                assert r_tls.json()["certfile"]
    finally:
        router_mod.DATA_DIR = orig_data_dir
        router_mod._KEY_SOURCE = orig_key_source


def test_ws_ticket_single_use_expiry_and_tray_never_uses_query_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """POST /api/auth/ws-ticket mints a single-use short-lived ticket; tray never sends ?token=."""
    import inspect
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from backend.desktop.tray import TrayController

    secret = "ws-ticket-secret-321"
    monkeypatch.setattr(router_mod, "API_KEY", secret)
    monkeypatch.setattr(router_mod, "API_KEY_HASH", "")
    router_mod._WS_TICKETS.clear()

    with TestClient(router_mod.app, base_url="http://127.0.0.1:8080") as client:
        # 1. Mint endpoint requires auth
        assert client.post("/api/auth/ws-ticket").status_code == 401
        r_mint = client.post("/api/auth/ws-ticket", headers={"Authorization": f"Bearer {secret}"})
        assert r_mint.status_code == 200
        body = r_mint.json()
        ticket = body["ticket"]
        assert ticket.startswith("wst_")
        assert body["expires_in_s"] == 30

        # 2. Single-use ticket accepted once
        with client.websocket_connect(
            f"/ws/status?ticket={ticket}",
            headers={"Host": "127.0.0.1:8080", "Origin": "http://127.0.0.1:8080"},
        ) as ws:
            assert isinstance(ws.receive_json(), dict)

        # 3. Replay of consumed ticket rejected with 1008
        with (
            pytest.raises(WebSocketDisconnect) as exc_replay,
            client.websocket_connect(
                f"/ws/status?ticket={ticket}",
                headers={"Host": "127.0.0.1:8080", "Origin": "http://127.0.0.1:8080"},
            ),
        ):
            pass
        assert exc_replay.value.code == 1008

        # 4. Expired ticket rejected with 1008
        expired_ticket = "wst_expired_test_ticket"
        router_mod._WS_TICKETS[expired_ticket] = 1.0
        with (
            pytest.raises(WebSocketDisconnect) as exc_exp,
            client.websocket_connect(
                f"/ws/status?ticket={expired_ticket}",
                headers={"Host": "127.0.0.1:8080", "Origin": "http://127.0.0.1:8080"},
            ),
        ):
            pass
        assert exc_exp.value.code == 1008

    # 5. Tray watch_status_loop never puts API key in ?token= URL
    src = inspect.getsource(TrayController.watch_status_loop)
    assert "?token=" not in src
    assert "?ticket=" in src

    # 6. Tray _mint_ws_ticket works against a real loopback HTTP server with Bearer auth
    seen_auth: list[str] = []

    class _TicketHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length > 0:
                self.rfile.read(length)
            seen_auth.append(self.headers.get("Authorization", ""))
            if self.path == "/api/auth/ws-ticket" and self.headers.get("Authorization") == f"Bearer {secret}":
                out = json.dumps({"ticket": "wst_loopback_ok", "expires_in_s": 30}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)
                return
            self.send_response(401)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            return

    srv = HTTPServer(("127.0.0.1", 0), _TicketHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        ctrl = TrayController(router_url=f"http://127.0.0.1:{srv.server_address[1]}")
        minted = ctrl._mint_ws_ticket(secret)
        assert minted == "wst_loopback_ok"
        assert seen_auth == [f"Bearer {secret}"]
    finally:
        srv.shutdown()
        srv.server_close()

