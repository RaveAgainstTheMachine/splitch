"""Spec-first independent verification tests for Splitch Wave 1:
- pystray menu conversion (`build_pystray_menu` & `TrayController.build_menu`)
- macOS stable `current/llama-server` layout (`install_llama_from_archives`)
- Persistent user service installation (`install_llama_service` on Linux & macOS)
- macOS `/Volumes/` TCC diagnostic check (`_check_engine_services` -> `engine_tcc`)
"""

from __future__ import annotations

import io
import os
import plistlib
import stat
import subprocess
import sys
import tarfile
from pathlib import Path
from typing import Any

import httpx
import pytest

from backend.desktop.shortcuts import DesktopConfig
from backend.desktop.tray import (
    TrayController,
    TrayMenuItem,
    _darwin_main_thread_dispatch,
    _make_tray_sync_scheduler,
    build_pystray_menu,
)
from backend.router.config import default_data_root
from backend.shared.engines import install_llama_from_archives, install_llama_service
from backend.shared.updater import _check_engine_services
from backend.version import __version__ as VERSION


def _make_tar_gz_with_script(
    archive_path: Path,
    *,
    inner_dir: str,
    binary_name: str,
    script_body: str,
) -> Path:
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    raw = script_body.encode("utf-8")
    with tarfile.open(archive_path, "w:gz") as tf:
        dir_info = tarfile.TarInfo(name=inner_dir)
        dir_info.type = tarfile.DIRTYPE
        dir_info.mode = 0o755
        tf.addfile(dir_info)

        file_info = tarfile.TarInfo(name=f"{inner_dir}/{binary_name}")
        file_info.size = len(raw)
        file_info.mode = 0o755
        tf.addfile(file_info, io.BytesIO(raw))
    return archive_path


def _setup_fake_launchctl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, state: str) -> Path:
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


def _force_health_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    orig_get = httpx.get
    orig_client_get = httpx.Client.get

    def _stub_get(url: Any, *args: Any, **kwargs: Any) -> httpx.Response:
        if "127.0.0.1:8081/health" in str(url):
            raise httpx.ConnectError("simulated unreachable 8081")
        return orig_get(url, *args, **kwargs)

    def _stub_client_get(self: httpx.Client, url: Any, *args: Any, **kwargs: Any) -> httpx.Response:
        if "127.0.0.1:8081/health" in str(url):
            raise httpx.ConnectError("simulated unreachable 8081")
        return orig_client_get(self, url, *args, **kwargs)

    monkeypatch.setattr(httpx, "get", _stub_get)
    monkeypatch.setattr(httpx.Client, "get", _stub_client_get)


# ---------------------------------------------------------------------------
# 1. pystray menu builder & TrayController integration
# ---------------------------------------------------------------------------


def _import_pystray_headless() -> Any:
    if "pystray" not in sys.modules and sys.platform.startswith("linux") and not os.environ.get("DISPLAY"):
        os.environ.setdefault("PYSTRAY_BACKEND", "dummy")
    return pytest.importorskip("pystray")


