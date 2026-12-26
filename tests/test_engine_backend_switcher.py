"""Spec-first independent verification tests for Splitch v0.76.0 (EB-1..EB-4).

Covers:
  - EB-1: EngineStatus backend fields, list_supported_backends_for_host(),
    get_engine_status() backend mismatch detection, and install_or_update_engine()
    backend switch behavior.
  - EB-2: run_doctor() engine backend check and doctor_registry
    "engine_backend_upgrade" rule with auto_fix=True.
  - EB-4: POST /api/system/engine/install validation, _assert_ui_update_allowed()
    enforcement, and execution via loopback HTTP release server.
  - Schema parity: UpdateSummary engine_backend_mismatch / installed_engine_backend /
    recommended_engine_backend fields.
"""

from __future__ import annotations

import hashlib
import http.server
import io
import json
import platform
import shutil
import sys
import tarfile
import threading
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

import backend.router.app as router_app
import backend.shared.engines as engines_mod
from backend.shared.doctor_registry import DOCTOR_REPAIRS, get_repair_rule
from backend.shared.engines import (
    EngineStatus,
    get_engine_status,
    install_or_update_engine,
    list_supported_backends_for_host,
)
from backend.shared.models.telemetry import UpdateSummary
from backend.shared.updater import run_doctor

_ORIG_HTTPX_CLIENT = httpx.Client


def _build_tar_gz_bytes(binary_name: str, script_text: str) -> tuple[bytes, str]:
    buf = io.BytesIO()
    payload = script_text.encode("utf-8")
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo(name=f"bin/{binary_name}")
        info.size = len(payload)
        info.mode = 0o755
        tf.addfile(info, io.BytesIO(payload))
    raw = buf.getvalue()
    return raw, hashlib.sha256(raw).hexdigest()


def _build_zip_bytes(binary_name: str, script_text: str) -> tuple[bytes, str]:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zinfo = zipfile.ZipInfo(binary_name)
        zinfo.external_attr = 0o755 << 16
        zf.writestr(zinfo, script_text.encode("utf-8"))
    raw = buf.getvalue()
    return raw, hashlib.sha256(raw).hexdigest()


