"""Independent verification tests for cross-OS managed runtime updater & KV cache save path."""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import threading
import zipfile
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.agent import main as agent_main
from backend.agent.kv_routes import kv_cache_dir
from backend.desktop.icons import theme_tag
from backend.desktop.shortcuts import (
    _windows_desktop_dirs,
    _windows_splitch_shortcuts,
    desktop_shortcuts_installed,
    sync_desktop_icons,
)
from backend.router import app as router_app_mod
from backend.router.config import SplitchConfig
from backend.router.settings_api import build_settings_router
from backend.router.telemetry import ClusterState
from backend.shared.engines import (
    LLAMA_REQUIRED_FLAGS,
    install_llama_from_archives,
    install_sd_from_archives,
    read_engine_meta,
    read_sd_engine_meta,
    write_engine_meta,
)
from backend.shared.models import UpdateSummary
from backend.shared.runtime_manifest import (
    PINNED_NODE_SHA256,
    PINNED_NODE_VERSION,
    PINNED_UV_SHA256,
    PINNED_UV_VERSION,
    TESTED_ENGINE_VERSIONS,
    _download_verified_archive,
    resolve_engine_channel,
    resolve_target_engine_version,
    select_node_archive,
    select_uv_archive,
    update_managed_runtime,
)
from backend.shared.strata_manager import (
    install_or_update_strata,
    managed_strata_dir,
    read_strata_engine_meta,
    strata_platform_key,
)
from backend.shared.updater import perform_update


@contextmanager
def _loopback_file_server(routes: dict[str, tuple[int, bytes, str]]):
    """Serve exact paths from a real loopback HTTP/1.1 ThreadingHTTPServer."""

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            entry = routes.get(path)
            if entry is None:
                body = b'{"error":"not found"}'
                self.send_response(404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            code, payload, ctype = entry
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    host, port = srv.server_address
    try:
        yield f"http://{host}:{port}"
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=2.0)