def test_build_pystray_menu_items_callbacks_toggles_and_submenus() -> None:
    pystray = _import_pystray_headless()

    clicked: list[str] = []
    items = [
        TrayMenuItem(
            id=10,
            label="Open Web App",
            enabled=True,
            on_click=lambda: clicked.append("open"),
        ),
        TrayMenuItem(id=11, is_separator=True),
        TrayMenuItem(
            id=12,
            label="Gaming Mode",
            toggle_type="checkmark",
            toggle_state=1,
            on_click=lambda: clicked.append("gaming"),
        ),
        TrayMenuItem(
            id=13,
            label="Compact Mode",
            toggle_type="checkmark",
            toggle_state=0,
        ),
        TrayMenuItem(
            id=14,
            label="Routing",
            children=[
                TrayMenuItem(
                    id=15,
                    label="Auto Split",
                    toggle_type="radio",
                    toggle_state=1,
                    on_click=lambda: clicked.append("auto"),
                ),
                TrayMenuItem(
                    id=16,
                    label="Local Only",
                    toggle_type="radio",
                    toggle_state=0,
                    on_click=lambda: clicked.append("local"),
                ),
            ],
        ),
    ]

    menu = build_pystray_menu(items)
    assert isinstance(menu, pystray.Menu)
    menu_items = list(menu.items)
    assert len(menu_items) == 5
    assert all(isinstance(mi, pystray.MenuItem) for mi in menu_items)

    open_item = menu_items[0]
    assert open_item.text == "Open Web App"
    assert open_item.enabled is True
    # Invoking action callback (None, item) must call underlying on_click()
    open_item._action(None, open_item)
    assert clicked == ["open"]

    sep_item = menu_items[1]
    assert sep_item == pystray.Menu.SEPARATOR

    gaming_item = menu_items[2]
    assert gaming_item.checked is True
    gaming_item._action(None, gaming_item)
    assert clicked == ["open", "gaming"]

    compact_item = menu_items[3]
    assert compact_item.checked is False

    routing_item = menu_items[4]
    assert routing_item.submenu is not None
    sub_items = list(routing_item.submenu.items)
    assert len(sub_items) == 2
    assert sub_items[0].checked is True
    assert sub_items[1].checked is False
    sub_items[1]._action(None, sub_items[1])
    assert clicked == ["open", "gaming", "local"]


def test_build_pystray_menu_from_tray_controller(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pystray = _import_pystray_headless()
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path))

    ctrl = TrayController(router_url="http://127.0.0.1:8080")
    ctrl.cfg = DesktopConfig(mode="local", router_url="http://127.0.0.1:8080")
    ctrl.apply_snapshot(
        {
            "version": VERSION,
            "control": {"gaming_mode": True, "force_node": "auto"},
            "theme": {"scheme": "dark", "accent": "#22d3ee", "surface": "oled"},
            "nodes": [
                {
                    "node_id": "mac-studio",
                    "display_name": "Mac Studio",
                    "online": True,
                    "busy_reason": None,
                    "telemetry": {
                        "vram_total_mb": 65536.0,
                        "vram_used_mb": 8192.0,
                        "gpu_count": 1,
                        "models": [{"id": "qwen3-32b", "status": "loaded"}],
                    },
                }
            ],
        },
        sync_desktop=False,
    )

    raw_items = ctrl.build_menu()
    menu = build_pystray_menu(raw_items)
    assert isinstance(menu, pystray.Menu)
    menu_items = list(menu.items)
    assert len(menu_items) >= 5

    routing_menu_item = next(mi for mi in menu_items if mi.text == "Routing Target")
    assert routing_menu_item.submenu is not None
    sub_items = list(routing_menu_item.submenu.items)
    assert any(si.text == "Auto Split" and si.checked is True for si in sub_items)


def test_tray_sync_scheduler_coalesces_and_dispatches_to_main_queue() -> None:
    import threading

    applied = 0
    queued: list[Any] = []

    def _apply() -> None:
        nonlocal applied
        applied += 1

    sched = _make_tray_sync_scheduler(_apply, dispatch_fn=queued.append)

    # Multiple rapid background calls coalesce into a single main-thread dispatch
    t = threading.Thread(target=lambda: [sched() for _ in range(5)])
    t.start()
    t.join(timeout=5)
    assert applied == 0
    assert len(queued) == 1

    # Draining executes apply_fn once and re-arms scheduler for subsequent updates
    queued.pop(0)()
    assert applied == 1
    sched()
    assert len(queued) == 1
    queued.pop(0)()
    assert applied == 2

    # Without a dispatcher, updates apply synchronously
    sync_sched = _make_tray_sync_scheduler(_apply, dispatch_fn=None)
    sync_sched()
    assert applied == 3


def test_darwin_main_thread_dispatch_none_outside_darwin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    assert _darwin_main_thread_dispatch() is None
    monkeypatch.setattr(sys, "platform", "win32")
    assert _darwin_main_thread_dispatch() is None


# ---------------------------------------------------------------------------
# 2. macOS install_llama_from_archives stable current/llama-server path
# ---------------------------------------------------------------------------