@contextmanager
def _local_release_server(
    monkeypatch: pytest.MonkeyPatch,
    *,
    llama_tag: str = "b5500",
    sd_tag: str = "master-123-abc",
) -> Iterator[str]:
    """Start a real loopback HTTP server emulating GitHub releases & binary archives."""
    llama_tar, llama_sha = _build_tar_gz_bytes(
        "llama-server",
        "#!/usr/bin/env sh\necho 'version: 5500 (test)'\n",
    )
    sd_zip, sd_sha = _build_zip_bytes(
        "sd-server",
        "#!/usr/bin/env sh\necho 'sd-server test'\n",
    )

    server_holder: dict[str, str] = {}

    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def _send_json(self, code: int, obj: Any) -> None:
            body = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_bytes(self, code: int, raw: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            base = server_holder["base"]
            path = self.path.split("?", 1)[0]

            def _llama_assets_for(tag: str) -> list[dict[str, str]]:
                return [
                    {
                        "name": f"llama-{tag}-bin-ubuntu-vulkan-x64.tar.gz",
                        "browser_download_url": f"{base}/download/llama-vulkan.tar.gz",
                        "digest": f"sha256:{llama_sha}",
                    },
                    {
                        "name": f"llama-{tag}-bin-ubuntu-cuda-12.4-x64.tar.gz",
                        "browser_download_url": f"{base}/download/llama-cuda.tar.gz",
                        "digest": f"sha256:{llama_sha}",
                    },
                    {
                        "name": "cudart-llama-bin-ubuntu-cuda-12.4-x64.tar.gz",
                        "browser_download_url": f"{base}/download/llama-cudart.tar.gz",
                        "digest": f"sha256:{llama_sha}",
                    },
                    {
                        "name": f"llama-{tag}-bin-ubuntu-rocm-x64.tar.gz",
                        "browser_download_url": f"{base}/download/llama-rocm.tar.gz",
                        "digest": f"sha256:{llama_sha}",
                    },
                    {
                        "name": f"llama-{tag}-bin-ubuntu-sycl-x64.tar.gz",
                        "browser_download_url": f"{base}/download/llama-sycl.tar.gz",
                        "digest": f"sha256:{llama_sha}",
                    },
                    {
                        "name": f"llama-{tag}-bin-ubuntu-x64.tar.gz",
                        "browser_download_url": f"{base}/download/llama-cpu.tar.gz",
                        "digest": f"sha256:{llama_sha}",
                    },
                    {
                        "name": f"llama-{tag}-bin-macos-arm64.tar.gz",
                        "browser_download_url": f"{base}/download/llama-macos.tar.gz",
                        "digest": f"sha256:{llama_sha}",
                    },
                ]

            def _sd_assets_for(tag: str) -> list[dict[str, str]]:
                return [
                    {
                        "name": f"sd-{tag}-bin-Linux-Ubuntu-24.04-x86_64-vulkan.zip",
                        "browser_download_url": f"{base}/download/sd-vulkan.zip",
                        "digest": f"sha256:{sd_sha}",
                    },
                    {
                        "name": f"sd-{tag}-bin-Linux-Ubuntu-24.04-x86_64-cuda.zip",
                        "browser_download_url": f"{base}/download/sd-cuda.zip",
                        "digest": f"sha256:{sd_sha}",
                    },
                    {
                        "name": f"sd-{tag}-bin-Linux-Ubuntu-24.04-x86_64-rocm.zip",
                        "browser_download_url": f"{base}/download/sd-rocm.zip",
                        "digest": f"sha256:{sd_sha}",
                    },
                    {
                        "name": f"sd-{tag}-bin-Linux-Ubuntu-24.04-x86_64.zip",
                        "browser_download_url": f"{base}/download/sd-cpu.zip",
                        "digest": f"sha256:{sd_sha}",
                    },
                    {
                        "name": f"sd-{tag}-bin-Darwin-arm64.zip",
                        "browser_download_url": f"{base}/download/sd-macos.zip",
                        "digest": f"sha256:{sd_sha}",
                    },
                ]

            if path == "/repos/ggml-org/llama.cpp/releases":
                self._send_json(200, [{"tag_name": llama_tag, "assets": _llama_assets_for(llama_tag)}])
                return
            if path.startswith("/repos/ggml-org/llama.cpp/releases/tags/"):
                req_tag = path.rsplit("/", 1)[-1]
                self._send_json(200, {"tag_name": req_tag, "assets": _llama_assets_for(req_tag)})
                return
            if path == "/repos/leejet/stable-diffusion.cpp/releases":
                self._send_json(200, [{"tag_name": sd_tag, "assets": _sd_assets_for(sd_tag)}])
                return
            if path.startswith("/repos/leejet/stable-diffusion.cpp/releases/tags/"):
                req_tag = path.rsplit("/", 1)[-1]
                self._send_json(200, {"tag_name": req_tag, "assets": _sd_assets_for(req_tag)})
                return
            if path.startswith("/download/llama-"):
                self._send_bytes(200, llama_tar)
                return
            if path.startswith("/download/sd-"):
                self._send_bytes(200, sd_zip)
                return
            self._send_json(404, {"error": f"unhandled path: {path}"})

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    base_url = f"http://127.0.0.1:{port}"
    server_holder["base"] = base_url
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()

    class _LoopbackClient(_ORIG_HTTPX_CLIENT):
        def _rewrite(self, url: str) -> str:
            for prefix in ("https://api.github.com", "https://github.com"):
                if url.startswith(prefix):
                    return base_url + url[len(prefix) :]
            return url

        def get(self, url: Any, *args: Any, **kwargs: Any) -> httpx.Response:
            return super().get(self._rewrite(str(url)), *args, **kwargs)

        def stream(self, method: str, url: Any, *args: Any, **kwargs: Any) -> Any:
            return super().stream(method, self._rewrite(str(url)), *args, **kwargs)

    monkeypatch.setattr(httpx, "Client", _LoopbackClient)
    try:
        yield base_url
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2.0)


