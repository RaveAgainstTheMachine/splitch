"""Pinned SHA-256 manifest for Splitch-managed runtimes (`uv`, `Node.js`) across OSes.

Mirrors the verified upstream digests embedded in `install.sh` and `install.ps1` so
`splitch doctor`, `get_engine_status()`, and the Settings Update UI share one source of
truth without overwriting system-managed runtimes (Homebrew, pacman, apt, winget).
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from backend.router.config import default_data_root

PINNED_UV_VERSION = "0.13.5"
PINNED_NODE_VERSION = "22.14.0"

UV_RELEASES_URL = f"https://github.com/astral-sh/uv/releases/tag/{PINNED_UV_VERSION}"
NODE_RELEASES_URL = f"https://nodejs.org/en/blog/release/v{PINNED_NODE_VERSION}"

PINNED_UV_SHA256: dict[str, str] = {
    "uv-x86_64-unknown-linux-gnu.tar.gz": "f68d291c75783122dad58ab77def0e13f3233f358731db5d6d7e8715603b928f",
    "uv-aarch64-unknown-linux-gnu.tar.gz": "4bb69cf95ed13f23713bb7bc09f241896ea0c75b7c557e615a20604b82f9c403",
    "uv-x86_64-apple-darwin.tar.gz": "b0f52b0e3945b4107d89024ea38e625683011fbfc05a0d98f9fa2d6dcee28c66",
    "uv-aarch64-apple-darwin.tar.gz": "743f85035a1996ecb350659e01cd9faea9709829be09b1b4b03c73eaf3c9cd73",
    "uv-x86_64-pc-windows-msvc.zip": "a38b8d1902b7cfbc76b423ba1bb456f623f42064cdc72628b6075b89afd1019a",
    "uv-aarch64-pc-windows-msvc.zip": "09f47edf90726084a70f9426f6e3ca4f46e9bf7cbf23b1716ec64d60b055fae3",
}

PINNED_NODE_SHA256: dict[str, str] = {
    "node-v22.14.0-linux-x64.tar.xz": "69b09dba5c8dcb05c4e4273a4340db1005abeafe3927efda2bc5b249e80437ec",
    "node-v22.14.0-linux-arm64.tar.xz": "08bfbf538bad0e8cbb0269f0173cca28d705874a67a22f60b57d99dc99e30050",
    "node-v22.14.0-darwin-x64.tar.gz": "6698587713ab565a94a360e091df9f6d91c8fadda6d00f0cf6526e9b40bed250",
    "node-v22.14.0-darwin-arm64.tar.gz": "e9404633bc02a5162c5c573b1e2490f5fb44648345d64a958b17e325729a5e42",
    "node-v22.14.0-win-x64.zip": "55b639295920b219bb2acbcfa00f90393a2789095b7323f79475c9f34795f217",
    "node-v22.14.0-win-arm64.zip": "2d71f5f9b2fffa33baa108c07d74b0d24e0c3dd8f441d567772ae0e3dd4b1a22",
}

_SEMVER_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)")


class ComponentUpdateInfo(BaseModel):
    id: str
    name: str
    kind: Literal["engine", "runtime"]
    current_version: str = ""
    latest_version: str = ""
    update_available: bool = False
    managed: bool = False
    release_url: str = ""


def _parse_semver_tuple(raw: str) -> tuple[int, int, int] | None:
    m = _SEMVER_RE.search(raw or "")
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


def is_semver_older(current: str, target: str) -> bool:
    cur = _parse_semver_tuple(current)
    tgt = _parse_semver_tuple(target)
    if cur is None or tgt is None:
        return False
    return cur < tgt


def _probe_binary_version(path: Path) -> str:
    if not path.is_file():
        return ""
    try:
        proc = subprocess.run(
            [str(path), "--version"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        out = (proc.stdout or proc.stderr or "").strip()
        m = _SEMVER_RE.search(out)
        return m.group(0) if m else out.splitlines()[0][:40] if out else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _managed_uv_candidates() -> list[Path]:
    data_root = default_data_root()
    exe = "uv.exe" if sys.platform == "win32" else "uv"
    cands = [data_root / "bin" / exe]
    if sys.platform != "win32":
        cands.append(Path.home() / ".local" / "bin" / exe)
    else:
        local_app = os.environ.get("LOCALAPPDATA", "")
        if local_app:
            cands.append(Path(local_app) / "Splitch" / "bin" / exe)
    return cands


def _managed_node_candidates() -> list[Path]:
    data_root = default_data_root()
    if sys.platform == "win32":
        return [data_root / "node" / "node.exe"]
    return [data_root / "node" / "bin" / "node"]


def detect_managed_runtimes() -> list[ComponentUpdateInfo]:
    """Return update info for Splitch-managed `uv` and `Node.js` installations."""
    out: list[ComponentUpdateInfo] = []

    uv_path = next((p for p in _managed_uv_candidates() if p.is_file()), None)
    if uv_path is not None:
        uv_ver = _probe_binary_version(uv_path)
        out.append(
            ComponentUpdateInfo(
                id="uv",
                name="uv",
                kind="runtime",
                current_version=uv_ver,
                latest_version=PINNED_UV_VERSION,
                update_available=is_semver_older(uv_ver, PINNED_UV_VERSION),
                managed=True,
                release_url=UV_RELEASES_URL,
            )
        )

    node_path = next((p for p in _managed_node_candidates() if p.is_file()), None)
    if node_path is not None:
        node_ver = _probe_binary_version(node_path)
        out.append(
            ComponentUpdateInfo(
                id="node",
                name="Node.js",
                kind="runtime",
                current_version=node_ver,
                latest_version=PINNED_NODE_VERSION,
                update_available=is_semver_older(node_ver, PINNED_NODE_VERSION),
                managed=True,
                release_url=NODE_RELEASES_URL,
            )
        )

    return out