def _write_fake_cli(path: Path, stdout_text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        path.write_text(f"@echo off\r\necho {stdout_text}\r\n", encoding="utf-8")
    else:
        path.write_text(f"#!/usr/bin/env sh\nprintf '%s\\n' '{stdout_text}'\n", encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _build_archive_bytes(archive_name: str, files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    if archive_name.endswith(".zip"):
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for rel, content in files.items():
                zi = zipfile.ZipInfo(rel)
                zi.external_attr = (0o755 & 0xFFFF) << 16
                zf.writestr(zi, content)
    elif archive_name.endswith(".tar.xz"):
        with tarfile.open(fileobj=buf, mode="w:xz") as tf:
            for rel, content in files.items():
                ti = tarfile.TarInfo(name=rel)
                ti.size = len(content)
                ti.mode = 0o755
                tf.addfile(ti, io.BytesIO(content))
    elif archive_name.endswith(".tar.gz"):
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            for rel, content in files.items():
                ti = tarfile.TarInfo(name=rel)
                ti.size = len(content)
                ti.mode = 0o755
                tf.addfile(ti, io.BytesIO(content))
    else:
        raise ValueError(f"Unsupported test archive extension: {archive_name}")
    return buf.getvalue()


def _redirect_httpx_to_loopback(
    monkeypatch: pytest.MonkeyPatch,
    base_url: str,
    url_to_path: dict[str, str],
) -> None:
    """Redirect external httpx.get / httpx.stream / httpx.Client calls to our local loopback server."""
    orig_stream = httpx.stream
    orig_get = httpx.get
    orig_client_get = httpx.Client.get
    orig_client_stream = httpx.Client.stream

    def _mapped(url: str) -> str:
        for prefix_or_exact, local_path in url_to_path.items():
            if url == prefix_or_exact:
                return f"{base_url}{local_path}"
            if prefix_or_exact.endswith("/") and url.startswith(prefix_or_exact):
                return f"{base_url}{local_path}{url[len(prefix_or_exact):]}"
            if url.startswith(prefix_or_exact):
                return f"{base_url}{local_path}"
        return url

    def _wrapped_stream(method: str, url: str, *args: Any, **kwargs: Any):
        return orig_stream(method, _mapped(str(url)), *args, **kwargs)

    def _wrapped_get(url: str, *args: Any, **kwargs: Any):
        return orig_get(_mapped(str(url)), *args, **kwargs)

    def _wrapped_client_get(self: httpx.Client, url: Any, *args: Any, **kwargs: Any):
        return orig_client_get(self, _mapped(str(url)), *args, **kwargs)

    def _wrapped_client_stream(
        self: httpx.Client, method: str, url: Any, *args: Any, **kwargs: Any
    ):
        return orig_client_stream(self, method, _mapped(str(url)), *args, **kwargs)

    monkeypatch.setattr(httpx, "stream", _wrapped_stream)
    monkeypatch.setattr(httpx, "get", _wrapped_get)
    monkeypatch.setattr(httpx.Client, "get", _wrapped_client_get)
    monkeypatch.setattr(httpx.Client, "stream", _wrapped_client_stream)


# ── 1. Platform Manifest Resolution ──────────────────────────────────────────


@pytest.mark.parametrize(
    ("os_key", "arch_key", "expected_archive"),
    [
        ("linux", "x64", "uv-x86_64-unknown-linux-gnu.tar.gz"),
        ("linux", "arm64", "uv-aarch64-unknown-linux-gnu.tar.gz"),
        ("darwin", "x64", "uv-x86_64-apple-darwin.tar.gz"),
        ("darwin", "arm64", "uv-aarch64-apple-darwin.tar.gz"),
        ("windows", "x64", "uv-x86_64-pc-windows-msvc.zip"),
        ("windows", "arm64", "uv-aarch64-pc-windows-msvc.zip"),
    ],
)
def test_select_uv_archive_all_platforms(
    os_key: str, arch_key: str, expected_archive: str
) -> None:
    archive, url, sha = select_uv_archive(os_key, arch_key)
    assert archive == expected_archive
    assert url == f"https://github.com/astral-sh/uv/releases/download/{PINNED_UV_VERSION}/{expected_archive}"
    assert sha == PINNED_UV_SHA256[expected_archive]
    assert len(sha) == 64


@pytest.mark.parametrize(
    ("os_key", "arch_key", "expected_archive"),
    [
        ("linux", "x64", f"node-v{PINNED_NODE_VERSION}-linux-x64.tar.xz"),
        ("linux", "arm64", f"node-v{PINNED_NODE_VERSION}-linux-arm64.tar.xz"),
        ("darwin", "x64", f"node-v{PINNED_NODE_VERSION}-darwin-x64.tar.gz"),
        ("darwin", "arm64", f"node-v{PINNED_NODE_VERSION}-darwin-arm64.tar.gz"),
        ("windows", "x64", f"node-v{PINNED_NODE_VERSION}-win-x64.zip"),
        ("windows", "arm64", f"node-v{PINNED_NODE_VERSION}-win-arm64.zip"),
    ],
)
def test_select_node_archive_all_platforms(
    os_key: str, arch_key: str, expected_archive: str
) -> None:
    archive, url, sha = select_node_archive(os_key, arch_key)
    assert archive == expected_archive
    assert url == f"https://nodejs.org/dist/v{PINNED_NODE_VERSION}/{expected_archive}"
    assert sha == PINNED_NODE_SHA256[expected_archive]
    assert len(sha) == 64


@pytest.mark.parametrize(
    ("os_key", "arch_key"),
    [
        ("freebsd", "x64"),
        ("linux", "riscv64"),
        ("plan9", "arm64"),
    ],
)
def test_select_runtime_archive_unsupported_raises_value_error(
    os_key: str, arch_key: str
) -> None:
    with pytest.raises(ValueError, match="Unsupported platform"):
        select_uv_archive(os_key, arch_key)
    with pytest.raises(ValueError, match="Unsupported platform"):
        select_node_archive(os_key, arch_key)


# ── 2. Verified Download Helper ──────────────────────────────────────────────


def test_download_verified_archive_valid_and_mismatch_deletes_partial(tmp_path: Path) -> None:
    payload = b"splitch-runtime-archive-bytes-" * 128
    good_sha = hashlib.sha256(payload).hexdigest()
    bad_sha = "0" * 64

    with _loopback_file_server(
        {"/runtime.tar.gz": (200, payload, "application/octet-stream")}
    ) as base_url:
        dest_ok = tmp_path / "ok.tar.gz"
        _download_verified_archive(f"{base_url}/runtime.tar.gz", dest_ok, good_sha.upper())
        assert dest_ok.is_file()
        assert dest_ok.read_bytes() == payload

        dest_bad = tmp_path / "bad.tar.gz"
        with pytest.raises(ValueError, match="SHA-256 mismatch"):
            _download_verified_archive(f"{base_url}/runtime.tar.gz", dest_bad, bad_sha)
        assert not dest_bad.exists()


# ── 3. update_managed_runtime("uv" | "node") ────────────────────────────────


def test_update_managed_runtime_skips_unmanaged_and_up_to_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform == "win32":
        pytest.skip("Fake text scripts cannot execute as .exe PE binaries on Windows")
    data_root = tmp_path / "data_root"
    home_dir = tmp_path / "home"
    home_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(data_root))
    monkeypatch.setenv("HOME", str(home_dir))

    # No managed binaries -> both skip cleanly without touching system PATH binaries
    res_uv_skip = update_managed_runtime("uv")
    assert res_uv_skip.ok is True
    assert res_uv_skip.action == "skip"
    assert res_uv_skip.updated is False
    assert "no Splitch-managed uv installation found" in res_uv_skip.steps[0]

    res_node_skip = update_managed_runtime("node")
    assert res_node_skip.ok is True
    assert res_node_skip.action == "skip"
    assert res_node_skip.updated is False
    assert "no Splitch-managed Node.js installation found" in res_node_skip.steps[0]

    # Already at pinned version -> skip
    uv_bin = data_root / "bin" / "uv"
    node_bin = data_root / "node" / "bin" / "node"
    _write_fake_cli(uv_bin, f"uv {PINNED_UV_VERSION} (current)")
    _write_fake_cli(node_bin, f"v{PINNED_NODE_VERSION}")

    uv_cur = update_managed_runtime("uv")
    assert uv_cur.ok is True
    assert uv_cur.action == "skip"
    assert uv_cur.updated is False
    assert uv_cur.current_version == PINNED_UV_VERSION

    node_cur = update_managed_runtime("node")
    assert node_cur.ok is True
    assert node_cur.action == "skip"
    assert node_cur.updated is False
    assert node_cur.current_version == PINNED_NODE_VERSION


def test_update_managed_runtime_sha256_mismatch_leaves_existing_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform == "win32":
        pytest.skip("Fake text scripts cannot execute as .exe PE binaries on Windows")
    data_root = tmp_path / "data_root"
    home_dir = tmp_path / "home"
    home_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(data_root))
    monkeypatch.setenv("HOME", str(home_dir))

    uv_bin = data_root / "bin" / "uv"
    node_bin = data_root / "node" / "bin" / "node"
    _write_fake_cli(uv_bin, "uv 0.13.4 (old)")
    _write_fake_cli(node_bin, "v22.13.0")
    orig_uv_bytes = uv_bin.read_bytes()
    orig_node_bytes = node_bin.read_bytes()

    _, uv_url, _ = select_uv_archive()
    _, node_url, _ = select_node_archive()

    with _loopback_file_server(
        {
            "/bad-uv": (200, b"corrupt-uv-payload", "application/octet-stream"),
            "/bad-node": (200, b"corrupt-node-payload", "application/octet-stream"),
        }
    ) as base_url:
        _redirect_httpx_to_loopback(
            monkeypatch, base_url, {uv_url: "/bad-uv", node_url: "/bad-node"}
        )

        uv_res = update_managed_runtime("uv")
        assert uv_res.ok is False
        assert uv_res.action == "error"
        assert uv_res.updated is False
        assert uv_res.error is not None and "SHA-256 mismatch" in uv_res.error
        assert uv_bin.read_bytes() == orig_uv_bytes

        node_res = update_managed_runtime("node")
        assert node_res.ok is False
        assert node_res.action == "error"
        assert node_res.updated is False
        assert node_res.error is not None and "SHA-256 mismatch" in node_res.error
        assert node_bin.read_bytes() == orig_node_bytes


def test_update_managed_runtime_real_archive_swap_uv_and_node(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform == "win32":
        pytest.skip("Fake text scripts cannot execute as .exe PE binaries on Windows")
    data_root = tmp_path / "data_root"
    home_dir = tmp_path / "home"
    home_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(data_root))
    monkeypatch.setenv("HOME", str(home_dir))

    uv_bin = data_root / "bin" / "uv"
    uvx_bin = data_root / "bin" / "uvx"
    node_bin = data_root / "node" / "bin" / "node"
    _write_fake_cli(uv_bin, "uv 0.13.4 (old)")
    _write_fake_cli(uvx_bin, "uvx 0.13.4 (old)")
    _write_fake_cli(node_bin, "v22.13.0")

    uv_archive, uv_url, _ = select_uv_archive()
    node_archive, node_url, _ = select_node_archive()

    new_uv_script = f"#!/usr/bin/env sh\nprintf 'uv {PINNED_UV_VERSION} (updated)\\n'\n".encode()
    new_uvx_script = f"#!/usr/bin/env sh\nprintf 'uvx {PINNED_UV_VERSION} (updated)\\n'\n".encode()
    new_node_script = f"#!/usr/bin/env sh\nprintf 'v{PINNED_NODE_VERSION}\\n'\n".encode()

    uv_pkg_dir = uv_archive.removesuffix(".tar.gz").removesuffix(".zip")
    uv_bytes = _build_archive_bytes(
        uv_archive,
        {
            f"{uv_pkg_dir}/uv": new_uv_script,
            f"{uv_pkg_dir}/uvx": new_uvx_script,
        },
    )
    node_pkg_dir = (
        node_archive.removesuffix(".tar.xz").removesuffix(".tar.gz").removesuffix(".zip")
    )
    node_bytes = _build_archive_bytes(
        node_archive,
        {
            f"{node_pkg_dir}/bin/node": new_node_script,
            f"{node_pkg_dir}/lib/marker.txt": b"node-22.14.0-lib",
        },
    )

    monkeypatch.setitem(PINNED_UV_SHA256, uv_archive, hashlib.sha256(uv_bytes).hexdigest())
    monkeypatch.setitem(PINNED_NODE_SHA256, node_archive, hashlib.sha256(node_bytes).hexdigest())

    with _loopback_file_server(
        {
            f"/{uv_archive}": (200, uv_bytes, "application/octet-stream"),
            f"/{node_archive}": (200, node_bytes, "application/octet-stream"),
        }
    ) as base_url:
        _redirect_httpx_to_loopback(
            monkeypatch,
            base_url,
            {uv_url: f"/{uv_archive}", node_url: f"/{node_archive}"},
        )

        uv_res = update_managed_runtime("uv")
        assert uv_res.ok is True, uv_res.error
        assert uv_res.action == "update"
        assert uv_res.updated is True
        assert uv_res.previous_version == "0.13.4"
        assert uv_res.current_version == PINNED_UV_VERSION
        assert uv_bin.read_bytes() == new_uv_script
        assert uvx_bin.read_bytes() == new_uvx_script
        assert os.access(uv_bin, os.X_OK)

        node_res = update_managed_runtime("node")
        assert node_res.ok is True, node_res.error
        assert node_res.action == "update"
        assert node_res.updated is True
        assert node_res.previous_version == "22.13.0"
        assert node_res.current_version == PINNED_NODE_VERSION
        assert node_bin.read_bytes() == new_node_script
        assert (data_root / "node" / "lib" / "marker.txt").read_bytes() == b"node-22.14.0-lib"
        assert not (data_root / ".node.old").exists()
        assert not (data_root / ".node.new").exists()

        # Subsequent call without force=True skips as already up to date
        assert update_managed_runtime("uv").action == "skip"
        assert update_managed_runtime("node").action == "skip"

        # force=True updates again even when already at pinned version
        uv_forced = update_managed_runtime("uv", force=True)
        assert uv_forced.ok is True
        assert uv_forced.action == "update"
        assert uv_forced.updated is True


# ── 4. perform_update Integration & UpdateSummary Wiring ─────────────────────


def _init_test_git_checkout(tmp_path: Path) -> Path:
    bare = tmp_path / "origin.git"
    work = tmp_path / "repo"
    subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
    subprocess.run(["git", "init", "-b", "main", str(work)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "config", "user.email", "ci@example.com"], check=True)
    subprocess.run(["git", "-C", str(work), "config", "user.name", "CI"], check=True)
    (work / "pyproject.toml").write_text('[project]\nname = "splitch"\n', encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "add", "pyproject.toml"], check=True)
    subprocess.run(["git", "-C", str(work), "commit", "-m", "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "remote", "add", "origin", str(bare)], check=True)
    subprocess.run(["git", "-C", str(work), "push", "-u", "origin", "main"], check=True, capture_output=True)
    return work


def test_perform_update_check_only_and_with_engine_managed_runtimes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform == "win32":
        pytest.skip("Fake text scripts cannot execute as .exe PE binaries on Windows")
    data_root = tmp_path / "data_root"
    home_dir = tmp_path / "home"
    home_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(data_root))
    monkeypatch.setenv("HOME", str(home_dir))
    monkeypatch.delenv("SPLITCH_UPDATE_REMOTE", raising=False)

    repo = _init_test_git_checkout(tmp_path)
    uv_bin = data_root / "bin" / "uv"
    node_bin = data_root / "node" / "bin" / "node"
    _write_fake_cli(uv_bin, "uv 0.13.4 (old)")
    _write_fake_cli(node_bin, "v22.13.0")

    # Seed engine.json matching loopback llama.cpp tag and host backend so install_or_update_engine is a noop
    from backend.shared.engines import detect_engine_hardware

    host_backend, _ = detect_engine_hardware()
    write_engine_meta({"engine": "llama.cpp", "tag": "b5000", "backend": host_backend})

    uv_archive, uv_url, _ = select_uv_archive()
    node_archive, node_url, _ = select_node_archive()
    uv_pkg_dir = uv_archive.removesuffix(".tar.gz").removesuffix(".zip")
    node_pkg_dir = (
        node_archive.removesuffix(".tar.xz").removesuffix(".tar.gz").removesuffix(".zip")
    )
    uv_bytes = _build_archive_bytes(
        uv_archive,
        {f"{uv_pkg_dir}/uv": f"#!/usr/bin/env sh\nprintf 'uv {PINNED_UV_VERSION}\\n'\n".encode()},
    )
    node_bytes = _build_archive_bytes(
        node_archive,
        {f"{node_pkg_dir}/bin/node": f"#!/usr/bin/env sh\nprintf 'v{PINNED_NODE_VERSION}\\n'\n".encode()},
    )
    monkeypatch.setitem(PINNED_UV_SHA256, uv_archive, hashlib.sha256(uv_bytes).hexdigest())
    monkeypatch.setitem(PINNED_NODE_SHA256, node_archive, hashlib.sha256(node_bytes).hexdigest())

    llama_rel = json.dumps({"tag_name": "b5000", "assets": []}).encode("utf-8")

    with _loopback_file_server(
        {
            "/llama-latest": (200, llama_rel, "application/json"),
            f"/{uv_archive}": (200, uv_bytes, "application/octet-stream"),
            f"/{node_archive}": (200, node_bytes, "application/octet-stream"),
        }
    ) as base_url:
        _redirect_httpx_to_loopback(
            monkeypatch,
            base_url,
            {
                "https://api.github.com/repos/ggml-org/llama.cpp/releases/latest": "/llama-latest",
                f"https://api.github.com/repos/ggml-org/llama.cpp/releases/tags/{TESTED_ENGINE_VERSIONS['llama.cpp']}": "/llama-latest",
                uv_url: f"/{uv_archive}",
                node_url: f"/{node_archive}",
            },
        )

        # check_only=True + with_engine=True reports available managed runtime updates
        chk = perform_update(app_dir=repo, check_only=True, with_engine=True)
        assert chk.ok is True
        joined_chk = "\n".join(chk.steps)
        assert f"Managed runtime update available: uv 0.13.4 -> {PINNED_UV_VERSION}" in joined_chk
        assert f"Managed runtime update available: Node.js 22.13.0 -> {PINNED_NODE_VERSION}" in joined_chk

        # Full perform_update with with_engine=True updates both managed runtimes and marks updated=True
        res = perform_update(
            app_dir=repo,
            with_engine=True,
            sync_deps=False,
            rebuild_ui=False,
            restart_services=False,
        )
        assert res.ok is True, res.error
        assert res.updated is True
        joined_res = "\n".join(res.steps)
        assert f"Updated managed uv: 0.13.4 -> {PINNED_UV_VERSION}" in joined_res
        assert f"Updated managed Node.js: 22.13.0 -> {PINNED_NODE_VERSION}" in joined_res


@pytest.mark.asyncio
async def test_update_summary_runtime_update_available_wired_in_telemetry_and_router(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform == "win32":
        pytest.skip("Fake text scripts cannot execute as .exe PE binaries on Windows")
    data_root = tmp_path / "data_root"
    home_dir = tmp_path / "home"
    home_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(data_root))
    monkeypatch.setenv("HOME", str(home_dir))

    _write_fake_cli(data_root / "bin" / "uv", "uv 0.13.4 (old)")
    repo = _init_test_git_checkout(tmp_path / "git_test")
    (data_root / "install_meta.json").write_text(
        json.dumps({"install_dir": str(repo)}), encoding="utf-8"
    )

    llama_rel = json.dumps({"tag_name": "b5000", "assets": []}).encode("utf-8")
    with _loopback_file_server(
        {"/llama-latest": (200, llama_rel, "application/json")}
    ) as base_url:
        _redirect_httpx_to_loopback(
            monkeypatch,
            base_url,
            {"https://api.github.com/repos/ggml-org/llama.cpp/releases/latest": "/llama-latest"},
        )
        cluster = ClusterState(SplitchConfig(), data_dir=tmp_path / "cluster_data")
        summary = await cluster.refresh_update_summary(fetch_remote=True)
        assert summary.runtime_update_available is True
        assert cluster.update_summary is not None
        assert cluster.update_summary.runtime_update_available is True

    # Router /api/system/update-status?fetch=true preserves prev_rt_avail
    orig_cluster = router_app_mod.cluster
    try:
        test_cluster = ClusterState(SplitchConfig(), data_dir=tmp_path / "router_data")
        test_cluster.update_summary = UpdateSummary(
            update_available=False,
            engine_update_available=False,
            runtime_update_available=True,
            latest_llama_tag="b5000",
        )
        router_app_mod.cluster = test_cluster
        transport = httpx.ASGITransport(app=router_app_mod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            r = await client.get("/api/system/update-status", params={"fetch": "true"})
            assert r.status_code == 200, r.text
        assert test_cluster.update_summary is not None
        assert test_cluster.update_summary.runtime_update_available is True
    finally:
        router_app_mod.cluster = orig_cluster


# ── 5. Cross-OS KV Cache Save Path Priority & Engine Runtime Config ──────────


def test_kv_cache_dir_priority_and_engine_runtime_config_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_root = tmp_path / "data_root"
    storage_root = tmp_path / "models"
    storage_root.mkdir(parents=True, exist_ok=True)
    # Point HOME away from real systemd/launchd user units so supported=False works cross-OS
    fake_home = tmp_path / "home_no_systemd"
    fake_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(data_root))
    monkeypatch.delenv("SPLITCH_KV_CACHE_DIR", raising=False)
    monkeypatch.setattr(agent_main, "STORAGE_PATH", str(storage_root))
    monkeypatch.setattr(agent_main, "AGENT_TOKEN", None)
    monkeypatch.setattr(agent_main, "ROUTER_PUBLIC_KEY", None)

    # 1. Default path when neither env nor engine_runtime.json sets slot_save_path
    assert kv_cache_dir(storage_root) == storage_root / ".splitch_kv_cache"

    tc = TestClient(agent_main.app)

    # 2. Custom slot_save_path via POST /engine/runtime-config creates dir & updates /kv/status
    custom_kv = tmp_path / "fast_nvme" / "kv_slots"
    r_set = tc.post(
        "/engine/runtime-config",
        json={
            "ctx_size": 8192,
            "kv_paging_enabled": True,
            "slot_save_path": str(custom_kv),
            "apply_restart": False,
        },
    )
    assert r_set.status_code == 200, r_set.text
    body = r_set.json()
    assert body["supported"] is False
    assert body["slot_save_path"] == str(custom_kv)
    assert custom_kv.is_dir()
    assert kv_cache_dir(storage_root) == custom_kv

    r_kv = tc.get("/kv/status")
    assert r_kv.status_code == 200, r_kv.text
    assert r_kv.json()["cache_dir"] == str(custom_kv)

    # 3. SPLITCH_KV_CACHE_DIR env var overrides engine_runtime.json slot_save_path
    env_kv = tmp_path / "env_override_kv"
    monkeypatch.setenv("SPLITCH_KV_CACHE_DIR", str(env_kv))
    assert kv_cache_dir(storage_root) == env_kv
    assert tc.get("/kv/status").json()["cache_dir"] == str(env_kv)
    monkeypatch.delenv("SPLITCH_KV_CACHE_DIR", raising=False)

    # 4. Null-byte path and uncreatable path (under regular file) rejected with HTTP 400
    r_null = tc.post(
        "/engine/runtime-config",
        json={"kv_paging_enabled": True, "slot_save_path": "/tmp/bad\x00kv"},
    )
    assert r_null.status_code == 400
    assert "null byte" in r_null.json()["detail"].lower()

    blocker_file = tmp_path / "regular_file"
    blocker_file.write_text("not a dir", encoding="utf-8")
    r_oserr = tc.post(
        "/engine/runtime-config",
        json={"kv_paging_enabled": True, "slot_save_path": str(blocker_file / "nested_kv")},
    )
    assert r_oserr.status_code == 400
    assert "Cannot create KV cache save path" in r_oserr.json()["detail"]

    # Rejected 400 requests must NOT corrupt previously persisted engine_runtime.json
    assert kv_cache_dir(storage_root) == custom_kv
    assert tc.get("/kv/status").json()["cache_dir"] == str(custom_kv)

    # 5. Clearing slot_save_path back to "" resets to default <storage_root>/.splitch_kv_cache
    r_clear = tc.post(
        "/engine/runtime-config",
        json={"kv_paging_enabled": True, "slot_save_path": "", "apply_restart": False},
    )
    assert r_clear.status_code == 200, r_clear.text
    default_kv = storage_root / ".splitch_kv_cache"
    assert r_clear.json()["slot_save_path"] == str(default_kv)
    assert default_kv.is_dir()
    assert kv_cache_dir(storage_root) == default_kv
    assert tc.get("/kv/status").json()["cache_dir"] == str(default_kv)


# ── 6. Post-Swap Smoke Checks, Auto-Rollback & Engine Update Channels ────────


def _write_archive_file(path: Path, files: dict[str, bytes]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_build_archive_bytes(path.name, files))
    return path


def _redirect_httpx_client_to_loopback(
    monkeypatch: pytest.MonkeyPatch,
    base_url: str,
    url_to_path: dict[str, str],
) -> None:
    """Redirect httpx.Client requests to a real local loopback HTTP server."""
    orig_client = httpx.Client

    def _mapped(url: str) -> str:
        for prefix_or_exact, local_path in url_to_path.items():
            if url == prefix_or_exact:
                return f"{base_url}{local_path}"
            if prefix_or_exact.endswith("/") and url.startswith(prefix_or_exact):
                return f"{base_url}{local_path}{url[len(prefix_or_exact):]}"
            if url.startswith(prefix_or_exact):
                return f"{base_url}{local_path}"
        return url

    class _LoopbackClient(orig_client):
        def get(self, url: Any, *args: Any, **kwargs: Any) -> httpx.Response:
            return super().get(_mapped(str(url)), *args, **kwargs)

        def stream(self, method: str, url: Any, *args: Any, **kwargs: Any):
            return super().stream(method, _mapped(str(url)), *args, **kwargs)

    monkeypatch.setattr(httpx, "Client", _LoopbackClient)


def test_llama_post_swap_smoke_check_and_auto_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform == "win32":
        pytest.skip("Fake POSIX sh scripts cannot execute as .exe binaries on Windows")

    data_root = tmp_path / "data_root"
    bin_dir = tmp_path / "bin"
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(data_root))

    all_flags = " ".join(LLAMA_REQUIRED_FLAGS)
    good_script = (
        "#!/usr/bin/env sh\n"
        'case "$*" in\n'
        "  *--version*) printf 'version: 1.0.0-dev (build 13000, commit aaa1111)\\n' ;;\n"
        f"  *--help*) printf 'usage: llama-server --host 0.0.0.0 --port 8081 {all_flags}\\n' ;;\n"
        "esac\n"
    ).encode()
    good_tar = _write_archive_file(
        tmp_path / "llama-b13000-bin-ubuntu-x64.tar.gz",
        {"build/bin/llama-server": good_script},
    )

    res_ok = install_llama_from_archives(
        tag="b13000",
        main_archive=good_tar,
        backend="cpu",
        bin_dir=bin_dir,
    )
    assert res_ok.ok is True, res_ok.error
    assert res_ok.current_tag == "b13000"
    installed_bin = Path(res_ok.binary_path)
    assert installed_bin.is_file()
    assert installed_bin.read_bytes() == good_script
    orig_meta = read_engine_meta()
    assert orig_meta["tag"] == "b13000"
    orig_sha = orig_meta["binary_sha256"]

    # a) Attempt upgrade to broken binary (exits 1 on --version) -> auto-rollback
    broken_script = (
        b"#!/usr/bin/env sh\n"
        b"printf 'fatal: broken binary\\n' >&2\n"
        b"exit 1\n"
    )
    broken_tar = _write_archive_file(
        tmp_path / "llama-b13999-bin-ubuntu-x64.tar.gz",
        {"build/bin/llama-server": broken_script},
    )
    res_fail = install_llama_from_archives(
        tag="b13999",
        main_archive=broken_tar,
        backend="cpu",
        bin_dir=bin_dir,
    )
    assert res_fail.ok is False
    assert res_fail.error is not None
    assert "rolled back" in res_fail.error.lower()
    assert installed_bin.read_bytes() == good_script
    assert read_engine_meta()["tag"] == "b13000"
    assert read_engine_meta()["binary_sha256"] == orig_sha

    # b) Attempt upgrade to binary that drops --slot-save-path from --help -> auto-rollback
    flags_without_slot = " ".join(f for f in LLAMA_REQUIRED_FLAGS if f != "--slot-save-path")
    breaking_cli_script = (
        "#!/usr/bin/env sh\n"
        'case "$*" in\n'
        "  *--version*) printf 'version: 1.0.0-dev (build 14000, commit bbb2222)\\n' ;;\n"
        f"  *--help*) printf 'usage: llama-server --host 0.0.0.0 --port 8081 {flags_without_slot}\\n' ;;\n"
        "esac\n"
    ).encode()
    breaking_tar = _write_archive_file(
        tmp_path / "llama-b14000-bin-ubuntu-x64.tar.gz",
        {"build/bin/llama-server": breaking_cli_script},
    )
    res_flag_fail = install_llama_from_archives(
        tag="b14000",
        main_archive=breaking_tar,
        backend="cpu",
        bin_dir=bin_dir,
    )
    assert res_flag_fail.ok is False
    assert res_flag_fail.error is not None
    assert "missing required flag" in res_flag_fail.error.lower()
    assert "--slot-save-path" in res_flag_fail.error
    assert "rolled back" in res_flag_fail.error.lower()
    assert installed_bin.read_bytes() == good_script
    assert read_engine_meta()["tag"] == "b13000"
    assert read_engine_meta()["binary_sha256"] == orig_sha


