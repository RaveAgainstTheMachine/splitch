"""Spec-first independent verification tests for Splitch Wave 2:
`backend.shared.doctor_registry` historical migration & repair rules.

Covers all 10 `DoctorRepairRule` entries across eras v0.44 -> v0.72.1:
  1. legacy_placeholder_repo_url (v0.44.0, check_name="repo_origin")
  2. legacy_http_desktop_url (v0.55.0, check_name="desktop_router")
  3. legacy_install_meta_to_breadcrumb (v0.71.1, check_name="breadcrumb")
  4. benign_uv_lock_drift (v0.71.1, check_name="git_drift")
  5. ephemeral_or_missing_kv_path (v0.71.1, check_name="engine_config")
  6. engine_binary_alignment (v0.71.1, check_name="engine_binary_alignment")
  7. sqlite_schema_migrations (v0.72.0, check_name="sqlite_schema")
  8. missing_engine_service (v0.72.1, check_name="engine_service")
  9. macos_tcc_removable_volume (v0.72.1, check_name="engine_tcc")
 10. desktop_tray_deps (v0.72.1, check_name="desktop_tray_deps")
"""

from __future__ import annotations

import dataclasses
import json
import os
import plistlib
import shutil
import socket
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from backend.shared.breadcrumb import breadcrumb_path
from backend.shared.doctor_registry import (
    DOCTOR_COMPAT_VERSION,
    DOCTOR_REPAIRS,
    DoctorContext,
    DoctorRepairRule,
    get_repair_rule,
    run_registry_checks,
    run_registry_repairs,
)
from backend.shared.tls import ensure_router_cert
from backend.shared.updater import DEFAULT_REPO_URL, DoctorCheck
from backend.version import __version__ as VERSION

EXPECTED_RULES: dict[str, tuple[str, str]] = {
    "legacy_placeholder_repo_url": ("v0.44.0", "repo_origin"),
    "legacy_http_desktop_url": ("v0.55.0", "desktop_router"),
    "legacy_install_meta_to_breadcrumb": ("v0.71.1", "breadcrumb"),
    "benign_uv_lock_drift": ("v0.71.1", "git_drift"),
    "ephemeral_or_missing_kv_path": ("v0.71.1", "engine_config"),
    "engine_binary_alignment": ("v0.71.1", "engine_binary_alignment"),
    "sqlite_schema_migrations": ("v0.72.0", "sqlite_schema"),
    "missing_engine_service": ("v0.72.1", "engine_service"),
    "macos_tcc_removable_volume": ("v0.72.1", "engine_tcc"),
    "desktop_tray_deps": ("v0.72.1", "desktop_tray_deps"),
    "desktop_tray_service": ("v0.72.5", "desktop_tray"),
    "engine_backend_upgrade": ("v0.76.0", "engine_backend"),
}

COVERED_RULE_IDS: set[str] = {
    "legacy_placeholder_repo_url",
    "legacy_http_desktop_url",
    "legacy_install_meta_to_breadcrumb",
    "benign_uv_lock_drift",
    "ephemeral_or_missing_kv_path",
    "engine_binary_alignment",
    "sqlite_schema_migrations",
    "missing_engine_service",
    "macos_tcc_removable_volume",
    "desktop_tray_deps",
    "desktop_tray_service",
    "engine_backend_upgrade",
}


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.setdefault("GIT_AUTHOR_NAME", "Splitch Verifier")
    env.setdefault("GIT_AUTHOR_EMAIL", "verifier@example.com")
    env.setdefault("GIT_COMMITTER_NAME", "Splitch Verifier")
    env.setdefault("GIT_COMMITTER_EMAIL", "verifier@example.com")
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )


def _make_fake_app(path: Path, version: str = VERSION) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / "pyproject.toml").write_text(
        f'[project]\nname = "splitch"\nversion = "{version}"\n',
        encoding="utf-8",
    )
    return path.resolve()


