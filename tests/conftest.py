"""Global pytest fixtures preventing tests from touching real user service units or breadcrumbs."""

from __future__ import annotations

import os
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolate_user_home_and_config(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Redirect HOME / XDG_CONFIG_HOME / APPDATA / SPLITCH_DATA_ROOT to an isolated temp dir.

    Prevents any test from mutating real `~/.config/systemd/user/`, `~/Library/LaunchAgents/`,
    `~/.config/splitch/install.json`, or `~/.local/share/splitch/` on developer machines.
    """
    if os.getenv("SPLITCH_TEST_ALLOW_REAL_HOME", "").strip() == "1":
        return
    base: Path = tmp_path_factory.mktemp("splitch_test_home")
    fake_home = base / "home"
    fake_config = fake_home / ".config"
    fake_data = fake_home / ".local" / "share"
    fake_appdata = base / "appdata"
    fake_local_appdata = base / "localappdata"
    for d in (fake_home, fake_config, fake_data, fake_appdata, fake_local_appdata):
        d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(fake_config))
    monkeypatch.setenv("XDG_DATA_HOME", str(fake_data))
    monkeypatch.setenv("APPDATA", str(fake_appdata))
    monkeypatch.setenv("LOCALAPPDATA", str(fake_local_appdata))
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(fake_data / "splitch"))