def test_sd_post_swap_smoke_check_and_auto_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform == "win32":
        pytest.skip("Fake POSIX sh scripts cannot execute as .exe binaries on Windows")

    data_root = tmp_path / "data_root"
    bin_dir = tmp_path / "bin"
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(data_root))

    good_sd = (
        b"#!/usr/bin/env sh\n"
        b"printf 'usage: sd-server --listen-ip 0.0.0.0 --listen-port 8082\\n'\n"
    )
    good_tar = _write_archive_file(
        tmp_path / "sd-master-1281-bin-ubuntu-x64.tar.gz",
        {"bin/sd-server": good_sd},
    )
    res_ok = install_sd_from_archives(
        tag="master-1281-b76a6c3",
        main_archive=good_tar,
        backend="cpu",
        bin_dir=bin_dir,
    )
    assert res_ok.ok is True, res_ok.error
    installed_sd = Path(res_ok.binary_path)
    assert installed_sd.read_bytes() == good_sd
    assert read_sd_engine_meta()["tag"] == "master-1281-b76a6c3"

    crashing_sd = (
        b"#!/usr/bin/env sh\n"
        b"printf 'sd-server: error while loading shared libraries: libmissing.so\\n' >&2\n"
        b"exit 127\n"
    )
    bad_tar = _write_archive_file(
        tmp_path / "sd-master-1299-bin-ubuntu-x64.tar.gz",
        {"bin/sd-server": crashing_sd},
    )
    res_fail = install_sd_from_archives(
        tag="master-1299-broken",
        main_archive=bad_tar,
        backend="cpu",
        bin_dir=bin_dir,
    )
    assert res_fail.ok is False
    assert res_fail.error is not None
    assert "rolled back" in res_fail.error.lower()
    assert installed_sd.read_bytes() == good_sd
    assert read_sd_engine_meta()["tag"] == "master-1281-b76a6c3"