def test_install_llama_from_archives_darwin_stable_current_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform == "win32":
        pytest.skip("POSIX shell script executable test")

    monkeypatch.setattr(sys, "platform", "darwin")
    data_root = default_data_root()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)

    archive_v1 = _make_tar_gz_with_script(
        tmp_path / "llama-b10001-bin-macos-arm64.tar.gz",
        inner_dir="llama-b10001",
        binary_name="llama-server",
        script_body="#!/usr/bin/env sh\necho 'version: 10001 (b10001)'\n",
    )

    res1 = install_llama_from_archives(
        tag="b10001",
        main_archive=archive_v1,
        backend="metal",
        bin_dir=bin_dir,
        platform_str="macos-arm64",
    )
    assert res1.ok is True
    assert res1.action == "install"
    assert res1.current_tag == "b10001"

    stable_bin = data_root / "engines" / "llama.cpp" / "current" / "llama-server"
    assert stable_bin.is_file()
    assert Path(res1.binary_path).resolve() == stable_bin.resolve()

    shim_path = bin_dir / "llama-server"
    assert shim_path.is_file()
    assert Path(res1.shim_path).resolve() == shim_path.resolve()
    assert str(stable_bin) in shim_path.read_text(encoding="utf-8")

    proc1 = subprocess.run([str(shim_path)], capture_output=True, text=True, check=True)
    assert "b10001" in proc1.stdout

    # Subsequent update from a differently-named versioned folder (llama-b10002/)
    archive_v2 = _make_tar_gz_with_script(
        tmp_path / "llama-b10002-bin-macos-arm64.tar.gz",
        inner_dir="llama-b10002",
        binary_name="llama-server",
        script_body="#!/usr/bin/env sh\necho 'version: 10002 (b10002)'\n",
    )

    res2 = install_llama_from_archives(
        tag="b10002",
        main_archive=archive_v2,
        backend="metal",
        bin_dir=bin_dir,
        platform_str="macos-arm64",
    )
    assert res2.ok is True
    assert res2.action == "update"
    assert res2.previous_tag == "b10001"
    assert res2.current_tag == "b10002"
    assert stable_bin.is_file()
    assert Path(res2.binary_path).resolve() == stable_bin.resolve()

    shim_txt_2 = shim_path.read_text(encoding="utf-8")
    assert str(stable_bin) in shim_txt_2
    assert "llama-b10001" not in shim_txt_2
    assert "llama-b10002" not in shim_txt_2

    proc2 = subprocess.run([str(shim_path)], capture_output=True, text=True, check=True)
    assert "b10002" in proc2.stdout


# ---------------------------------------------------------------------------
# 3. install_llama_service (Linux systemd, macOS LaunchAgent, missing binary)
# ---------------------------------------------------------------------------


def test_install_llama_service_linux_writes_systemd_unit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    shim = bin_dir / "llama-server"
    shim.write_text("#!/usr/bin/env sh\nexit 0\n", encoding="utf-8")
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin")

    storage = tmp_path / "models_storage"
    storage.mkdir()

    res = install_llama_service(
        storage_path=str(storage),
        host="0.0.0.0",
        port=8081,
        ctx_size=32768,
        flash_attn=True,
        models_max=1,
        sleep_idle_seconds=600,
        bin_dir=bin_dir,
        start_now=False,
    )
    assert res.ok is True

    unit_path = Path.home() / ".config" / "systemd" / "user" / "splitch-llama.service"
    assert unit_path.is_file()
    unit_txt = unit_path.read_text(encoding="utf-8")
    assert "LLAMA_CACHE=" in unit_txt
    assert "ExecStartPre=" in unit_txt
    assert "mkdir -p" in unit_txt
    assert "--slot-save-path" in unit_txt
    assert "--models-dir" in unit_txt
    assert str(shim) in unit_txt


