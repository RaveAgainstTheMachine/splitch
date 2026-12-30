"""
Workspace-sandboxed filesystem & shell tool execution for `splitch-agent`.

Security invariants:
  - Every filesystem path is resolved and confined to `workspace_root` via `Path.is_relative_to`.
  - `write_file` and `edit_file` run `_run_post_edit_verification` for immediate syntax/lint feedback.
  - `run_command` executes in an OS-level sandbox when available (`bwrap` on Linux with
    read-only root + writable workspace bind + unshared network; `sandbox-exec` Seatbelt on macOS),
    inside an isolated process group (`start_new_session=True`), with `os.killpg(..., SIGKILL)`
    reaping on timeout or 4 MB flood and a strict 64 KB stdout RAM cap.
"""

from __future__ import annotations

import asyncio
import contextlib
import difflib
import json
import os
import py_compile
import re
import shutil
import signal
import subprocess
import sys
import tomllib
from collections.abc import Mapping
from pathlib import Path

from fastapi import HTTPException

from backend.router.config import default_data_root
from backend.shared.models import ToolExecRequest, ToolExecResponse, WorkspaceDirListing
from backend.shared.secrets import is_secret_env_key
from backend.shared.subproc import run_hidden, win_async_subprocess_kwargs

_SANDBOX_ENV_DENYLIST = frozenset(
    {
        "SPLITCH_API_KEY",
        "SPLITCH_API_KEY_HASH",
        "SPLITCH_AGENT_TOKEN",
        "SPLITCH_MASTER_KEY",
        "SPLITCH_MASTER_KEY_FILE",
        "SPLITCH_SESSION_SECRET",
        "SPLITCH_ROUTER_PUBLIC_KEY",
        "SPLITCH_VAULT_PATH",
        "CREDENTIALS_DIRECTORY",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "GH_TOKEN",
        "NPM_TOKEN",
        "WSLENV",
    }
)
_SANDBOX_ENV_SAFE_RUNTIME = frozenset(
    {
        "PATH",
        "PATHEXT",
        "PYTHONPATH",
        "VIRTUAL_ENV",
        "HOME",
        "USER",
        "LOGNAME",
        "LANG",
        "TERM",
        "SHELL",
        "PWD",
        "OLDPWD",
        "TMPDIR",
        "TEMP",
        "TMP",
        "SYSTEMROOT",
        "COMSPEC",
        "WINDIR",
        "LD_LIBRARY_PATH",
        "DYLD_LIBRARY_PATH",
    }
)
_URL_CRED_RE = re.compile(r"://[^/\s@]+@")


