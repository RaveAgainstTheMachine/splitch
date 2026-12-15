"""Adversarial tests for backend.shared.archive.safe_extract_archive (real archives, no mocks)."""

from __future__ import annotations

import hashlib
import io
import struct
import tarfile
import zipfile
from pathlib import Path
from typing import Self

import httpx
import pytest

from backend.shared.archive import safe_extract_archive
from backend.shared.strata_manager import install_or_update_strata, strata_platform_key


def _tar(path: Path, entries: list[tuple[tarfile.TarInfo, bytes | None]]) -> Path:
    with tarfile.open(path, "w:gz") as tf:
        for info, data in entries:
            tf.addfile(info, io.BytesIO(data) if data is not None else None)
    return path


def _file(name: str, data: bytes = b"x") -> tuple[tarfile.TarInfo, bytes]:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    return info, data


def test_tar_happy_path(tmp_path: Path) -> None:
    arc = _tar(tmp_path / "ok.tar.gz", [_file("bin/tool", b"hello")])
    out = tmp_path / "out"
    out.mkdir()
    safe_extract_archive(arc, out)
    assert (out / "bin" / "tool").read_bytes() == b"hello"


def test_tar_path_traversal_rejected(tmp_path: Path) -> None:
    arc = _tar(tmp_path / "evil.tar.gz", [_file("../escape.txt")])
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(ValueError, match="Unsafe archive member path"):
        safe_extract_archive(arc, out)
    assert not (tmp_path / "escape.txt").exists()


def test_tar_symlink_escape_rejected(tmp_path: Path) -> None:
    link = tarfile.TarInfo("link")
    link.type = tarfile.SYMTYPE
    link.linkname = "../../etc/passwd"
    arc = _tar(tmp_path / "evil.tar.gz", [(link, None)])
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(ValueError, match="Unsafe archive link"):
        safe_extract_archive(arc, out)


def test_tar_hardlink_escape_rejected(tmp_path: Path) -> None:
    link = tarfile.TarInfo("hl")
    link.type = tarfile.LNKTYPE
    link.linkname = "../outside"
    arc = _tar(tmp_path / "evil.tar.gz", [(link, None)])
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(ValueError, match="Unsafe archive link"):
        safe_extract_archive(arc, out)


def test_tar_special_file_rejected(tmp_path: Path) -> None:
    fifo = tarfile.TarInfo("pipe")
    fifo.type = tarfile.FIFOTYPE
    arc = _tar(tmp_path / "evil.tar.gz", [(fifo, None)])
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(ValueError, match="Unsupported archive member type"):
        safe_extract_archive(arc, out)


def test_tar_size_cap_enforced(tmp_path: Path) -> None:
    arc = _tar(tmp_path / "big.tar.gz", [_file("a", b"x" * 100), _file("b", b"x" * 100)])
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(ValueError, match="maximum uncompressed size"):
        safe_extract_archive(arc, out, max_total_bytes=150)


def test_zip_happy_path(tmp_path: Path) -> None:
    arc = tmp_path / "ok.zip"
    with zipfile.ZipFile(arc, "w") as zf:
        zf.writestr("dir/file.txt", "hi")
    out = tmp_path / "out"
    out.mkdir()
    safe_extract_archive(arc, out)
    assert (out / "dir" / "file.txt").read_text() == "hi"


def test_zip_path_traversal_rejected(tmp_path: Path) -> None:
    arc = tmp_path / "evil.zip"
    with zipfile.ZipFile(arc, "w") as zf:
        zf.writestr("../escape.txt", "x")
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(ValueError, match="Unsafe archive member path"):
        safe_extract_archive(arc, out)
    assert not (tmp_path / "escape.txt").exists()


def test_zip_symlink_member_rejected(tmp_path: Path) -> None:
    arc = tmp_path / "evil.zip"
    info = zipfile.ZipInfo("link")
    info.create_system = 3
    info.external_attr = (0o120777) << 16  # S_IFLNK
    with zipfile.ZipFile(arc, "w") as zf:
        zf.writestr(info, "/etc/passwd")
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(ValueError, match="Unsupported archive member type"):
        safe_extract_archive(arc, out)