def test_install_llama_service_darwin_writes_launchagent_plist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    shim = bin_dir / "llama-server"
    shim.write_text("#!/usr/bin/env sh\nexit 0\n", encoding="utf-8")
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin")

    storage = tmp_path / "mac_storage"
    storage.mkdir()

    res = install_llama_service(
        storage_path=str(storage),
        host="0.0.0.0",
        port=8081,
        ctx_size=32768,
        flash_attn=True,
        models_max=1,
        sleep_idle_seconds=600,
        bin_dir=bin_dir,
        start_now=False,
    )
    assert res.ok is True

    plist_path = Path.home() / "Library" / "LaunchAgents" / "com.splitch.llama.plist"
    assert plist_path.is_file()
    if os.name != "nt":
        assert stat.S_IMODE(plist_path.stat().st_mode) == 0o600

    plist_data = plistlib.loads(plist_path.read_bytes())
    assert plist_data["Label"] == "com.splitch.llama"
    env_vars = plist_data["EnvironmentVariables"]
    assert "LLAMA_CACHE" in env_vars
    prog_args = plist_data["ProgramArguments"]
    assert isinstance(prog_args, list)
    assert str(shim) in prog_args
    assert "--slot-save-path" in prog_args
    assert "--models-dir" in prog_args


def test_install_llama_service_fails_cleanly_when_binary_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    empty_bin = tmp_path / "empty_bin"
    empty_bin.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PATH", str(empty_bin))

    res = install_llama_service(
        storage_path=str(tmp_path / "storage"),
        bin_dir=empty_bin,
        start_now=False,
    )
    assert res.ok is False
    assert res.error


# ---------------------------------------------------------------------------
# 4. _check_engine_services() macOS TCC /Volumes/ doctor check
# ---------------------------------------------------------------------------


def _write_launchagent_plist(models_dir: str) -> Path:
    plist_path = Path.home() / "Library" / "LaunchAgents" / "com.splitch.llama.plist"
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "Label": "com.splitch.llama",
        "ProgramArguments": [
            "/usr/local/bin/llama-server",
            "--port",
            "8081",
            "--models-dir",
            models_dir,
        ],
    }
    plist_path.write_bytes(plistlib.dumps(payload))
    return plist_path


def test_check_engine_services_darwin_emits_engine_tcc_for_volumes_models_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform == "win32":
        pytest.skip("POSIX launchctl shell shim test")

    monkeypatch.setattr(sys, "platform", "darwin")
    _setup_fake_launchctl(tmp_path, monkeypatch, state="running")
    _force_health_unreachable(monkeypatch)
    _write_launchagent_plist("/Volumes/ExternalSSD/models")

    checks = _check_engine_services()
    tcc_chk = next((c for c in checks if c.name == "engine_tcc"), None)
    assert tcc_chk is not None, checks
    assert tcc_chk.status == "warn"


def test_check_engine_services_darwin_emits_engine_tcc_for_volumes_hf_cache_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform == "win32":
        pytest.skip("POSIX launchctl & symlink test")

    monkeypatch.setattr(sys, "platform", "darwin")
    _setup_fake_launchctl(tmp_path, monkeypatch, state="running")
    _force_health_unreachable(monkeypatch)

    local_models = tmp_path / "local_models"
    local_models.mkdir()
    _write_launchagent_plist(str(local_models))

    hf_cache = Path.home() / ".cache" / "huggingface"
    hf_cache.parent.mkdir(parents=True, exist_ok=True)
    hf_cache.symlink_to("/Volumes/ExternalSSD/hf_cache")

    checks = _check_engine_services()
    tcc_chk = next((c for c in checks if c.name == "engine_tcc"), None)
    assert tcc_chk is not None, checks
    assert tcc_chk.status == "warn"


def test_check_engine_services_darwin_no_engine_tcc_outside_volumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform == "win32":
        pytest.skip("POSIX launchctl shell shim test")

    monkeypatch.setattr(sys, "platform", "darwin")
    _setup_fake_launchctl(tmp_path, monkeypatch, state="running")
    _force_health_unreachable(monkeypatch)

    local_models = tmp_path / "local_models"
    local_models.mkdir()
    _write_launchagent_plist(str(local_models))

    hf_cache = Path.home() / ".cache" / "huggingface"
    hf_cache.mkdir(parents=True, exist_ok=True)

    checks = _check_engine_services()
    assert not any(c.name == "engine_tcc" for c in checks), checks