def test_strata_post_swap_smoke_check_and_auto_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform == "win32":
        pytest.skip("Fake POSIX sh scripts cannot execute as .exe binaries on Windows")

    plat = strata_platform_key()
    if not plat:
        pytest.skip("Unsupported test platform for Strata manifest")

    data_root = tmp_path / "data_root"
    bin_dir = tmp_path / "bin"
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(data_root))

    good_strata = b"#!/usr/bin/env sh\nprintf 'strata 0.1.89\\n'\n"
    good_archive_name = f"strata-control-0.1.89-{plat}.tar.gz"
    good_bytes = _build_archive_bytes(good_archive_name, {"strata": good_strata})
    good_sha = hashlib.sha256(good_bytes).hexdigest()
    good_manifest = f"{plat} 0.1.89 {good_archive_name} {good_sha} {len(good_bytes)}\n".encode()

    crashing_strata = b"#!/usr/bin/env sh\nprintf 'strata crash\\n' >&2\nexit 1\n"
    bad_archive_name = f"strata-control-0.1.90-{plat}.tar.gz"
    bad_bytes = _build_archive_bytes(bad_archive_name, {"strata": crashing_strata})
    bad_sha = hashlib.sha256(bad_bytes).hexdigest()
    bad_manifest = f"{plat} 0.1.90 {bad_archive_name} {bad_sha} {len(bad_bytes)}\n".encode()

    bad_same_ver_bytes = _build_archive_bytes(good_archive_name, {"strata": crashing_strata})
    bad_same_ver_sha = hashlib.sha256(bad_same_ver_bytes).hexdigest()
    bad_same_ver_manifest = (
        f"{plat} 0.1.89 {good_archive_name} {bad_same_ver_sha} {len(bad_same_ver_bytes)}\n"
    ).encode()

    with _loopback_file_server(
        {
            "/v0.1.89/install-manifest.txt": (200, good_manifest, "text/plain"),
            f"/v0.1.89/{good_archive_name}": (200, good_bytes, "application/octet-stream"),
            "/v0.1.90/install-manifest.txt": (200, bad_manifest, "text/plain"),
            f"/v0.1.90/{bad_archive_name}": (200, bad_bytes, "application/octet-stream"),
            "/v0.1.89-broken/install-manifest.txt": (200, bad_same_ver_manifest, "text/plain"),
            f"/v0.1.89-broken/{good_archive_name}": (
                200,
                bad_same_ver_bytes,
                "application/octet-stream",
            ),
        }
    ) as base_url:
        _redirect_httpx_client_to_loopback(
            monkeypatch,
            base_url,
            {
                "https://github.com/Niko1221/Strata/releases/download/v0.1.89/": "/v0.1.89/",
                "https://github.com/Niko1221/Strata/releases/download/v0.1.90/": "/v0.1.90/",
                "https://github.com/Niko1221/Strata/releases/download/v0.1.99-broken/": "/v0.1.89-broken/",
            },
        )

        # 1. Install working strata 0.1.89
        res_ok = install_or_update_strata(version="0.1.89", bin_dir=bin_dir)
        assert res_ok.ok is True, res_ok.error
        assert res_ok.current_tag == "0.1.89"
        v89_dir = managed_strata_dir() / "terminal" / "0.1.89"
        assert (v89_dir / "strata").read_bytes() == good_strata
        assert read_strata_engine_meta()["version"] == "0.1.89"

        # 2. Attempt upgrade to crashing 0.1.90 -> fails smoke check, 0.1.90 removed, 0.1.89 intact
        res_fail = install_or_update_strata(version="0.1.90", bin_dir=bin_dir)
        assert res_fail.ok is False
        assert res_fail.error is not None and "smoke check failed" in res_fail.error.lower()
        assert not (managed_strata_dir() / "terminal" / "0.1.90").exists()
        assert (v89_dir / "strata").read_bytes() == good_strata
        assert read_strata_engine_meta()["version"] == "0.1.89"

        # 3. Same-version broken replacement (force=True) -> rolls back 0.1.89 backup directory
        res_same_fail = install_or_update_strata(
            version="0.1.99-broken", bin_dir=bin_dir, force=True
        )
        assert res_same_fail.ok is False
        assert res_same_fail.error is not None
        assert "rolled back" in res_same_fail.error.lower()
        assert (v89_dir / "strata").read_bytes() == good_strata
        assert read_strata_engine_meta()["version"] == "0.1.89"