def test_zip_size_cap_enforced(tmp_path: Path) -> None:
    arc = tmp_path / "big.zip"
    with zipfile.ZipFile(arc, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("zeros", b"\0" * 10_000)
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(ValueError, match="maximum uncompressed size"):
        safe_extract_archive(arc, out, max_total_bytes=1_000)


def test_unsupported_format_rejected(tmp_path: Path) -> None:
    f = tmp_path / "x.rar"
    f.write_bytes(b"")
    with pytest.raises(ValueError, match="Unsupported archive format"):
        safe_extract_archive(f, tmp_path)


def test_absolute_member_paths_rejected(tmp_path: Path) -> None:
    tar_arc = _tar(tmp_path / "abs.tar.gz", [_file("/etc/passwd", b"root:x:0:0:")])
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(ValueError, match="Unsafe archive member path"):
        safe_extract_archive(tar_arc, out)

    zip_arc = tmp_path / "abs.zip"
    with zipfile.ZipFile(zip_arc, "w") as zf:
        zf.writestr("/etc/passwd", "root:x:0:0:")
    with pytest.raises(ValueError, match="Unsafe archive member path"):
        safe_extract_archive(zip_arc, out)
    assert not (out / "etc" / "passwd").exists()


def test_tar_internal_symlink_allowed(tmp_path: Path) -> None:
    link = tarfile.TarInfo("sub/link")
    link.type = tarfile.SYMTYPE
    link.linkname = "../bin/tool"
    arc = _tar(tmp_path / "internal_sym.tar.gz", [_file("bin/tool", b"hello"), (link, None)])
    out = tmp_path / "out"
    out.mkdir()
    safe_extract_archive(arc, out)
    assert (out / "bin" / "tool").read_bytes() == b"hello"
    assert (out / "sub" / "link").is_symlink()
    assert (out / "sub" / "link").read_bytes() == b"hello"


def test_zip_non_unix_external_attr_allowed(tmp_path: Path) -> None:
    arc = tmp_path / "non_unix.zip"
    info = zipfile.ZipInfo("win/tool.exe")
    info.create_system = 0
    info.external_attr = 0o120777 << 16
    with zipfile.ZipFile(arc, "w") as zf:
        zf.writestr(info, b"mz")
    out = tmp_path / "out"
    out.mkdir()
    safe_extract_archive(arc, out)
    assert (out / "win" / "tool.exe").read_bytes() == b"mz"


def test_zip_spoofed_header_bomb_caught_during_streaming(tmp_path: Path) -> None:
    arc = tmp_path / "spoofed_bomb.zip"
    with zipfile.ZipFile(arc, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("bomb.bin", b"\0" * 10_000)

    raw = bytearray(arc.read_bytes())
    real_size = struct.pack("<I", 10_000)
    spoofed_size = struct.pack("<I", 4)
    lfh_off = raw.index(b"PK\x03\x04")
    cdh_off = raw.index(b"PK\x01\x02")
    assert raw[lfh_off + 22 : lfh_off + 26] == real_size
    assert raw[cdh_off + 24 : cdh_off + 28] == real_size
    raw[lfh_off + 22 : lfh_off + 26] = spoofed_size
    raw[cdh_off + 24 : cdh_off + 28] = spoofed_size
    arc.write_bytes(bytes(raw))

    with zipfile.ZipFile(arc, "r") as zf:
        assert zf.infolist()[0].file_size == 4

    out = tmp_path / "out"
    out.mkdir()
    # CPython's ZipExtFile bounds decompression to zipinfo.file_size (4) and fails CRC-32
    # with BadZipFile on EOF, while custom/lenient readers hit archive.py's actual_total cap.
    with pytest.raises((ValueError, zipfile.BadZipFile)):
        safe_extract_archive(arc, out, max_total_bytes=1_000)
    bomb = out / "bomb.bin"
    assert not bomb.exists() or bomb.stat().st_size <= 4


def test_strata_manager_zip_traversal_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(tmp_path / "data"))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("../escape.txt", b"x")
    zip_bytes = buf.getvalue()
    zip_sha = hashlib.sha256(zip_bytes).hexdigest()
    plat = strata_platform_key() or "linux-x86_64"
    manifest_txt = f"{plat} 0.1.99 strata-control-0.1.99-{plat}.zip {zip_sha} {len(zip_bytes)}\n"

    class _FakeResp:
        def __init__(self, *, text: str = "", data: bytes = b"") -> None:
            self.text = text
            self._data = data
            self.headers = {"content-length": str(len(data))}

        def raise_for_status(self) -> None:
            return None

        def iter_bytes(self, chunk_size: int = 65536):
            yield self._data

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_args: object) -> bool:
            return False

    class _FakeClient:
        def __init__(self, **_kw: object) -> None:
            pass

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_args: object) -> bool:
            return False

        def get(self, _url: str) -> _FakeResp:
            return _FakeResp(text=manifest_txt)

        def stream(self, _method: str, _url: str) -> _FakeResp:
            return _FakeResp(data=zip_bytes)

    monkeypatch.setattr(httpx, "Client", _FakeClient)
    res = install_or_update_strata(bin_dir=tmp_path / "bin")
    assert res.ok is False
    assert "Unsafe archive member path" in (res.error or "")
    assert not list((tmp_path / "data").rglob("escape.txt"))