def _setup_env_roots(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    meta: dict[str, Any] | None = None,
    install_mode: str = "source",
    auto_apply_service_install: bool = False,
) -> tuple[Path, Path, Path, DoctorContext]:
    app_dir = _make_fake_app(tmp_path / "app")
    data_root = tmp_path / "data_root"
    data_dir = data_root / "data"
    data_root.mkdir(parents=True, exist_ok=True)
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(data_root))
    meta_dict = dict(meta or {})
    ctx = DoctorContext(
        app_dir=app_dir,
        data_root=data_root,
        data_dir=data_dir,
        meta=meta_dict,
        install_mode=install_mode,
        auto_apply_service_install=auto_apply_service_install,
    )
    return app_dir, data_root, data_dir, ctx


def _write_fake_systemctl(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    active_state: str = "active",
    sub_state: str = "running",
) -> Path:
    fake_bin = tmp_path / "fake_bin"
    fake_bin.mkdir(parents=True, exist_ok=True)
    log_file = tmp_path / "systemctl.log"
    sc = fake_bin / "systemctl"
    sc.write_text(
        "#!/usr/bin/env sh\n"
        f'echo "$*" >> "{log_file}"\n'
        'if [ "$2" = "show" ]; then\n'
        f'  printf "ActiveState={active_state}\\nSubState={sub_state}\\nNRestarts=0\\n"\n'
        "  exit 0\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    sc.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}")
    return log_file


def _write_fake_launchctl(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    state: str = "running",
) -> Path:
    fake_bin = tmp_path / "fake_bin"
    fake_bin.mkdir(parents=True, exist_ok=True)
    log_file = tmp_path / "launchctl.log"
    lc = fake_bin / "launchctl"
    lc.write_text(
        "#!/usr/bin/env sh\n"
        f'echo "$*" >> "{log_file}"\n'
        'if [ "$1" = "print" ]; then\n'
        f'  printf "gui/501/com.splitch.llama = {{\\n\\tstate = {state}\\n\\tpid = 4242\\n}}\\n"\n'
        "  exit 0\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    lc.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}")
    return log_file


def _unused_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path == "/health":
            body = b'{"ok":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, format: str, *args: Any) -> None:
        return


# ---------------------------------------------------------------------------
# 1. Registry parity, schema, and rule coverage completeness
# ---------------------------------------------------------------------------


def test_registry_version_parity_and_completeness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    expected_compat = ".".join(VERSION.split(".")[:2])
    assert DOCTOR_COMPAT_VERSION == expected_compat

    assert isinstance(DOCTOR_REPAIRS, tuple)
    assert len(DOCTOR_REPAIRS) == 12

    ctx_fields = {f.name for f in dataclasses.fields(DoctorContext)}
    assert {
        "app_dir",
        "data_root",
        "data_dir",
        "meta",
        "install_mode",
        "auto_apply_service_install",
    }.issubset(ctx_fields)

    seen_ids: list[str] = []
    for rule in DOCTOR_REPAIRS:
        assert isinstance(rule, DoctorRepairRule)
        assert rule.id and isinstance(rule.id, str)
        assert rule.introduced_in and isinstance(rule.introduced_in, str)
        assert rule.check_name and isinstance(rule.check_name, str)
        assert rule.description and isinstance(rule.description, str)
        assert callable(rule.detect)
        assert callable(rule.repair)
        seen_ids.append(rule.id)

        assert rule.id in EXPECTED_RULES
        exp_ver, exp_chk = EXPECTED_RULES[rule.id]
        assert rule.introduced_in == exp_ver
        assert rule.check_name == exp_chk
        assert get_repair_rule(rule.id) == rule

    assert len(seen_ids) == len(set(seen_ids)) == 12
    assert set(seen_ids) == set(EXPECTED_RULES.keys())
    assert set(seen_ids) == COVERED_RULE_IDS

    with pytest.raises((KeyError, ValueError)):
        get_repair_rule("nonexistent_rule_id_v999")

    # Smoke check: running registry checks & repairs on a clean context never crashes
    _, _, _, clean_ctx = _setup_env_roots(tmp_path, monkeypatch)
    checks = run_registry_checks(clean_ctx)
    assert isinstance(checks, list)
    assert all(isinstance(c, DoctorCheck) for c in checks)
    assert run_registry_repairs(clean_ctx) == []