def _set_host_platform(
    monkeypatch: pytest.MonkeyPatch,
    *,
    sys_platform: str,
    system_name: str,
    machine_arch: str,
) -> None:
    monkeypatch.setattr(sys, "platform", sys_platform)
    monkeypatch.setattr(platform, "system", lambda: system_name)
    monkeypatch.setattr(platform, "machine", lambda: machine_arch)


# ── EB-1: EngineStatus, list_supported_backends_for_host, mismatch & switch ─


def test_engine_status_backend_fields_defaults_and_explicit() -> None:
    st_a = EngineStatus(platform="Linux", arch="x86_64", recommended_backend="cpu")
    st_b = EngineStatus(platform="Linux", arch="x86_64", recommended_backend="cpu")

    assert st_a.installed_backend == ""
    assert st_a.backend_mismatch is False
    assert st_a.supported_backends == []
    st_a.supported_backends.append("cpu")
    assert st_b.supported_backends == []

    st_custom = EngineStatus(
        platform="Windows",
        arch="AMD64",
        recommended_backend="vulkan",
        installed_backend="cpu",
        backend_mismatch=True,
        supported_backends=["auto", "cuda", "vulkan", "sycl", "cpu"],
    )
    dumped = st_custom.model_dump()
    assert dumped["installed_backend"] == "cpu"
    assert dumped["backend_mismatch"] is True
    assert dumped["supported_backends"] == ["auto", "cuda", "vulkan", "sycl", "cpu"]


def test_list_supported_backends_for_host_matrix(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_host_platform(
        monkeypatch,
        sys_platform="win32",
        system_name="Windows",
        machine_arch="AMD64",
    )
    win_backends = list_supported_backends_for_host()
    assert win_backends == ["auto", "cuda", "vulkan", "sycl", "cpu"]
    assert "auto" in win_backends
    assert "cpu" in win_backends

    _set_host_platform(
        monkeypatch,
        sys_platform="linux",
        system_name="Linux",
        machine_arch="x86_64",
    )
    linux_backends = list_supported_backends_for_host()
    for expected in ("auto", "cuda", "rocm", "vulkan", "sycl", "cpu"):
        assert expected in linux_backends

    _set_host_platform(
        monkeypatch,
        sys_platform="darwin",
        system_name="Darwin",
        machine_arch="arm64",
    )
    mac_backends = list_supported_backends_for_host()
    for expected in ("auto", "metal", "cpu"):
        assert expected in mac_backends
    assert "cuda" not in mac_backends


def test_get_engine_status_reads_meta_and_flags_backend_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_root = tmp_path / "data_root"
    data_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(data_root))
    monkeypatch.setattr(shutil, "which", lambda _name, *_a, **_kw: None)
    _set_host_platform(
        monkeypatch,
        sys_platform="darwin",
        system_name="Darwin",
        machine_arch="arm64",
    )

    # 1) No engine_meta.json -> installed_backend empty, no mismatch
    st_empty = get_engine_status(check_remote=False, backend_override="auto")
    assert st_empty.recommended_backend == "metal"
    assert st_empty.installed_backend == ""
    assert st_empty.backend_mismatch is False
    assert st_empty.update_available is False
    assert "metal" in st_empty.supported_backends
    assert "cpu" in st_empty.supported_backends

    # 2) engine_meta.json has "  CPU  " while host recommends "metal" -> mismatch + update_available
    meta_path = data_root / "engine_meta.json"
    meta_path.write_text(json.dumps({"tag": "b5500", "backend": "  CPU  "}), encoding="utf-8")
    st_mismatch = get_engine_status(check_remote=False, backend_override="auto")
    assert st_mismatch.recommended_backend == "metal"
    assert st_mismatch.installed_backend == "cpu"
    assert st_mismatch.backend_mismatch is True
    assert st_mismatch.update_available is True

    # 3) Explicit backend_override="vulkan" also detects mismatch against "cpu"
    st_vulkan = get_engine_status(check_remote=False, backend_override="vulkan")
    assert st_vulkan.recommended_backend == "vulkan"
    assert st_vulkan.installed_backend == "cpu"
    assert st_vulkan.backend_mismatch is True
    assert st_vulkan.update_available is True

    # 4) Matching backend ("metal") -> no mismatch
    meta_path.write_text(json.dumps({"tag": "b5500", "backend": "METAL"}), encoding="utf-8")
    st_match = get_engine_status(check_remote=False, backend_override="auto")
    assert st_match.recommended_backend == "metal"
    assert st_match.installed_backend == "metal"
    assert st_match.backend_mismatch is False
    assert st_match.update_available is False