def test_engine_channel_and_target_version_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SPLITCH_ENGINE_CHANNEL", raising=False)

    assert resolve_engine_channel() == "tested"
    assert resolve_engine_channel("latest") == "latest"
    assert resolve_engine_channel("unexpected") == "tested"

    for engine_name, pinned_ver in TESTED_ENGINE_VERSIONS.items():
        assert resolve_target_engine_version(engine_name) == pinned_ver
        assert resolve_target_engine_version(engine_name, channel="tested") == pinned_ver
        assert resolve_target_engine_version(engine_name, channel="latest") == "latest"
        assert (
            resolve_target_engine_version(
                engine_name, channel="tested", explicit_version="b5000"
            )
            == "b5000"
        )
        assert (
            resolve_target_engine_version(
                engine_name, channel="latest", explicit_version="b5000"
            )
            == "b5000"
        )

    assert resolve_target_engine_version("ollama", channel="tested") == "latest"

    monkeypatch.setenv("SPLITCH_ENGINE_CHANNEL", "latest")
    assert resolve_engine_channel() == "latest"
    assert resolve_target_engine_version("llama.cpp") == "latest"
    assert resolve_engine_channel("tested") == "tested"
    assert resolve_target_engine_version("llama.cpp", channel="tested") == TESTED_ENGINE_VERSIONS["llama.cpp"]


