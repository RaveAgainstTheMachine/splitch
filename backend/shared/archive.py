"""Hardened archive extraction shared by the engine and Strata installers.

Rejects path traversal, escaping or absolute links, device/special files, and
archives whose declared uncompressed size exceeds ``max_total_bytes`` (zip-bomb guard).
"""

from __future__ import annotations

import stat
import sys
import tarfile
import zipfile
from pathlib import Path

# Generous ceilings: CUDA llama.cpp bundles are a few GiB uncompressed and <200 files.
DEFAULT_MAX_UNCOMPRESSED_BYTES = 16 * 1024**3
DEFAULT_MAX_FILE_BYTES = 16 * 1024**3
DEFAULT_MAX_ARCHIVE_BYTES = 16 * 1024**3
DEFAULT_MAX_MEMBERS = 10_000

_TAR_SUFFIXES = (".tar.gz", ".tgz", ".tar.xz")


def _check_inside(dest: Path, name: str) -> Path:
    target = (dest / name).resolve()
    if not target.is_relative_to(dest):
        raise ValueError(f"Unsafe archive member path: {name}")
    return target


def _track_unique_file(
    seen_exact: set[str], seen_lower: set[str], dest: Path, target: Path, raw_name: str
) -> None:
    rel = target.relative_to(dest).as_posix()
    if rel in seen_exact:
        raise ValueError(f"Duplicate archive member: {raw_name}")
    seen_exact.add(rel)
    if sys.platform in ("win32", "darwin"):
        rel_key = rel.lower()
        if rel_key in seen_lower:
            raise ValueError(f"Duplicate or case-colliding archive member: {raw_name}")
        seen_lower.add(rel_key)


def _extract_tar(
    archive_path: Path,
    dest: Path,
    max_total_bytes: int,
    max_members: int,
    max_file_bytes: int,
) -> None:
    with tarfile.open(archive_path, "r:*") as tf:
        members = tf.getmembers()
        if len(members) > max_members:
            raise ValueError("Archive exceeds maximum member count")
        total = 0
        seen_exact: set[str] = set()
        seen_lower: set[str] = set()
        for member in members:
            target = _check_inside(dest, member.name)
            if member.issym() or member.islnk():
                # Hard links resolve from the archive root; symlinks from their own directory.
                base = dest if member.islnk() else target.parent
                if not (base / member.linkname).resolve().is_relative_to(dest):
                    raise ValueError(f"Unsafe archive link: {member.name} -> {member.linkname}")
                _track_unique_file(seen_exact, seen_lower, dest, target, member.name)
            elif member.isfile():
                _track_unique_file(seen_exact, seen_lower, dest, target, member.name)
            elif not member.isdir():
                raise ValueError(f"Unsupported archive member type: {member.name}")
            size = max(0, member.size)
            if size > max_file_bytes:
                raise ValueError(f"Archive member exceeds maximum file size: {member.name}")
            total += size
            if total > max_total_bytes:
                raise ValueError("Archive exceeds maximum uncompressed size")
        tf.extractall(dest, members=members, filter="data")


_CHUNK_SIZE = 256 * 1024


def _extract_zip(
    archive_path: Path,
    dest: Path,
    max_total_bytes: int,
    max_members: int,
    max_file_bytes: int,
) -> None:
    with zipfile.ZipFile(archive_path, "r") as zf:
        infos = zf.infolist()
        if len(infos) > max_members:
            raise ValueError("Archive exceeds maximum member count")
        declared_total = 0
        seen_exact: set[str] = set()
        seen_lower: set[str] = set()
        targets: list[tuple[zipfile.ZipInfo, Path, int]] = []
        for info in infos:
            target = _check_inside(dest, info.filename)
            mode = (info.external_attr >> 16) if info.create_system == 3 else 0
            ftype = stat.S_IFMT(mode)  # 0 when non-Unix or no type bits
            if ftype and ftype not in (stat.S_IFREG, stat.S_IFDIR):
                raise ValueError(f"Unsupported archive member type: {info.filename}")
            if not info.is_dir():
                _track_unique_file(seen_exact, seen_lower, dest, target, info.filename)
            declared_size = max(0, info.file_size)
            if declared_size > max_file_bytes:
                raise ValueError(f"Archive member exceeds maximum file size: {info.filename}")
            declared_total += declared_size
            if declared_total > max_total_bytes:
                raise ValueError("Archive exceeds maximum uncompressed size")
            targets.append((info, target, mode))

        actual_total = 0
        for info, target, mode in targets:
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            file_written = 0
            with zf.open(info, "r") as src, target.open("wb") as dst:
                while True:
                    chunk = src.read(_CHUNK_SIZE)
                    if not chunk:
                        break
                    file_written += len(chunk)
                    actual_total += len(chunk)
                    if file_written > max_file_bytes:
                        raise ValueError(f"Archive member exceeds maximum file size: {info.filename}")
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
    max_members: int = DEFAULT_MAX_MEMBERS,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    max_archive_bytes: int = DEFAULT_MAX_ARCHIVE_BYTES,
) -> None:
    """Extract a ``.tar.gz``/``.tgz``/``.tar.xz``/``.zip`` into ``dest_dir`` or raise ValueError."""
    if archive_path.stat().st_size > max_archive_bytes:
        raise ValueError("Archive file exceeds maximum compressed size")
    dest = dest_dir.resolve()
    name = archive_path.name.lower()
    if name.endswith(_TAR_SUFFIXES):
        _extract_tar(archive_path, dest, max_total_bytes, max_members, max_file_bytes)
    elif name.endswith(".zip"):
        _extract_zip(archive_path, dest, max_total_bytes, max_members, max_file_bytes)
    else:
        raise ValueError(f"Unsupported archive format: {archive_path.name}")