def test_max_members_enforced(tmp_path: Path) -> None:
    tar_arc = _tar(
        tmp_path / "many.tar.gz",
        [_file("a", b"1"), _file("b", b"2"), _file("c", b"3")],
    )
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(ValueError, match="maximum member count"):
        safe_extract_archive(tar_arc, out, max_members=2)

    zip_arc = tmp_path / "many.zip"
    with zipfile.ZipFile(zip_arc, "w") as zf:
        zf.writestr("a", b"1")
        zf.writestr("b", b"2")
        zf.writestr("c", b"3")
    with pytest.raises(ValueError, match="maximum member count"):
        safe_extract_archive(zip_arc, out, max_members=2)


def test_max_file_bytes_enforced(tmp_path: Path) -> None:
    tar_arc = _tar(tmp_path / "big_file.tar.gz", [_file("huge.bin", b"a" * 64)])
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(ValueError, match="maximum file size"):
        safe_extract_archive(tar_arc, out, max_file_bytes=50)

    zip_arc = tmp_path / "big_file.zip"
    with zipfile.ZipFile(zip_arc, "w") as zf:
        zf.writestr("huge.bin", b"a" * 64)
    with pytest.raises(ValueError, match="maximum file size"):
        safe_extract_archive(zip_arc, out, max_file_bytes=50)


def test_max_archive_bytes_enforced(tmp_path: Path) -> None:
    zip_arc = tmp_path / "oversize_archive.zip"
    with zipfile.ZipFile(zip_arc, "w") as zf:
        zf.writestr("small.txt", b"hello world")
    assert zip_arc.stat().st_size > 10
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(ValueError, match="maximum compressed size"):
        safe_extract_archive(zip_arc, out, max_archive_bytes=10)


def test_case_insensitive_collision_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from backend.shared import archive as archive_mod

    monkeypatch.setattr(archive_mod.sys, "platform", "win32")
    tar_arc = _tar(
        tmp_path / "collide.tar.gz",
        [_file("Bin/Tool", b"one"), _file("bin/tool", b"two")],
    )
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(ValueError, match="case-colliding"):
        safe_extract_archive(tar_arc, out)

    zip_arc = tmp_path / "collide.zip"
    with zipfile.ZipFile(zip_arc, "w") as zf:
        zf.writestr("Bin/Tool", b"one")
        zf.writestr("bin/tool", b"two")
    with pytest.raises(ValueError, match="case-colliding"):
        safe_extract_archive(zip_arc, out)