def test_settings_api_persists_engine_channel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SPLITCH_ENGINE_CHANNEL", raising=False)
    data_dir = tmp_path / "router_data"
    data_dir.mkdir(parents=True, exist_ok=True)

    app = FastAPI()
    app.include_router(
        build_settings_router(
            ClusterState(SplitchConfig(), data_dir=data_dir),
            data_dir,
            api_key_getter=lambda: "",
        )
    )
    tc = TestClient(app)

    r_init = tc.get("/api/settings")
    assert r_init.status_code == 200
    assert r_init.json()["engine_channel"] == "tested"

    r_patch = tc.patch("/api/settings", json={"engine_channel": "latest"})
    assert r_patch.status_code == 200
    assert r_patch.json()["engine_channel"] == "latest"

    settings_file = data_dir / "settings.json"
    assert settings_file.is_file()
    persisted = json.loads(settings_file.read_text(encoding="utf-8"))
    assert persisted["engine_channel"] == "latest"

    r_get = tc.get("/api/settings")
    assert r_get.status_code == 200
    assert r_get.json()["engine_channel"] == "latest"

    # Rebuilding settings router on a fresh cluster reloads engine_channel from settings.json
    monkeypatch.delenv("SPLITCH_ENGINE_CHANNEL", raising=False)
    app_restarted = FastAPI()
    app_restarted.include_router(
        build_settings_router(
            ClusterState(SplitchConfig(), data_dir=data_dir),
            data_dir,
            api_key_getter=lambda: "",
        )
    )
    tc_restarted = TestClient(app_restarted)
    assert tc_restarted.get("/api/settings").json()["engine_channel"] == "latest"

    r_bad = tc.patch("/api/settings", json={"engine_channel": "nightly"})
    assert r_bad.status_code == 422

    r_back = tc.patch("/api/settings", json={"engine_channel": "tested"})
    assert r_back.status_code == 200
    assert json.loads(settings_file.read_text(encoding="utf-8"))["engine_channel"] == "tested"
    assert tc.get("/api/settings").json()["engine_channel"] == "tested"