def test_install_or_update_engine_short_circuits_only_when_backend_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_root = tmp_path / "data_root"
    data_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(data_root))
    _set_host_platform(
        monkeypatch,
        sys_platform="linux",
        system_name="Linux",
        machine_arch="x86_64",
    )

    meta_path = data_root / "engine_meta.json"

    with _local_release_server(monkeypatch, llama_tag="b5500"):
        # Same tag AND same backend, force=False -> noop
        meta_path.write_text(json.dumps({"tag": "b5500", "backend": "vulkan"}), encoding="utf-8")
        res_noop = install_or_update_engine(
            "llama.cpp",
            backend="vulkan",
            version="b5500",
            force=False,
            dry_run=True,
        )
        assert res_noop.ok is True
        assert res_noop.action == "noop"
        assert res_noop.previous_tag == "b5500"

        # Same tag BUT different backend ("cpu" -> "vulkan"), force=False -> must NOT noop
        meta_path.write_text(json.dumps({"tag": "b5500", "backend": "cpu"}), encoding="utf-8")
        res_switch = install_or_update_engine(
            "llama.cpp",
            backend="vulkan",
            version="b5500",
            force=False,
            dry_run=True,
        )
        assert res_switch.ok is True
        assert res_switch.action != "noop"
        assert res_switch.backend == "vulkan"
        assert res_switch.current_tag == "b5500"

        # Same tag AND same backend, force=True -> must NOT noop
        meta_path.write_text(json.dumps({"tag": "b5500", "backend": "vulkan"}), encoding="utf-8")
        res_forced = install_or_update_engine(
            "llama.cpp",
            backend="vulkan",
            version="b5500",
            force=True,
            dry_run=True,
        )
        assert res_forced.ok is True
        assert res_forced.action != "noop"


# ── EB-2: run_doctor() engine backend check & doctor_registry rule ──────────


def test_run_doctor_includes_engine_backend_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_dir = tmp_path / "app"
    data_root = tmp_path / "data_root"
    data_dir = data_root / "data"
    app_dir.mkdir(parents=True, exist_ok=True)
    data_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("SPLITCH_APP_DIR", str(app_dir))
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(data_root))
    monkeypatch.setenv("SPLITCH_DATA_DIR", str(data_dir))
    monkeypatch.setenv("SPLITCH_NO_DESKTOP", "1")
    monkeypatch.setattr(shutil, "which", lambda _name, *_a, **_kw: None)
    _set_host_platform(
        monkeypatch,
        sys_platform="darwin",
        system_name="Darwin",
        machine_arch="arm64",
    )

    meta_path = data_root / "engine_meta.json"

    # Matching backend -> "ok"
    meta_path.write_text(json.dumps({"tag": "b5500", "backend": "metal"}), encoding="utf-8")
    report_ok = run_doctor(app_dir=app_dir, check_engine_updates=False)
    chk_ok = next(
        (c for c in report_ok.checks if c.name.replace("_", " ").lower() == "engine backend"),
        None,
    )
    assert chk_ok is not None
    assert chk_ok.status == "ok"

    # Mismatched backend ("cpu" vs "metal") -> "warn" mentioning both backends
    meta_path.write_text(json.dumps({"tag": "b5500", "backend": "cpu"}), encoding="utf-8")
    report_warn = run_doctor(app_dir=app_dir, check_engine_updates=False)
    chk_warn = next(
        (c for c in report_warn.checks if c.name.replace("_", " ").lower() == "engine backend"),
        None,
    )
    assert chk_warn is not None
    assert chk_warn.status == "warn"
    combined = f"{chk_warn.summary} {chk_warn.detail or ''} {chk_warn.fix or ''}".lower()
    assert "cpu" in combined
    assert "metal" in combined