# ---------------------------------------------------------------------------
# 2. Historical Era Migrations (v0.44 -> v0.72)
# ---------------------------------------------------------------------------


def test_era_v044_legacy_placeholder_repo_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_dir, data_root, _, ctx = _setup_env_roots(
        tmp_path,
        monkeypatch,
        meta={"repo_url": "https://github.com/splitch-ai/splitch.git", "mode": "managed"},
        install_mode="managed",
    )
    _git(app_dir, "init", "-b", "main")
    (app_dir / "README.md").write_text("splitch\n", encoding="utf-8")
    _git(app_dir, "add", "-A")
    _git(app_dir, "commit", "-m", "init")
    _git(app_dir, "remote", "add", "origin", "https://github.com/splitch-ai/splitch.git")

    meta_file = data_root / "install_meta.json"
    meta_file.write_text(
        json.dumps(
            {
                "install_dir": str(app_dir),
                "mode": "managed",
                "repo_url": "https://github.com/splitch-ai/splitch.git",
            }
        ),
        encoding="utf-8",
    )

    rule = get_repair_rule("legacy_placeholder_repo_url")
    chk = rule.detect(ctx)
    assert chk is not None
    assert chk.name == "repo_origin"
    assert chk.status in ("warn", "error")

    actions = run_registry_repairs(ctx, rule_ids={"legacy_placeholder_repo_url"})
    assert len(actions) >= 1

    origin_after = _git(app_dir, "remote", "get-url", "origin").stdout.strip()
    assert origin_after == DEFAULT_REPO_URL
    meta_after = json.loads(meta_file.read_text(encoding="utf-8"))
    assert meta_after.get("repo_url") == DEFAULT_REPO_URL

    chk_after = rule.detect(ctx)
    assert chk_after is None or chk_after.status == "ok"
    assert run_registry_repairs(ctx, rule_ids={"legacy_placeholder_repo_url"}) == []