# ── 7. Windows Desktop Shortcut Discovery & Batched Icon Sync ───────────────


def test_windows_desktop_dirs_discovers_and_deduplicates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    fake_home = tmp_path / "home"
    local_desk = fake_home / "Desktop"
    local_desk.mkdir(parents=True)

    od_root = tmp_path / "OneDrive"
    od_desk = od_root / "Desktop"
    od_desk.mkdir(parents=True)

    monkeypatch.setattr(Path, "home", lambda: fake_home)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("OneDrive", str(od_root))
    # Duplicate OneDrive path and non-existent OneDriveConsumer path
    monkeypatch.setenv("OneDriveCommercial", str(od_root))
    monkeypatch.setenv("OneDriveConsumer", str(tmp_path / "MissingOneDrive"))

    dirs = _windows_desktop_dirs()
    assert local_desk in dirs
    assert od_desk in dirs
    assert (tmp_path / "MissingOneDrive" / "Desktop") not in dirs
    assert len(dirs) == len({str(d.resolve()).lower() for d in dirs})
    assert dirs.count(local_desk) == 1
    assert dirs.count(od_desk) == 1


def test_windows_splitch_shortcuts_discovers_all_inno_cli_onedrive_and_taskbar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    fake_home = tmp_path / "home"
    local_desk = fake_home / "Desktop"
    local_desk.mkdir(parents=True)

    od_root = tmp_path / "OneDrive"
    od_desk = od_root / "Desktop"
    od_desk.mkdir(parents=True)

    appdata = tmp_path / "AppData" / "Roaming"
    programs = appdata / "Microsoft" / "Windows" / "Start Menu" / "Programs"
    taskbar = (
        appdata
        / "Microsoft"
        / "Internet Explorer"
        / "Quick Launch"
        / "User Pinned"
        / "TaskBar"
    )

    monkeypatch.setattr(Path, "home", lambda: fake_home)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("OneDrive", str(od_root))
    monkeypatch.setenv("OneDriveCommercial", str(od_root))
    # Point OneDriveConsumer at fake_home to also verify Desktop shortcut deduplication
    monkeypatch.setenv("OneDriveConsumer", str(fake_home))
    monkeypatch.setenv("APPDATA", str(appdata))

    created = [
        local_desk / "Splitch.lnk",
        local_desk / "Splitch AI Orchestrator.lnk",
        od_desk / "Splitch AI Orchestrator.lnk",
        programs / "Splitch.lnk",
        programs / "Splitch AI Orchestrator" / "Splitch AI Orchestrator.lnk",
        programs / "Splitch AI Orchestrator" / "Splitch System Tray.lnk",
        programs / "Splitch AI Orchestrator" / "Splitch Doctor.lnk",
        programs / "Startup" / "Splitch Tray.lnk",
        taskbar / "Splitch AI Orchestrator.lnk",
    ]
    for p in created:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"lnk")

    missing = [
        od_desk / "Splitch.lnk",
        taskbar / "Splitch.lnk",
    ]

    found = _windows_splitch_shortcuts()
    for p in created:
        assert p in found
    for p in missing:
        assert p not in found
    assert len(found) == len({str(p.resolve()).lower() for p in found})


