"""Hardened archive extraction shared by the engine and Strata installers.

Rejects path traversal, escaping or absolute links, device/special files, and
archives whose declared uncompressed size exceeds ``max_total_bytes`` (zip-bomb guard).
"""

from __future__ import annotations

import stat
import tarfile
import zipfile
from pathlib import Path

# Generous ceiling: CUDA llama.cpp bundles are a few GiB uncompressed.
DEFAULT_MAX_UNCOMPRESSED_BYTES = 16 * 1024**3

_TAR_SUFFIXES = (".tar.gz", ".tgz", ".tar.xz")


def _check_inside(dest: Path, name: str) -> Path:
    target = (dest / name).resolve()
    if not target.is_relative_to(dest):
        raise ValueError(f"Unsafe archive member path: {name}")
    return target


def _extract_tar(archive_path: Path, dest: Path, max_total_bytes: int) -> None:
    with tarfile.open(archive_path, "r:*") as tf:
        members = tf.getmembers()
        total = 0
        for member in members:
            target = _check_inside(dest, member.name)
            if member.issym() or member.islnk():
                # Hard links resolve from the archive root; symlinks from their own directory.
                base = dest if member.islnk() else target.parent
                if not (base / member.linkname).resolve().is_relative_to(dest):
                    raise ValueError(f"Unsafe archive link: {member.name} -> {member.linkname}")
            elif not (member.isfile() or member.isdir()):
                raise ValueError(f"Unsupported archive member type: {member.name}")
            total += max(0, member.size)
            if total > max_total_bytes:
                raise ValueError("Archive exceeds maximum uncompressed size")
        tf.extractall(dest, members=members, filter="data")


_CHUNK_SIZE = 256 * 1024


def _extract_zip(archive_path: Path, dest: Path, max_total_bytes: int) -> None:
    with zipfile.ZipFile(archive_path, "r") as zf:
        infos = zf.infolist()
        declared_total = 0
        targets: list[tuple[zipfile.ZipInfo, Path, int]] = []
        for info in infos:
            target = _check_inside(dest, info.filename)
            mode = (info.external_attr >> 16) if info.create_system == 3 else 0
            ftype = stat.S_IFMT(mode)  # 0 when non-Unix or no type bits
            if ftype and ftype not in (stat.S_IFREG, stat.S_IFDIR):
                raise ValueError(f"Unsupported archive member type: {info.filename}")
            declared_total += max(0, info.file_size)
            if declared_total > max_total_bytes:
                raise ValueError("Archive exceeds maximum uncompressed size")
            targets.append((info, target, mode))

        actual_total = 0
        for info, target, mode in targets:
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, target.open("wb") as dst:
                while True:
                    chunk = src.read(_CHUNK_SIZE)
                    if not chunk:
                        break
                    actual_total += len(chunk)
                    if actual_total > max_total_bytes:
                        raise ValueError("Archive exceeds maximum uncompressed size")
                    dst.write(chunk)
            if mode & 0o111:
                try:
                    target.chmod(0o755)
                except OSError:
                    pass


def safe_extract_archive(
    archive_path: Path,
    dest_dir: Path,
    *,
    max_total_bytes: int = DEFAULT_MAX_UNCOMPRESSED_BYTES,
) -> None:
    """Extract a ``.tar.gz``/``.tgz``/``.tar.xz``/``.zip`` into ``dest_dir`` or raise ValueError."""
    dest = dest_dir.resolve()
    name = archive_path.name.lower()
    if name.endswith(_TAR_SUFFIXES):
        _extract_tar(archive_path, dest, max_total_bytes)
    elif name.endswith(".zip"):
        _extract_zip(archive_path, dest, max_total_bytes)
    else:
        raise ValueError(f"Unsupported archive format: {archive_path.name}")