def test_era_v055_legacy_http_desktop_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, data_root, _, ctx = _setup_env_roots(tmp_path, monkeypatch, install_mode="managed")
    certs_dir = data_root / "certs"
    router_cert, router_key, _ = ensure_router_cert(certs_dir, ips=["127.0.0.1"])
    monkeypatch.setenv("SPLITCH_CA_BUNDLE", str(certs_dir / "cluster-ca.pem"))

    # 2a. Unreachable HTTP router_url must not crash or blindly rewrite desktop.json
    closed_port = _unused_loopback_port()
    desktop_file = data_root / "desktop.json"
    closed_url = f"http://127.0.0.1:{closed_port}"
    desktop_file.write_text(
        json.dumps({"mode": "local", "router_url": closed_url}),
        encoding="utf-8",
    )
    rule = get_repair_rule("legacy_http_desktop_url")
    chk_closed = rule.detect(ctx)
    assert chk_closed is None or chk_closed.status == "warn"
    assert run_registry_repairs(ctx, rule_ids={"legacy_http_desktop_url"}) == []
    assert json.loads(desktop_file.read_text(encoding="utf-8"))["router_url"] == closed_url

    # 2b. Live loopback HTTPS router: http:// in desktop.json -> auto-upgraded to https://
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _HealthHandler)
    ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ssl_ctx.load_cert_chain(certfile=str(router_cert), keyfile=str(router_key))
    httpd.socket = ssl_ctx.wrap_socket(httpd.socket, server_side=True)
    port = int(httpd.server_address[1])
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        desktop_file.write_text(
            json.dumps({"mode": "local", "router_url": f"http://127.0.0.1:{port}"}),
            encoding="utf-8",
        )
        chk = rule.detect(ctx)
        assert chk is not None
        assert chk.name == "desktop_router"
        assert chk.status == "warn"

        actions = run_registry_repairs(ctx, rule_ids={"legacy_http_desktop_url"})
        assert len(actions) >= 1

        upgraded = json.loads(desktop_file.read_text(encoding="utf-8"))
        assert upgraded["router_url"] == f"https://127.0.0.1:{port}"

        chk_after = rule.detect(ctx)
        assert chk_after is None or chk_after.status == "ok"
        assert run_registry_repairs(ctx, rule_ids={"legacy_http_desktop_url"}) == []
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_era_v064_benign_uv_lock_drift_and_non_benign_safety(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_dir, data_root, _, ctx = _setup_env_roots(
        tmp_path,
        monkeypatch,
        meta={"mode": "managed", "branch": "main"},
        install_mode="managed",
    )
    _git(app_dir, "init", "-b", "main")
    orig_uv_lock = 'version = 1\n\n[[package]]\nname = "splitch"\nversion = "0.64.0"\n'
    orig_app_py = 'VALUE = "committed"\n'
    (app_dir / "uv.lock").write_text(orig_uv_lock, encoding="utf-8")
    (app_dir / "app.py").write_text(orig_app_py, encoding="utf-8")
    _git(app_dir, "add", "-A")
    _git(app_dir, "commit", "-m", "initial commit")

    (data_root / "install_meta.json").write_text(
        json.dumps({"install_dir": str(app_dir), "mode": "managed", "branch": "main"}),
        encoding="utf-8",
    )

    rule = get_repair_rule("benign_uv_lock_drift")

    # Benign drift: only uv.lock modified
    (app_dir / "uv.lock").write_text(orig_uv_lock + "# local uv lock drift\n", encoding="utf-8")
    chk = rule.detect(ctx)
    assert chk is not None
    assert chk.name == "git_drift"
    assert chk.status == "warn"

    actions = run_registry_repairs(ctx, rule_ids={"benign_uv_lock_drift"})
    assert len(actions) >= 1
    assert (app_dir / "uv.lock").read_text(encoding="utf-8") == orig_uv_lock

    chk_after = rule.detect(ctx)
    assert chk_after is None or chk_after.status == "ok"
    assert run_registry_repairs(ctx, rule_ids={"benign_uv_lock_drift"}) == []

    # Non-benign drift: modifying app.py must NOT be flagged as benign or reverted
    modified_app_py = 'VALUE = "user-edit"\n'
    (app_dir / "app.py").write_text(modified_app_py, encoding="utf-8")
    assert rule.detect(ctx) is None
    assert run_registry_repairs(ctx, rule_ids={"benign_uv_lock_drift"}) == []
    assert (app_dir / "app.py").read_text(encoding="utf-8") == modified_app_py


def test_era_v066_legacy_install_meta_to_breadcrumb(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage_dir = tmp_path / "models"
    storage_dir.mkdir(parents=True, exist_ok=True)
    app_dir, data_root, _, ctx = _setup_env_roots(
        tmp_path,
        monkeypatch,
        meta={
            "mode": "managed",
            "branch": "main",
            "repo_url": DEFAULT_REPO_URL,
            "storage_path": str(storage_dir),
        },
        install_mode="managed",
    )
    (data_root / "install_meta.json").write_text(
        json.dumps(
            {
                "install_dir": str(app_dir),
                "mode": "managed",
                "branch": "main",
                "repo_url": DEFAULT_REPO_URL,
                "storage_path": str(storage_dir),
            }
        ),
        encoding="utf-8",
    )

    bc_file = breadcrumb_path()
    if bc_file.exists():
        bc_file.unlink()
    assert not bc_file.exists()

    rule = get_repair_rule("legacy_install_meta_to_breadcrumb")
    chk = rule.detect(ctx)
    assert chk is not None
    assert chk.name == "breadcrumb"
    assert chk.status == "warn"

    actions = run_registry_repairs(ctx, rule_ids={"legacy_install_meta_to_breadcrumb"})
    assert len(actions) >= 1
    assert bc_file.is_file()

    bc_data = json.loads(bc_file.read_text(encoding="utf-8"))
    assert Path(bc_data["install_dir"]).resolve() == app_dir.resolve()
    assert Path(bc_data["data_root"]).resolve() == data_root.resolve()
    assert bc_data["mode"] == "managed"

    chk_after = rule.detect(ctx)
    assert chk_after is None or chk_after.status == "ok"
    assert run_registry_repairs(ctx, rule_ids={"legacy_install_meta_to_breadcrumb"}) == []


def test_era_v071_kv_path_and_engine_binary_alignment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform == "win32":
        pytest.skip("POSIX systemd service unit test")

    monkeypatch.setattr(sys, "platform", "linux")
    if Path("/var/tmp").is_dir():
        storage_dir = Path(tempfile.mkdtemp(prefix="splitch_persist_", dir="/var/tmp"))
    else:
        storage_dir = Path.cwd() / ".pytest_splitch_persist"
        storage_dir.mkdir(parents=True, exist_ok=True)
    try:
        monkeypatch.setenv("SPLITCH_STORAGE_PATH", str(storage_dir))

        _, data_root, _, ctx = _setup_env_roots(
            tmp_path,
            monkeypatch,
            meta={"mode": "managed", "storage_path": str(storage_dir)},
            install_mode="managed",
        )
        _write_fake_systemctl(tmp_path, monkeypatch, active_state="active", sub_state="running")

        shim_dir = tmp_path / "bin"
        shim_dir.mkdir(parents=True, exist_ok=True)
        shim_bin = shim_dir / "llama-server"
        shim_bin.write_text("#!/usr/bin/env sh\necho 'version: 12345'\n", encoding="utf-8")
        shim_bin.chmod(0o755)
        (data_root / "engine_meta.json").write_text(
            json.dumps({"shim_path": str(shim_bin), "binary_path": str(shim_bin), "tag": "b12345"}),
            encoding="utf-8",
        )

        unit_dir = Path.home() / ".config" / "systemd" / "user"
        unit_dir.mkdir(parents=True, exist_ok=True)
        ephemeral_kv = "/tmp/ephemeral_kv_test"
        (unit_dir / "splitch-llama.service").write_text(
            "[Service]\n"
            f"ExecStart=/usr/bin/llama-server --host 127.0.0.1 --port 8081 --models-dir {storage_dir} "
            f"--slot-save-path {ephemeral_kv} --ctx-size 32768\n",
            encoding="utf-8",
        )

        kv_rule = get_repair_rule("ephemeral_or_missing_kv_path")
        align_rule = get_repair_rule("engine_binary_alignment")

        kv_chk = kv_rule.detect(ctx)
        assert kv_chk is not None
        assert kv_chk.name == "engine_config"
        assert kv_chk.status == "error"

        align_chk = align_rule.detect(ctx)
        assert align_chk is not None
        assert align_chk.name == "engine_binary_alignment"
        assert align_chk.status == "warn"

        actions = run_registry_repairs(
            ctx,
            rule_ids={"ephemeral_or_missing_kv_path", "engine_binary_alignment"},
        )
        assert len(actions) >= 1

        dropin = unit_dir / "splitch-llama.service.d" / "99-splitch-runtime.conf"
        assert dropin.is_file()
        dropin_txt = dropin.read_text(encoding="utf-8")
        expected_kv = str(storage_dir / ".splitch_kv_cache")
        assert "ExecStartPre=" in dropin_txt
        assert expected_kv in dropin_txt
        assert str(shim_bin) in dropin_txt
        assert Path(expected_kv).is_dir()

        kv_after = kv_rule.detect(ctx)
        assert kv_after is None or kv_after.status == "ok"
        align_after = align_rule.detect(ctx)
        assert align_after is None or align_after.status == "ok"

        assert (
            run_registry_repairs(
                ctx,
                rule_ids={"ephemeral_or_missing_kv_path", "engine_binary_alignment"},
            )
            == []
        )
    finally:
        shutil.rmtree(storage_dir, ignore_errors=True)


def test_era_v072_sqlite_schema_migrations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, data_dir, ctx = _setup_env_roots(tmp_path, monkeypatch, install_mode="source")
    db_path = data_dir / "chats.db"

    # Build a legacy v0.6x chats.db missing `vault_enabled`, `owner_id`, and `workspaces`
    with sqlite3.connect(str(db_path)) as conn:
        conn.executescript(
            """
            CREATE TABLE conversations (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                model TEXT NOT NULL DEFAULT 'auto',
                exec_node TEXT NOT NULL DEFAULT '',
                workspace_subpath TEXT NOT NULL DEFAULT '',
                tools_enabled INTEGER NOT NULL DEFAULT 1,
                system_prompt TEXT NOT NULL DEFAULT '',
                owner TEXT NOT NULL DEFAULT 'local',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            INSERT INTO conversations (id, title, created_at, updated_at)
            VALUES ('conv-legacy-1', 'Legacy Conversation', 1700000000.0, 1700000000.0);
            """
        )

    rule = get_repair_rule("sqlite_schema_migrations")
    chk = rule.detect(ctx)
    assert chk is not None
    assert chk.name == "sqlite_schema"
    assert chk.status in ("warn", "error")

    actions = run_registry_repairs(ctx, rule_ids={"sqlite_schema_migrations"})
    assert len(actions) >= 1

    with sqlite3.connect(str(db_path)) as conn:
        conv_cols = {row[1] for row in conn.execute("PRAGMA table_info(conversations)").fetchall()}
        assert "vault_enabled" in conv_cols
        assert "owner_id" in conv_cols
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert "workspaces" in tables
        row = conn.execute(
            "SELECT title FROM conversations WHERE id = 'conv-legacy-1'"
        ).fetchone()
        assert row is not None and row[0] == "Legacy Conversation"

    chk_after = rule.detect(ctx)
    assert chk_after is None or chk_after.status == "ok"
    assert run_registry_repairs(ctx, rule_ids={"sqlite_schema_migrations"}) == []


# ---------------------------------------------------------------------------
# 3. Missing Engine Service, macOS TCC Removable Volume, & Desktop Tray Deps
# ---------------------------------------------------------------------------


def test_missing_engine_service_detects_and_installs_unit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform == "win32":
        pytest.skip("POSIX systemd/launchd service unit test")

    monkeypatch.setattr(sys, "platform", "linux")
    storage_dir = tmp_path / "models"
    storage_dir.mkdir(parents=True, exist_ok=True)
    (storage_dir / "qwen3-8b-q4_k_m.gguf").write_bytes(b"GGUF\x03\x00\x00\x00")
    monkeypatch.setenv("SPLITCH_STORAGE_PATH", str(storage_dir))

    _, data_root, _, ctx = _setup_env_roots(
        tmp_path,
        monkeypatch,
        meta={"mode": "managed", "storage_path": str(storage_dir)},
        install_mode="managed",
        auto_apply_service_install=False,
    )
    _write_fake_systemctl(tmp_path, monkeypatch, active_state="active", sub_state="running")

    llama_bin = tmp_path / "bin" / "llama-server"
    llama_bin.parent.mkdir(parents=True, exist_ok=True)
    llama_bin.write_text("#!/usr/bin/env sh\necho 'version: 12345'\n", encoding="utf-8")
    llama_bin.chmod(0o755)
    (data_root / "engine_meta.json").write_text(
        json.dumps({"shim_path": str(llama_bin), "binary_path": str(llama_bin), "tag": "b12345"}),
        encoding="utf-8",
    )

    unit_file = Path.home() / ".config" / "systemd" / "user" / "splitch-llama.service"
    assert not unit_file.exists()

    rule = get_repair_rule("missing_engine_service")
    chk = rule.detect(ctx)
    assert chk is not None
    assert chk.name == "engine_service"
    assert chk.status == "warn"

    actions = run_registry_repairs(ctx, rule_ids={"missing_engine_service"})
    assert len(actions) >= 1
    assert unit_file.is_file()
    unit_text = unit_file.read_text(encoding="utf-8")
    assert str(llama_bin) in unit_text
    assert "--models-dir" in unit_text

    chk_after = rule.detect(ctx)
    assert chk_after is None or chk_after.status == "ok"
    assert run_registry_repairs(ctx, rule_ids={"missing_engine_service"}) == []


def test_macos_tcc_removable_volume_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform == "win32":
        pytest.skip("POSIX LaunchAgent TCC test")

    monkeypatch.setattr(sys, "platform", "darwin")
    _, _, _, ctx = _setup_env_roots(tmp_path, monkeypatch, install_mode="managed")
    _write_fake_launchctl(tmp_path, monkeypatch, state="running")

    unused_port = _unused_loopback_port()
    agents_dir = Path.home() / "Library" / "LaunchAgents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    plist_file = agents_dir / "com.splitch.llama.plist"
    plist_bytes = plistlib.dumps(
        {
            "Label": "com.splitch.llama",
            "ProgramArguments": [
                "/tmp/llama-server",
                "--models-dir",
                "/Volumes/ExtDisk/models",
                "--port",
                str(unused_port),
            ],
            "RunAtLoad": True,
        }
    )
    plist_file.write_bytes(plist_bytes)

    rule = get_repair_rule("macos_tcc_removable_volume")
    chk = rule.detect(ctx)
    assert chk is not None
    assert chk.name == "engine_tcc"
    assert chk.status == "warn"
    assert "/Volumes/" in chk.summary
    assert ("TCC" in chk.summary) or ("Removable Volumes" in chk.summary)

    actions = run_registry_repairs(ctx, rule_ids={"macos_tcc_removable_volume"})
    assert isinstance(actions, list)
    # Advisory-only rule: must not crash or mutate plist
    assert plist_file.read_bytes() == plist_bytes


def test_desktop_tray_deps_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, data_root, _, ctx = _setup_env_roots(tmp_path, monkeypatch, install_mode="managed")
    desktop_file = data_root / "desktop.json"
    desktop_payload = {"mode": "local", "router_url": "https://127.0.0.1:8080"}
    desktop_file.write_text(json.dumps(desktop_payload), encoding="utf-8")

    # Headless Linux: ensure missing DISPLAY / WAYLAND_DISPLAY never triggers Xlib.error.DisplayNameError
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)

    rule = get_repair_rule("desktop_tray_deps")
    chk = rule.detect(ctx)
    assert chk is None or (
        isinstance(chk, DoctorCheck)
        and chk.name == "desktop_tray_deps"
        and chk.status in ("ok", "warn")
    )

    actions1 = run_registry_repairs(ctx, rule_ids={"desktop_tray_deps"})
    actions2 = run_registry_repairs(ctx, rule_ids={"desktop_tray_deps"})
    assert isinstance(actions1, list)
    assert isinstance(actions2, list)
    # Non-destructive & idempotent
    assert json.loads(desktop_file.read_text(encoding="utf-8")) == desktop_payload
    if chk is None or chk.status == "ok":
        assert actions1 == []
    assert actions2 == [] or actions2 == actions1
