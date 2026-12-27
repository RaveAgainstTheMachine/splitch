# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller multi-target spec for Windows: builds both CLI `splitch.exe` and windowless `splitchw.exe`
sharing a single `_internal/` runtime directory with the branded Splitch `.ico`."""

from pathlib import Path
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

REPO_ROOT = Path(SPECPATH).resolve().parents[1]
ICON_PATH = REPO_ROOT / "build" / "splitch.ico"
ICON_ARG = str(ICON_PATH) if ICON_PATH.is_file() else None

hiddenimports = (
    collect_submodules("backend")
    + collect_submodules("uvicorn")
    + collect_submodules("websockets")
)
datas = [
    (str(REPO_ROOT / "dashboard" / "dist"), "dashboard/dist"),
    (str(REPO_ROOT / "install.sh"), "."),
    (str(REPO_ROOT / "install.ps1"), "."),
    (str(REPO_ROOT / "splitch.example.toml"), "."),
]
if ICON_PATH.is_file():
    datas.append((str(ICON_PATH), "."))

for pkg in ("uvicorn", "fastapi", "starlette", "pystray", "tzdata"):
    datas.extend(collect_data_files(pkg))

a = Analysis(
    [str(REPO_ROOT / "backend" / "cli.py")],
    pathex=[str(REPO_ROOT)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe_cli = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="splitch",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    icon=ICON_ARG,
)

MANIFEST_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<assembly xmlns="urn:schemas-microsoft-com:asm.v1" manifestVersion="1.0">
  <application xmlns="urn:schemas-microsoft-com:asm.v3">
    <windowsSettings>
      <dpiAware xmlns="http://schemas.microsoft.com/SMI/2005/WindowsSettings">true/pm</dpiAware>
      <dpiAwareness xmlns="http://schemas.microsoft.com/SMI/2016/WindowsSettings">PerMonitorV2</dpiAwareness>
    </windowsSettings>
  </application>
</assembly>
"""
MANIFEST_PATH = REPO_ROOT / "build" / "splitchw.manifest"
MANIFEST_PATH.parent.mkdir(parents=True, exist_ok=True)
MANIFEST_PATH.write_text(MANIFEST_XML, encoding="utf-8")

exe_gui = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="splitchw",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    icon=ICON_ARG,
    manifest=str(MANIFEST_PATH),
)

coll = COLLECT(
    exe_cli,
    exe_gui,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="splitch",
)