def build_scrubbed_sandbox_env(base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return a copy of `base_env` (default `os.environ`) stripped of tokens, keys, and URL credentials."""
    source = os.environ if base_env is None else base_env
    cleaned: dict[str, str] = {}
    for k, v in source.items():
        ku = k.strip().upper()
        if not ku:
            continue
        if _URL_CRED_RE.search(v or ""):
            continue
        if ku in _SANDBOX_ENV_DENYLIST:
            continue
        if ku not in _SANDBOX_ENV_SAFE_RUNTIME and not ku.startswith("LC_") and is_secret_env_key(ku):
            continue
        cleaned[k] = v
    return cleaned

IGNORED_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "target"}
MUTATING_WORKSPACE_TOOLS = frozenset({"write_file", "edit_file", "run_command"})

MAX_CMD_STDOUT_BYTES = 64 * 1024  # 64 KB hard RAM cap
MAX_CMD_DRAIN_BYTES = 4 * 1024 * 1024  # 4 MB runaway flood fuse
MAX_CMD_OUTPUT_CHARS = 12_000

_BWRAP_PROBE_CACHE: bool | None = None


def resolve_workspace_path(
    workspace_root: str, subpath: str, rel: str = "."
) -> tuple[Path, Path]:
    base_root = Path(workspace_root).resolve()
    raw_sub = (subpath or "").strip()
    if raw_sub.startswith(("\\\\", "//")):
        raise HTTPException(status_code=403, detail="UNC/network workspace subpath blocked")
    ws_root = (base_root / raw_sub.lstrip("/\\")).resolve() if raw_sub else base_root
    if not ws_root.is_relative_to(base_root):
        raise HTTPException(status_code=403, detail="Workspace subpath outside allowed root")
    raw_rel = (rel or "").strip()
    if raw_rel.startswith(("\\\\", "//")):
        raise HTTPException(status_code=403, detail="UNC/network path blocked")
    target = (ws_root / raw_rel.lstrip("/\\")).resolve() if raw_rel and raw_rel != "." else ws_root
    if not target.is_relative_to(ws_root):
        raise HTTPException(status_code=403, detail="Path traversal blocked")
    return ws_root, target


def run_post_edit_verification(target: Path, ws_root: Path) -> dict[str, str | bool]:
    """Fast (<3s) syntax/lint verification harness triggered after `write_file` / `edit_file`."""
    ext = target.suffix.lower()
    rel_str = str(target.relative_to(ws_root)) if target.is_relative_to(ws_root) else target.name

    if ext == ".py":
        try:
            py_compile.compile(str(target), doraise=True)
        except py_compile.PyCompileError as exc:
            return {
                "checked": True,
                "ok": False,
                "checker": "py_compile",
                "output": str(exc.msg)[:600],
            }
        ruff_bin = shutil.which("ruff")
        if ruff_bin:
            try:
                proc = run_hidden(
                    [ruff_bin, "check", "--output-format=concise", str(target)],
                    cwd=str(ws_root),
                    capture_output=True,
                    text=True,
                    timeout=3.0,
                    check=False,
                )
                if proc.returncode != 0:
                    diag = (proc.stdout or proc.stderr).strip()[:600]
                    return {"checked": True, "ok": False, "checker": "ruff", "output": diag}
                return {
                    "checked": True,
                    "ok": True,
                    "checker": "py_compile+ruff",
                    "output": f"{rel_str} syntax & ruff lint clean",
                }
            except (OSError, subprocess.TimeoutExpired):
                pass
        return {
            "checked": True,
            "ok": True,
            "checker": "py_compile",
            "output": f"{rel_str} Python syntax valid",
        }

    if ext in (".sh", ".bash"):
        bash_path = shutil.which("bash")
        sh_path = shutil.which("sh")
        # On Windows, System32\bash.exe is WSL and rejects Windows C:\... paths.
        if sys.platform == "win32" and bash_path and "system32" in bash_path.lower():
            bash_path = None
        shell_bin = bash_path if (ext == ".bash" and bash_path) else (sh_path or bash_path)
        if not shell_bin:
            return {"checked": False, "ok": True, "checker": "none", "output": ""}
        try:
            proc = run_hidden(
                [shell_bin, "-n", str(target)],
                cwd=str(ws_root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=3.0,
                check=False,
            )
            if proc.returncode != 0:
                return {
                    "checked": True,
                    "ok": False,
                    "checker": f"{Path(shell_bin).name} -n",
                    "output": (proc.stderr or proc.stdout).strip()[:600],
                }
            return {
                "checked": True,
                "ok": True,
                "checker": f"{Path(shell_bin).name} -n",
                "output": f"{rel_str} shell syntax valid",
            }
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {"checked": True, "ok": False, "checker": Path(shell_bin).name, "output": str(exc)[:300]}

    if ext == ".json":
        try:
            json.loads(target.read_text(encoding="utf-8"))
            return {"checked": True, "ok": True, "checker": "json", "output": f"{rel_str} valid JSON"}
        except ValueError as exc:
            return {"checked": True, "ok": False, "checker": "json", "output": str(exc)[:400]}

    if ext == ".toml":
        try:
            tomllib.loads(target.read_text(encoding="utf-8"))
            return {"checked": True, "ok": True, "checker": "tomllib", "output": f"{rel_str} valid TOML"}
        except ValueError as exc:
            return {"checked": True, "ok": False, "checker": "tomllib", "output": str(exc)[:400]}

    if ext in (".js", ".mjs", ".cjs") and shutil.which("node"):
        try:
            proc = run_hidden(
                ["node", "--check", str(target)],
                cwd=str(ws_root),
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )
            if proc.returncode != 0:
                return {
                    "checked": True,
                    "ok": False,
                    "checker": "node --check",
                    "output": (proc.stderr or proc.stdout).strip()[:600],
                }
            return {
                "checked": True,
                "ok": True,
                "checker": "node --check",
                "output": f"{rel_str} JS syntax valid",
            }
        except (OSError, subprocess.TimeoutExpired):
            pass

    return {"checked": False, "ok": True, "checker": "none", "output": ""}


_SENSITIVE_READ_NAMES = frozenset({
    ".env",
    ".master.key",
    "secrets.enc",
    ".netrc",
    ".npmrc",
    ".pypirc",
    "credentials.json",
})
_SENSITIVE_READ_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".jks")
_SENSITIVE_READ_PREFIXES = (".env.", "id_rsa", "id_ed25519", "id_ecdsa")
_READ_FILE_SCAN_BYTES = 4 * 1024 * 1024


def _is_protected_git_path(target: Path, ws_root: Path) -> bool:
    if any(p.lower() == ".git" for p in target.resolve().parts):
        return True
    try:
        rel_parts = target.resolve().relative_to(ws_root.resolve()).parts
    except ValueError:
        return False
    return any(p.lower() == ".git" for p in rel_parts)


def _is_sensitive_read_path(target: Path, ws_root: Path) -> bool:
    if os.environ.get("SPLITCH_ALLOW_SENSITIVE_READS", "").strip() == "1":
        return False
    name = target.name.lower()
    if name in _SENSITIVE_READ_NAMES or name.startswith(_SENSITIVE_READ_PREFIXES):
        return True
    if name.endswith(_SENSITIVE_READ_SUFFIXES):
        return True
    resolved_parts = [p.lower() for p in target.resolve().parts]
    return ".aws" in resolved_parts and "credentials" in resolved_parts


def _leading_indent(line: str) -> str:
    idx = 0
    while idx < len(line) and line[idx] in (" ", "\t"):
        idx += 1
    return line[:idx]


def _find_nearest_lines_snippet(
    file_lines: list[str], target_lines: list[str], *, line_offset: int = 1, max_lines: int = 10
) -> str:
    """Return up to `max_lines` numbered lines around the closest SequenceMatcher window."""
    if not file_lines or not target_lines:
        return ""
    norm_target = "\n".join(ln.strip() for ln in target_lines)
    win = max(1, min(len(target_lines), len(file_lines)))
    best_ratio = 0.0
    best_idx = 0
    max_start = max(0, len(file_lines) - win)
    # Cap scan steps on very large files so edit_file miss stays fast
    step = 1 if max_start <= 800 else max(1, max_start // 400)
    for i in range(0, max_start + 1, step):
        cand = "\n".join(ln.strip() for ln in file_lines[i : i + win])
        ratio = difflib.SequenceMatcher(None, norm_target, cand).ratio()
        if ratio > best_ratio:
            best_ratio = ratio
            best_idx = i
    if best_ratio < 0.35:
        return ""
    half_pad = max(0, (max_lines - win) // 2)
    s_idx = max(0, best_idx - half_pad)
    e_idx = min(len(file_lines), s_idx + max_lines)
    if e_idx - s_idx < max_lines and s_idx > 0:
        s_idx = max(0, e_idx - max_lines)
    start_ln = line_offset + s_idx
    end_ln = line_offset + e_idx - 1
    body = "\n".join(
        f"{line_offset + idx}: {file_lines[idx].rstrip(chr(10) + chr(13))}"
        for idx in range(s_idx, e_idx)
    )
    pct = round(best_ratio * 100)
    return f" Nearest lines (L{start_ln}-L{end_ln}, {pct}% match):\n{body}"


def _reindent_replacement(
    matched_lines: list[str], target_lines: list[str], replacement_lines: list[str]
) -> list[str]:
    """Adjust replacement block indentation by the base-indent delta between match and target."""
    src_base = ""
    for ln in target_lines:
        if ln.strip():
            src_base = _leading_indent(ln)
            break
    dst_base = ""
    for ln in matched_lines:
        if ln.strip():
            dst_base = _leading_indent(ln)
            break
    if src_base == dst_base:
        return replacement_lines
    out: list[str] = []
    for ln in replacement_lines:
        if not ln.strip():
            out.append(ln)
            continue
        if src_base and ln.startswith(src_base):
            out.append(dst_base + ln[len(src_base) :])
        elif not src_base:
            out.append(dst_base + ln)
        else:
            out.append(dst_base + ln.lstrip(" \t"))
    return out


def _apply_resilient_edit(
    old_text: str,
    target_str: str,
    replacement_str: str,
    *,
    start_line: int | None = None,
    end_line: int | None = None,
    replace_all: bool = False,
) -> tuple[bool, str, str, str]:
    """
    Multi-pass resilient file edit:
      1. `exact`: exact substring match (optional line window)
      2. `rstrip`: line-by-line match ignoring trailing spaces/tabs/CR (preserves file EOL)
      3. `indent_flex`: line-by-line match ignoring leading/trailing whitespace with re-indent
    Returns `(ok, new_text, match_mode, message)`.
    """
    if not target_str:
        return False, old_text, "none", "Missing 'target' argument."

    orig_lines = old_text.splitlines(keepends=True)
    total_lines = len(orig_lines)
    if start_line is not None or end_line is not None:
        s_ln = max(1, int(start_line or 1))
        e_ln = min(total_lines, int(end_line or total_lines))
        if s_ln > e_ln or s_ln > total_lines:
            return (
                False,
                old_text,
                "none",
                f"Invalid line range L{s_ln}-L{e_ln} (file has {total_lines} lines).",
            )
        prefix_text = "".join(orig_lines[: s_ln - 1])
        window_lines = orig_lines[s_ln - 1 : e_ln]
        suffix_text = "".join(orig_lines[e_ln:])
        line_offset = s_ln
    else:
        prefix_text = ""
        window_lines = orig_lines
        suffix_text = ""
        line_offset = 1

    window_text = "".join(window_lines)
    eol = "\r\n" if "\r\n" in window_text else ("\r\n" if "\r\n" in old_text else "\n")

    # Pass 1: exact substring match
    exact_count = window_text.count(target_str)
    if exact_count > 1 and not replace_all:
        hit_lines: list[int] = []
        pos = 0
        while True:
            idx = window_text.find(target_str, pos)
            if idx < 0:
                break
            hit_lines.append(line_offset + window_text.count("\n", 0, idx))
            pos = idx + max(1, len(target_str))
        return (
            False,
            old_text,
            "exact",
            (
                f"Ambiguous match: target appears {exact_count} times at lines {hit_lines}. "
                "Pass start_line/end_line or replace_all=true."
            ),
        )
    if exact_count >= 1:
        replaced = (
            window_text.replace(target_str, replacement_str)
            if replace_all
            else window_text.replace(target_str, replacement_str, 1)
        )
        return True, prefix_text + replaced + suffix_text, "exact", f"Replaced {exact_count} occurrence(s) (exact)."

    target_lines_no_eol = target_str.splitlines()
    if not target_lines_no_eol:
        return False, old_text, "none", "Target string is empty."
    repl_lines_no_eol = replacement_str.splitlines()
    repl_had_trailing_nl = replacement_str.endswith(("\n", "\r\n"))
    win_no_eol = [ln.rstrip("\r\n") for ln in window_lines]
    t_len = len(target_lines_no_eol)

    def _build_replaced(match_starts: list[int], *, reindent: bool) -> str:
        out_parts: list[str] = []
        cursor = 0
        for st in match_starts:
            out_parts.extend(window_lines[cursor:st])
            matched_block = win_no_eol[st : st + t_len]
            last_orig = window_lines[st + t_len - 1]
            block_had_nl = last_orig.endswith(("\n", "\r\n"))
            r_lines = (
                _reindent_replacement(matched_block, target_lines_no_eol, repl_lines_no_eol)
                if reindent
                else repl_lines_no_eol
            )
            if r_lines:
                block_text = eol.join(r_lines)
                if block_had_nl or repl_had_trailing_nl:
                    block_text += eol
                out_parts.append(block_text)
            cursor = st + t_len
        out_parts.extend(window_lines[cursor:])
        return "".join(out_parts)

    def _find_non_overlapping(norm_fn) -> list[int]:
        if t_len > len(win_no_eol):
            return []
        t_norm = [norm_fn(ln) for ln in target_lines_no_eol]
        hits: list[int] = []
        i = 0
        while i <= len(win_no_eol) - t_len:
            if [norm_fn(win_no_eol[i + j]) for j in range(t_len)] == t_norm:
                hits.append(i)
                i += t_len
            else:
                i += 1
        return hits

    # Pass 2: trailing-whitespace / CRLF tolerant
    rstrip_hits = _find_non_overlapping(lambda s: s.rstrip(" \t\r"))
    if len(rstrip_hits) > 1 and not replace_all:
        hit_lines = [line_offset + idx for idx in rstrip_hits]
        return (
            False,
            old_text,
            "rstrip",
            (
                f"Ambiguous match (rstrip): target appears {len(rstrip_hits)} times at lines {hit_lines}. "
                "Pass start_line/end_line or replace_all=true."
            ),
        )
    if len(rstrip_hits) >= 1:
        replaced = _build_replaced(rstrip_hits if replace_all else rstrip_hits[:1], reindent=False)
        return (
            True,
            prefix_text + replaced + suffix_text,
            "rstrip",
            f"Replaced {len(rstrip_hits) if replace_all else 1} occurrence(s) (rstrip).",
        )

    # Pass 3: indentation-flexible (for multi-line or distinctive >=12-char blocks)
    if t_len >= 2 or len(target_str.strip()) >= 12:
        indent_hits = _find_non_overlapping(lambda s: s.strip())
        if len(indent_hits) > 1 and not replace_all:
            hit_lines = [line_offset + idx for idx in indent_hits]
            return (
                False,
                old_text,
                "indent_flex",
                (
                    f"Ambiguous match (indent_flex): target appears {len(indent_hits)} times at lines {hit_lines}. "
                    "Pass start_line/end_line or replace_all=true."
                ),
            )
        if len(indent_hits) >= 1:
            replaced = _build_replaced(
                indent_hits if replace_all else indent_hits[:1], reindent=True
            )
            return (
                True,
                prefix_text + replaced + suffix_text,
                "indent_flex",
                f"Replaced {len(indent_hits) if replace_all else 1} occurrence(s) (indent_flex).",
            )

    hint = _find_nearest_lines_snippet(window_lines, target_lines_no_eol, line_offset=line_offset)
    return (
        False,
        old_text,
        "none",
        f"Target string not found. Read the file first to verify exact lines.{hint}",
    )


def exec_fs_tool(req: ToolExecRequest, workspace_root: str) -> ToolExecResponse:
    ws_root, _ = resolve_workspace_path(workspace_root, req.workspace_subpath)
    args = req.arguments

    if req.tool == "list_dir":
        _, target = resolve_workspace_path(
            workspace_root, req.workspace_subpath, str(args.get("path", "."))
        )
        if not target.exists() or not target.is_dir():
            return ToolExecResponse(ok=False, output=f"Directory not found: {target}")
        entries = []
        def _safe_sort_key(p: Path) -> tuple[bool, str]:
            try:
                is_d = p.is_dir()
            except OSError:
                is_d = False
            return (not is_d, p.name.lower())

        for item in sorted(target.iterdir(), key=_safe_sort_key):
            if item.name in IGNORED_DIRS:
                continue
            try:
                suffix = "/" if item.is_dir() else f" ({item.stat().st_size} B)"
            except OSError:
                continue
            entries.append(f"{item.name}{suffix}")
            if len(entries) >= 150:
                entries.append("... (truncated)")
                break
        return ToolExecResponse(ok=True, output="\n".join(entries) or "(empty directory)")

    if req.tool == "read_file":
        rel = str(args.get("path", ""))
        if not rel:
            return ToolExecResponse(ok=False, output="Missing 'path' argument")
        _, target = resolve_workspace_path(workspace_root, req.workspace_subpath, rel)
        if not target.is_file():
            return ToolExecResponse(ok=False, output=f"File not found: {rel}")
        if _is_sensitive_read_path(target, ws_root):
            return ToolExecResponse(
                ok=False,
                output=f"Refusing to read sensitive credential/key file: {rel}",
            )
        start = max(1, int(args.get("start_line") or 1))
        end = max(start, int(args.get("end_line") or (start + 249)))
        numbered: list[str] = []
        bytes_scanned = 0
        with target.open("r", encoding="utf-8", errors="replace") as fh:
            for idx, line in enumerate(fh, 1):
                bytes_scanned += len(line.encode("utf-8", errors="replace"))
                if idx >= start:
                    numbered.append(f"{idx}: {line.rstrip(chr(10) + chr(13))}")
                if idx >= end or bytes_scanned >= _READ_FILE_SCAN_BYTES:
                    break
        text = "\n".join(numbered)
        if len(text) > 30_000:
            text = text[:30_000] + "\n... (truncated)"
        return ToolExecResponse(ok=True, output=text or "(empty file)")

    if req.tool == "write_file":
        rel = str(args.get("path", ""))
        content = str(args.get("content", ""))
        if not rel:
            return ToolExecResponse(ok=False, output="Missing 'path' argument")
        _, target = resolve_workspace_path(workspace_root, req.workspace_subpath, rel)
        if _is_protected_git_path(target, ws_root):
            return ToolExecResponse(
                ok=False,
                output="Refusing to modify protected .git metadata directory",
            )
        old_text = target.read_text(encoding="utf-8", errors="replace") if target.is_file() else ""
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        diff_lines = list(
            difflib.unified_diff(
                old_text.splitlines(keepends=True),
                content.splitlines(keepends=True),
                fromfile=f"a/{rel}",
                tofile=f"b/{rel}",
                n=3,
            )
        )
        diff_str = "".join(diff_lines)[:12_000] if diff_lines else "(no diff)"
        ver = run_post_edit_verification(target, ws_root)
        ver_note = ""
        if ver.get("checked"):
            mark = "✓" if ver.get("ok") else "✗"
            ver_note = f"\n[post-edit verification ({ver['checker']}): {mark} {ver['output']}]"
        return ToolExecResponse(
            ok=True,
            output=f"Wrote {len(content)} bytes to {rel}{ver_note}",
            diff=diff_str,
            verification=ver,
        )

    if req.tool == "edit_file":
        rel = str(args.get("path", ""))
        target_str = str(args.get("target", ""))
        replacement_str = str(args.get("replacement", ""))
        if not rel or not target_str:
            return ToolExecResponse(ok=False, output="Missing 'path' or 'target' argument")
        _, target = resolve_workspace_path(workspace_root, req.workspace_subpath, rel)
        if _is_protected_git_path(target, ws_root):
            return ToolExecResponse(
                ok=False,
                output="Refusing to modify protected .git metadata directory",
            )
        if not target.is_file():
            return ToolExecResponse(ok=False, output=f"File not found: {rel}")
        old_text = target.read_text(encoding="utf-8", errors="replace")
        raw_sl = args.get("start_line")
        raw_el = args.get("end_line")
        start_line = int(raw_sl) if raw_sl is not None else None
        end_line = int(raw_el) if raw_el is not None else None
        replace_all = bool(args.get("replace_all", False))
        ok_edit, new_text, match_mode, edit_msg = _apply_resilient_edit(
            old_text,
            target_str,
            replacement_str,
            start_line=start_line,
            end_line=end_line,
            replace_all=replace_all,
        )
        if not ok_edit:
            return ToolExecResponse(
                ok=False,
                output=f"{rel}: {edit_msg}",
            )
        target.write_text(new_text, encoding="utf-8")
        diff_lines = list(
            difflib.unified_diff(
                old_text.splitlines(keepends=True),
                new_text.splitlines(keepends=True),
                fromfile=f"a/{rel}",
                tofile=f"b/{rel}",
                n=3,
            )
        )
        diff_str = "".join(diff_lines)[:12_000] if diff_lines else "(no diff)"
        ver = run_post_edit_verification(target, ws_root)
        ver_note = ""
        if ver.get("checked"):
            mark = "✓" if ver.get("ok") else "✗"
            ver_note = f"\n[post-edit verification ({ver['checker']}): {mark} {ver['output']}]"
        return ToolExecResponse(
            ok=True,
            output=f"{edit_msg} in {rel} [match={match_mode}]{ver_note}",
            diff=diff_str,
            verification=ver,
        )

    if req.tool == "grep_search":
        query = str(args.get("query", "")).strip()
        if not query:
            return ToolExecResponse(ok=False, output="Missing 'query' argument")
        _, target = resolve_workspace_path(
            workspace_root, req.workspace_subpath, str(args.get("path", "."))
        )
        matches: list[str] = []
        pattern = re.compile(re.escape(query), re.IGNORECASE)
        for root_dir, dirs, files in os.walk(target):
            dirs[:] = [d for d in dirs if d not in IGNORED_DIRS and not d.startswith(".")]
            for fname in files:
                fpath = Path(root_dir) / fname
                try:
                    resolved_f = fpath.resolve()
                    if not resolved_f.is_relative_to(ws_root):
                        continue
                    if _is_sensitive_read_path(resolved_f, ws_root):
                        continue
                    if resolved_f.stat().st_size > 512_000:
                        continue
                    for idx, line in enumerate(
                        resolved_f.read_text(encoding="utf-8", errors="ignore").splitlines(), 1
                    ):
                        if pattern.search(line):
                            rel_p = resolved_f.relative_to(ws_root).as_posix()
                            matches.append(f"{rel_p}:{idx}: {line.strip()[:160]}")
                            if len(matches) >= 40:
                                return ToolExecResponse(
                                    ok=True, output="\n".join(matches) + "\n... (capped at 40)"
                                )
                except OSError:
                    continue
        return ToolExecResponse(ok=True, output="\n".join(matches) or "No matches found.")

    return ToolExecResponse(ok=False, output=f"Unsupported filesystem tool: {req.tool}")


def list_workspace_dirs(workspace_root: str, subpath: str) -> WorkspaceDirListing:
    base_root = Path(workspace_root).resolve()
    ws_root, _ = resolve_workspace_path(workspace_root, subpath, ".")
    if not ws_root.exists() or not ws_root.is_dir():
        raise HTTPException(status_code=404, detail=f"Directory not found: {subpath or '.'}")
    rel_sub = "" if ws_root == base_root else str(ws_root.relative_to(base_root))
    parent: str | None = None
    if ws_root != base_root:
        p = ws_root.parent
        parent = "" if p == base_root else str(p.relative_to(base_root))
    dirs: list[str] = []
    for item in sorted(ws_root.iterdir(), key=lambda entry: entry.name.lower()):
        if item.name.startswith(".") or item.name in IGNORED_DIRS:
            continue
        with contextlib.suppress(OSError):
            if item.is_dir():
                dirs.append(item.name)
                if len(dirs) >= 200:
                    break
    return WorkspaceDirListing(root=str(base_root), subpath=rel_sub, parent=parent, dirs=dirs)


# ── OS-Level Command Sandbox (`bwrap` on Linux, Seatbelt `sandbox-exec` on macOS) ──

_SENSITIVE_HOME_DIRS: tuple[str, ...] = (
    ".ssh",
    ".gnupg",
    ".aws",
    ".kube",
    ".docker",
    ".config/splitch",
    ".config/gh",
    ".config/gcloud",
    ".config/chromium",
    ".config/google-chrome",
    ".config/BraveSoftware",
    ".mozilla",
    ".local/share/keyrings",
    "Library/Keychains",
    "Library/Cookies",
    "Library/Application Support/Google/Chrome",
    "Library/Application Support/Firefox",
)

_SENSITIVE_HOME_FILES: tuple[str, ...] = (
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".git-credentials",
)


def reset_sandbox_caches() -> None:
    """Clear cached OS sandbox probe results (useful in tests and after env changes)."""
    global _BWRAP_PROBE_CACHE
    _BWRAP_PROBE_CACHE = None


def _probe_bwrap_works() -> bool:
    global _BWRAP_PROBE_CACHE
    if _BWRAP_PROBE_CACHE is not None:
        return _BWRAP_PROBE_CACHE
    bwrap = shutil.which("bwrap")
    if not bwrap or not sys.platform.startswith("linux"):
        _BWRAP_PROBE_CACHE = False
        return False
    try:
        proc = run_hidden(
            [
                bwrap,
                "--ro-bind",
                "/",
                "/",
                "--dev",
                "/dev",
                "--proc",
                "/proc",
                "--tmpfs",
                "/tmp",
                "--unshare-pid",
                "--unshare-ipc",
                "--unshare-uts",
                "--cap-drop",
                "ALL",
                "--unshare-net",
                "--",
                "/bin/sh",
                "-c",
                "true",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3.0,
            check=False,
        )
        _BWRAP_PROBE_CACHE = proc.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        _BWRAP_PROBE_CACHE = False
    return _BWRAP_PROBE_CACHE


def _find_seatbelt_bin() -> str | None:
    if sys.platform != "darwin":
        return None
    return shutil.which("sandbox-exec") or (
        "/usr/bin/sandbox-exec" if Path("/usr/bin/sandbox-exec").is_file() else None
    )


def detect_effective_sandbox(mode: str = "required", *, allow_net: bool = False) -> str:
    """
    Report the active OS command sandbox label for `mode` without executing a command:
    `bwrap`, `bwrap+net`, `seatbelt`, `seatbelt+net`, `appcontainer`, `appcontainer+net`,
    `wsl-bwrap`, `wsl-bwrap+net`, `host`, or `unavailable`.
    """
    cleaned = (mode or "required").strip().lower()
    suffix = "+net" if allow_net else ""
    if cleaned in ("none", "off", "host", "disabled"):
        return "host"
    if cleaned in ("bwrap", "required", "strict", "auto") and sys.platform.startswith("linux"):
        if shutil.which("bwrap") and _probe_bwrap_works():
            return f"bwrap{suffix}"
        if cleaned in ("bwrap", "required", "strict"):
            return "unavailable"
    if cleaned in ("seatbelt", "required", "strict", "auto") and sys.platform == "darwin":
        if _find_seatbelt_bin():
            return f"seatbelt{suffix}"
        if cleaned in ("seatbelt", "required", "strict"):
            return "unavailable"
    if sys.platform == "win32":
        from backend.agent.win_sandbox import probe_appcontainer_works, probe_wsl_bwrap_works

        if cleaned == "wsl-bwrap":
            return f"wsl-bwrap{suffix}" if probe_wsl_bwrap_works() else "unavailable"
        if cleaned in ("appcontainer", "required", "strict", "auto"):
            if probe_appcontainer_works():
                return f"appcontainer{suffix}"
            if cleaned != "appcontainer" and probe_wsl_bwrap_works():
                return f"wsl-bwrap{suffix}"
            if cleaned in ("appcontainer", "required", "strict"):
                return "unavailable"
    if cleaned in ("required", "strict", "bwrap", "seatbelt", "appcontainer", "wsl-bwrap"):
        return "unavailable"
    return "host"


def _seatbelt_escape(path_str: str) -> str:
    return path_str.replace("\\", "\\\\").replace('"', '\\"')


def _append_bwrap_read_masks(argv: list[str], ws_root: Path) -> None:
    """
    Tighten read isolation inside Linux `bwrap`:
      - If workspace is distinct from `$HOME`, overlay `--tmpfs $HOME` BEFORE binding `ws_root`
        so the entire home directory outside `ws_root` is hidden (`~/.ssh`, browser profiles,
        Splitch vault/keys, etc.), while preserving Python runtime prefixes if they live in `$HOME`.
      - Mask `/root` and `SPLITCH_DATA_ROOT` whenever they do not contain `ws_root`.
    """
    ws_res = ws_root.resolve()
    home_res = Path.home().resolve()
    data_res = default_data_root().resolve()

    if ws_res != home_res and home_res.is_dir():
        argv.extend(["--tmpfs", str(home_res)])
        # Preserve read-only Python runtime prefixes located under $HOME so venvs/uv work
        seen_rt: set[Path] = set()
        for raw_prefix in (sys.prefix, sys.base_prefix):
            if not raw_prefix:
                continue
            p = Path(raw_prefix).resolve()
            if (
                p not in seen_rt
                and p.is_dir()
                and p != home_res
                and p.is_relative_to(home_res)
                and not p.is_relative_to(data_res)
                and not p.is_relative_to(ws_res)
            ):
                seen_rt.add(p)
                argv.extend(["--ro-bind", str(p), str(p)])

    root_home = Path("/root")
    if root_home != home_res and root_home != ws_res and not ws_res.is_relative_to(root_home) and root_home.is_dir():
        argv.extend(["--tmpfs", "/root"])

    if (
        data_res.is_dir()
        and data_res != ws_res
        and not ws_res.is_relative_to(data_res)
        and (ws_res == home_res or not data_res.is_relative_to(home_res))
    ):
        argv.extend(["--tmpfs", str(data_res)])


def _append_bwrap_post_ws_masks(argv: list[str], ws_root: Path) -> None:
    """
    Even if a user runs with `WORKSPACE_ROOT == $HOME`, mask sensitive secret dirs/files
    AFTER binding `ws_root` so `~/.ssh`, `~/.aws`, browser profiles, and Splitch vault/keys
    remain unreadable.
    """
    ws_res = ws_root.resolve()
    home_res = Path.home().resolve()
    data_res = default_data_root().resolve()

    if ws_res == home_res or home_res.is_relative_to(ws_res):
        for rel in _SENSITIVE_HOME_DIRS:
            target = home_res / rel
            if target.is_dir():
                argv.extend(["--tmpfs", str(target)])
        for rel in _SENSITIVE_HOME_FILES:
            target = home_res / rel
            if target.is_file():
                argv.extend(["--ro-bind", "/dev/null", str(target)])
        if data_res.is_dir() and data_res != ws_res and data_res.is_relative_to(ws_res):
            argv.extend(["--tmpfs", str(data_res)])

    git_dir = ws_res / ".git"
    if git_dir.exists():
        argv.extend(["--ro-bind", str(git_dir), str(git_dir)])


def build_sandboxed_command(
    cmd: str,
    ws_root: Path,
    cwd: Path,
    *,
    mode: str = "required",
    allow_net: bool = False,
) -> tuple[list[str] | None, str]:
    """
    Build an OS-sandboxed command argv for `run_command`.
    Returns `(argv, sandbox_label)` where `argv is None` signals fallback to host shell.
    Modes:
      - `required` / `strict` (default): fail closed if no OS sandbox (`bwrap` / `seatbelt`) works.
      - `bwrap` / `seatbelt`: require that specific OS sandbox.
      - `auto`: use OS sandbox when available, falling back to `"host"` if unavailable.
      - `none` / `off` / `host` / `disabled`: explicitly run directly on the host shell.
    """
    cleaned_mode = (mode or "required").strip().lower()
    suffix = "+net" if allow_net else ""
    if cleaned_mode in ("none", "off", "host", "disabled"):
        return None, "host"

    if cleaned_mode == "bwrap" or (
        cleaned_mode in ("required", "strict", "auto") and sys.platform.startswith("linux")
    ):
        bwrap = shutil.which("bwrap")
        if bwrap and _probe_bwrap_works():
            ws_res = ws_root.resolve()
            cwd_res = cwd.resolve()
            argv = [
                bwrap,
                "--ro-bind",
                "/",
                "/",
                "--dev",
                "/dev",
                "--proc",
                "/proc",
                "--tmpfs",
                "/tmp",
            ]
            _append_bwrap_read_masks(argv, ws_res)
            argv.extend(["--bind", str(ws_res), str(ws_res)])
            _append_bwrap_post_ws_masks(argv, ws_res)
            argv.extend([
                "--unshare-pid",
                "--unshare-ipc",
                "--unshare-uts",
                "--cap-drop",
                "ALL",
                "--chdir",
                str(cwd_res),
                "--die-with-parent",
            ])
            if not allow_net:
                argv.append("--unshare-net")
            argv.extend(["--", "/bin/sh", "-c", cmd])
            return argv, f"bwrap{suffix}"
        if cleaned_mode in ("bwrap", "required", "strict"):
            raise RuntimeError(
                "OS command sandbox required (SPLITCH_CMD_SANDBOX="
                f"{cleaned_mode}) but working `bwrap` (bubblewrap) is unavailable. "
                "Install bubblewrap or explicitly opt out with SPLITCH_CMD_SANDBOX=none."
            )

    if cleaned_mode == "seatbelt" or (
        cleaned_mode in ("required", "strict", "auto") and sys.platform == "darwin"
    ):
        sb_exec = _find_seatbelt_bin()
        if sb_exec:
            ws_res = ws_root.resolve()
            home_res = Path.home().resolve()
            data_res = default_data_root().resolve()
            ws_esc = _seatbelt_escape(str(ws_res))
            deny_read_clauses: list[str] = []
            for rel in (*_SENSITIVE_HOME_DIRS, *_SENSITIVE_HOME_FILES):
                target = home_res / rel
                if target != ws_res and not ws_res.is_relative_to(target):
                    deny_read_clauses.append(f'(subpath "{_seatbelt_escape(str(target))}")')
            if data_res != ws_res and not ws_res.is_relative_to(data_res):
                deny_read_clauses.append(f'(subpath "{_seatbelt_escape(str(data_res))}")')
            deny_read_rule = (
                f"(deny file-read* {' '.join(deny_read_clauses)})\n" if deny_read_clauses else ""
            )
            net_rule = "" if allow_net else "(deny network-outbound)\n"
            git_esc = _seatbelt_escape(str((ws_res / ".git").resolve()))
            profile = (
                "(version 1)\n"
                "(allow default)\n"
                "(deny file-write*)\n"
                f'(allow file-write* (subpath "{ws_esc}") '
                '(subpath "/tmp") (subpath "/private/tmp") (literal "/dev/null"))\n'
                f'(deny file-write* (subpath "{git_esc}"))\n'
                f"{deny_read_rule}"
                f"{net_rule}"
            )
            return [sb_exec, "-p", profile, "/bin/sh", "-c", cmd], f"seatbelt{suffix}"
        if cleaned_mode in ("seatbelt", "required", "strict"):
            raise RuntimeError(
                "OS command sandbox required (SPLITCH_CMD_SANDBOX="
                f"{cleaned_mode}) but `/usr/bin/sandbox-exec` is unavailable. "
                "Explicitly opt out with SPLITCH_CMD_SANDBOX=none."
            )

    if sys.platform == "win32" and cleaned_mode in (
        "appcontainer",
        "wsl-bwrap",
        "required",
        "strict",
        "auto",
    ):
        from backend.agent.win_sandbox import (
            build_wsl_bwrap_argv,
            probe_appcontainer_works,
            probe_wsl_bwrap_works,
        )

        if cleaned_mode == "wsl-bwrap":
            if probe_wsl_bwrap_works():
                wsl_bin = shutil.which("wsl") or shutil.which("wsl.exe") or "wsl.exe"
                return (
                    build_wsl_bwrap_argv(cmd, ws_root, cwd, allow_net=allow_net, wsl_bin=wsl_bin),
                    f"wsl-bwrap{suffix}",
                )
            raise RuntimeError(
                "OS command sandbox required (SPLITCH_CMD_SANDBOX=wsl-bwrap) "
                "but WSL2 with `bwrap` is unavailable."
            )
        if probe_appcontainer_works():
            return None, f"appcontainer{suffix}"
        if cleaned_mode != "appcontainer" and probe_wsl_bwrap_works():
            wsl_bin = shutil.which("wsl") or shutil.which("wsl.exe") or "wsl.exe"
            return (
                build_wsl_bwrap_argv(cmd, ws_root, cwd, allow_net=allow_net, wsl_bin=wsl_bin),
                f"wsl-bwrap{suffix}",
            )
        if cleaned_mode in ("appcontainer", "required", "strict"):
            raise RuntimeError(
                "OS command sandbox required (SPLITCH_CMD_SANDBOX="
                f"{cleaned_mode}) but neither Win32 AppContainer nor WSL2 bwrap is available. "
                "Explicitly opt out with SPLITCH_CMD_SANDBOX=none."
            )

    if cleaned_mode in ("required", "strict", "appcontainer", "wsl-bwrap"):
        raise RuntimeError(
            "OS command sandbox required (SPLITCH_CMD_SANDBOX="
            f"{cleaned_mode}) but no OS sandbox is available on platform '{sys.platform}'. "
            "Explicitly opt out with SPLITCH_CMD_SANDBOX=none."
        )

    return None, "host"


def kill_proc_tree(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    if os.name != "nt":
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(proc.pid, signal.SIGKILL)
            return
    else:
        with contextlib.suppress(Exception):
            import psutil as _psutil

            parent = _psutil.Process(proc.pid)
            for child in parent.children(recursive=True):
                with contextlib.suppress(_psutil.Error):
                    child.kill()
    with contextlib.suppress(ProcessLookupError, OSError):
        proc.kill()


async def run_sandboxed_shell_command(
    cmd: str,
    ws_root: Path,
    cwd: Path,
    *,
    timeout_s: float = 20.0,
    sandbox_mode: str = "required",
    allow_net: bool = False,
) -> ToolExecResponse:
    try:
        argv, sandbox_label = build_sandboxed_command(
            cmd, ws_root, cwd, mode=sandbox_mode, allow_net=allow_net
        )
    except RuntimeError as exc:
        return ToolExecResponse(ok=False, output=str(exc), exit_code=1, sandbox="error")

    if sandbox_label in ("appcontainer", "appcontainer+net"):
        from backend.agent.win_sandbox import run_in_appcontainer

        return await asyncio.to_thread(
            run_in_appcontainer,
            cmd,
            ws_root,
            cwd,
            timeout_s=timeout_s,
            allow_net=allow_net,
        )

    proc: asyncio.subprocess.Process | None = None
    buf = bytearray()
    truncated = False
    flood_killed = False
    try:
        child_env = build_scrubbed_sandbox_env()
        if argv is not None:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=str(cwd),
                env=child_env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                start_new_session=(os.name != "nt"),
                **win_async_subprocess_kwargs(),
            )
        else:
            proc = await asyncio.create_subprocess_shell(
                cmd,
                cwd=str(cwd),
                env=child_env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                start_new_session=(os.name != "nt"),
                **win_async_subprocess_kwargs(),
            )
        assert proc.stdout is not None

        async def _stream_bounded() -> None:
            nonlocal truncated, flood_killed
            total_read = 0
            while True:
                chunk = await proc.stdout.read(4096)
                if not chunk:
                    break
                total_read += len(chunk)
                remaining = MAX_CMD_STDOUT_BYTES - len(buf)
                if remaining > 0:
                    buf.extend(chunk[:remaining])
                if len(chunk) > remaining:
                    truncated = True
                if total_read > MAX_CMD_DRAIN_BYTES:
                    flood_killed = True
                    kill_proc_tree(proc)
                    break
            await proc.wait()

        await asyncio.wait_for(_stream_bounded(), timeout=timeout_s)
        text = buf.decode("utf-8", errors="replace")
        if len(text) > MAX_CMD_OUTPUT_CHARS:
            text = text[:MAX_CMD_OUTPUT_CHARS]
            truncated = True
        if flood_killed:
            text += "\n... (output truncated; process terminated after exceeding 4 MB output limit)"
        elif truncated:
            text += "\n... (output truncated)"
        code = proc.returncode if proc.returncode is not None else -1
        if (
            sandbox_label == "bwrap"
            and not allow_net
            and (
                "network is unreachable" in text.lower()
                or "temporary failure in name resolution" in text.lower()
            )
        ):
            text += (
                "\n[sandbox note: run_command runs inside bwrap with --unshare-net "
                "and $HOME masked; outbound network access is disabled]"
            )
        return ToolExecResponse(
            ok=(code == 0 and not flood_killed),
            output=text or "(no output)",
            exit_code=code,
            sandbox=sandbox_label,
        )
    except TimeoutError:
        if proc is not None:
            kill_proc_tree(proc)
            with contextlib.suppress(TimeoutError, OSError):
                await asyncio.wait_for(proc.wait(), timeout=1.0)
        return ToolExecResponse(
            ok=False,
            output=f"Command timed out after {timeout_s:g}s",
            exit_code=124,
            sandbox=sandbox_label,
        )
    except OSError as exc:
        return ToolExecResponse(ok=False, output=str(exc), exit_code=1, sandbox=sandbox_label)