def test_doctor_registry_contains_engine_backend_upgrade_rule() -> None:
    rule = get_repair_rule("engine_backend_upgrade")
    assert rule in DOCTOR_REPAIRS
    assert rule.id == "engine_backend_upgrade"
    assert rule.auto_fix is True
    assert callable(rule.detect)
    assert callable(rule.repair)


# ── EB-4: POST /api/system/engine/install ────────────────────────────────────


def test_api_system_engine_install_auth_validation_and_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_root = tmp_path / "data_root"
    data_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(data_root))
    monkeypatch.setattr(router_app, "API_KEY", "")
    monkeypatch.setattr(router_app, "API_KEY_HASH", "")
    monkeypatch.delenv("SPLITCH_ALLOW_UI_UPDATE", raising=False)
    _set_host_platform(
        monkeypatch,
        sys_platform="linux",
        system_name="Linux",
        machine_arch="x86_64",
    )

    # 1) Non-loopback client blocked with 403 when auth is off and SPLITCH_ALLOW_UI_UPDATE unset
    lan_client = TestClient(router_app.app, client=("198.51.100.42", 50000))
    res_forbidden = lan_client.post(
        "/api/system/engine/install",
        json={"engine": "llama.cpp", "backend": "auto", "force": True},
    )
    assert res_forbidden.status_code == 403

    # 2) SPLITCH_ALLOW_UI_UPDATE=1 passes _assert_ui_update_allowed (validation returns 422)
    monkeypatch.setenv("SPLITCH_ALLOW_UI_UPDATE", "1")
    res_allowed_lan = lan_client.post(
        "/api/system/engine/install",
        json={"engine": "invalid-engine", "backend": "auto", "force": True},
    )
    assert res_allowed_lan.status_code == 422
    monkeypatch.delenv("SPLITCH_ALLOW_UI_UPDATE", raising=False)

    # 3) Loopback client validation checks (422 for invalid engine or backend)
    local_client = TestClient(router_app.app, client=("127.0.0.1", 50000))
    for bad_engine in ("ollama", "mlx-lm", "strata", "unknown"):
        r_bad_eng = local_client.post(
            "/api/system/engine/install",
            json={"engine": bad_engine, "backend": "auto", "force": True},
        )
        assert r_bad_eng.status_code == 422, f"Expected 422 for engine={bad_engine}"

    r_bad_backend = local_client.post(
        "/api/system/engine/install",
        json={"engine": "llama.cpp", "backend": "not-a-backend", "force": True},
    )
    assert r_bad_backend.status_code == 422

    # 4) Valid install requests succeed against real loopback release server (POSIX shell-script binary stub)
    import os

    if os.name != "nt":
        with _local_release_server(monkeypatch, llama_tag="b5500", sd_tag="master-123-abc"):
            r_llama = local_client.post(
                "/api/system/engine/install",
                json={"engine": "llama.cpp", "backend": "auto", "force": True},
            )
            assert r_llama.status_code == 200
            body_llama = r_llama.json()
            assert body_llama["ok"] is True, body_llama
            assert body_llama["engine"] == "llama.cpp"
            assert engines_mod.read_engine_meta().get("tag")

            r_sd = local_client.post(
                "/api/system/engine/install",
                json={"engine": "sd.cpp", "backend": "cpu", "force": True},
            )
            assert r_sd.status_code == 200
            body_sd = r_sd.json()
            assert body_sd["ok"] is True, body_sd
            assert body_sd["engine"] == "sd.cpp"
            assert body_sd["backend"] == "cpu"


# ── Schema parity: UpdateSummary ─────────────────────────────────────────────


def test_update_summary_engine_backend_fields() -> None:
    default_summary = UpdateSummary()
    assert default_summary.engine_backend_mismatch is False
    assert default_summary.installed_engine_backend == ""
    assert default_summary.recommended_engine_backend == ""

    populated = UpdateSummary.model_validate(
        {
            "engine_backend_mismatch": True,
            "installed_engine_backend": "cpu",
            "recommended_engine_backend": "vulkan",
        }
    )
    assert populated.engine_backend_mismatch is True
    assert populated.installed_engine_backend == "cpu"
    assert populated.recommended_engine_backend == "vulkan"