def test_desktop_shortcuts_installed_win32_inno_only_and_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    fake_home = tmp_path / "home"
    local_desk = fake_home / "Desktop"
    local_desk.mkdir(parents=True)
    appdata = tmp_path / "AppData" / "Roaming"
    appdata.mkdir(parents=True)

    monkeypatch.setattr(Path, "home", lambda: fake_home)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.delenv("OneDrive", raising=False)
    monkeypatch.delenv("OneDriveCommercial", raising=False)
    monkeypatch.delenv("OneDriveConsumer", raising=False)

    assert desktop_shortcuts_installed() is False

    inno_lnk = local_desk / "Splitch AI Orchestrator.lnk"
    inno_lnk.write_bytes(b"lnk")
    assert desktop_shortcuts_installed() is True


def test_sync_desktop_icons_win32_batches_powershell_and_returns_all_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    data_root = tmp_path / "data_root"
    fake_home = tmp_path / "home"
    local_desk = fake_home / "Desktop"
    local_desk.mkdir(parents=True)
    od_root = tmp_path / "OneDrive"
    od_desk = od_root / "Desktop"
    od_desk.mkdir(parents=True)
    appdata = tmp_path / "AppData" / "Roaming"
    programs = appdata / "Microsoft" / "Windows" / "Start Menu" / "Programs"
    taskbar = (
        appdata
        / "Microsoft"
        / "Internet Explorer"
        / "Quick Launch"
        / "User Pinned"
        / "TaskBar"
    )

    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(data_root))
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("OneDrive", str(od_root))
    monkeypatch.delenv("OneDriveCommercial", raising=False)
    monkeypatch.delenv("OneDriveConsumer", raising=False)
    monkeypatch.setenv("APPDATA", str(appdata))

    lnks = [
        local_desk / "Splitch.lnk",
        local_desk / "Splitch AI Orchestrator.lnk",
        od_desk / "Splitch AI Orchestrator.lnk",
        programs / "Splitch AI Orchestrator" / "Splitch AI Orchestrator.lnk",
        programs / "Splitch AI Orchestrator" / "Splitch System Tray.lnk",
        programs / "Splitch AI Orchestrator" / "Splitch Doctor.lnk",
        programs / "Startup" / "Splitch Tray.lnk",
        taskbar / "Splitch AI Orchestrator.lnk",
    ]
    for p in lnks:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"lnk")

    ps_exe = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
    monkeypatch.setattr(shutil, "which", lambda name: ps_exe if name == "powershell" else None)

    ps_calls: list[list[str]] = []

    def _fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        ps_calls.append(list(cmd))
        script = cmd[3]
        saved_lines = [str(p) for p in lnks if f"Write-Output '{p}'" in script]
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=0,
            stdout="\n".join(saved_lines) + "\n",
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", _fake_run)

    theme = {"scheme": "dark", "accent": "#22d3ee", "surface": "oled"}
    expected_tag = theme_tag(theme)
    res = sync_desktop_icons(theme, refresh_caches=False)

    assert res["ok"] is True
    assert res["platform"] == "win32"
    assert res["tag"] == expected_tag

    expected_ico = data_root / "icons" / f"splitch-{expected_tag}.ico"
    assert expected_ico.is_file()
    assert expected_ico.read_bytes()[:4] == b"\x00\x00\x01\x00"

    assert len(ps_calls) == 1
    assert ps_calls[0][0] == ps_exe
    assert ps_calls[0][1:3] == ["-NoProfile", "-Command"]
    ps_script = ps_calls[0][3]
    for p in lnks:
        assert f"$ws.CreateShortcut('{p}')" in ps_script
        assert f"$sc.IconLocation = '{expected_ico},0'" in ps_script
        assert str(p) in res["updated_paths"]

    assert str(expected_ico) in res["updated_paths"]