def test_strata_manager_preserves_existing_install_on_invalid_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_root = tmp_path / "data"
    monkeypatch.setenv("SPLITCH_DATA_ROOT", str(data_root))

    plat = strata_platform_key() or "linux-x86_64"
    dest_ver_dir = data_root / "engines" / "strata" / "terminal" / "0.1.99"
    dest_ver_dir.mkdir(parents=True, exist_ok=True)
    existing_control = dest_ver_dir / "strata-control"
    existing_control.write_bytes(b"existing-strata-control-v0.1.99")
    existing_entry = dest_ver_dir / "strata"
    existing_entry.write_bytes(b"existing-strata-v0.1.99")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("README.txt", b"missing entry binary")
    zip_bytes = buf.getvalue()
    zip_sha = hashlib.sha256(zip_bytes).hexdigest()
    manifest_txt = f"{plat} 0.1.99 strata-control-0.1.99-{plat}.zip {zip_sha} {len(zip_bytes)}\n"

    class _FakeResp:
        def __init__(self, *, text: str = "", data: bytes = b"") -> None:
            self.text = text
            self._data = data
            self.headers = {"content-length": str(len(data))}

        def raise_for_status(self) -> None:
            return None

        def iter_bytes(self, chunk_size: int = 65536):
            yield self._data

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_args: object) -> bool:
            return False

    class _FakeClient:
        def __init__(self, **_kw: object) -> None:
            pass

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_args: object) -> bool:
            return False

        def get(self, _url: str) -> _FakeResp:
            return _FakeResp(text=manifest_txt)

        def stream(self, _method: str, _url: str) -> _FakeResp:
            return _FakeResp(data=zip_bytes)

    monkeypatch.setattr(httpx, "Client", _FakeClient)
    res = install_or_update_strata(bin_dir=tmp_path / "bin", force=True)
    assert res.ok is False
    assert "entry binary not found" in (res.error or "")
    assert existing_control.read_bytes() == b"existing-strata-control-v0.1.99"
    assert existing_entry.read_bytes() == b"existing-strata-v0.1.99"
    assert not [p for p in dest_ver_dir.parent.iterdir() if ".bak-" in p.name]


def test_tar_case_distinct_terminfo_linux_vs_windows_and_exact_duplicate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    from backend.shared import archive as archive_mod

    # Exact duplicate member path must always fail on every OS
    dup_arc = _tar(
        tmp_path / "exact_dup.tar.gz",
        [_file("a/file.txt", b"one"), _file("a/file.txt", b"two")],
    )
    out_dup = tmp_path / "out_dup"
    out_dup.mkdir()
    with pytest.raises(ValueError, match="Duplicate archive member"):
        safe_extract_archive(dup_arc, out_dup)

    # Case-distinct terminfo entries (like python-build-standalone in Strata 0.1.80)
    terminfo_arc = _tar(
        tmp_path / "terminfo.tar.gz",
        [
            _file("python/share/terminfo/2/2621A", b"upper"),
            _file("python/share/terminfo/2/2621a", b"lower"),
        ],
    )
    orig_platform = sys.platform
    out_linux = tmp_path / "out_linux"
    out_linux.mkdir()
    monkeypatch.setattr(archive_mod.sys, "platform", "linux")
    safe_extract_archive(terminfo_arc, out_linux)
    if orig_platform.startswith("linux"):
        assert (out_linux / "python/share/terminfo/2/2621A").read_bytes() == b"upper"
        assert (out_linux / "python/share/terminfo/2/2621a").read_bytes() == b"lower"

    out_win = tmp_path / "out_win"
    out_win.mkdir()
    monkeypatch.setattr(archive_mod.sys, "platform", "win32")
    with pytest.raises(ValueError, match="case-colliding"):
        safe_extract_archive(terminfo_arc, out_win)

