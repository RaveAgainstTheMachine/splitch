"""
Workspace-confined File Tree, File Reader, and Safe Local Git Operations for `splitch-agent`.

Security invariants:
  - All paths are resolved and confined inside `WORKSPACE_ROOT` via `resolve_workspace_path()`.
  - All git commands execute via `run_hidden(["git", ...], shell=False)` with explicit `--` separators.
  - No `git push`, `git reset --hard`, `git clean -fd`, or branch switching is exposed.
"""

from __future__ import annotations

import contextlib
import os
import re
import subprocess
import time
from pathlib import Path

from fastapi import HTTPException

from backend.agent.tools import IGNORED_DIRS, resolve_workspace_path
from backend.shared.models import (
    GitActionResponse,
    GitCheckpointCreateResponse,
    GitCheckpointRestoreRequest,
    GitCheckpointRestoreResponse,
    GitCommitDetailResponse,
    GitDiffResponse,
    GitFileChange,
    GitGraphCommit,
    GitGraphRef,
    GitGraphResponse,
    GitStatusResponse,
    WorkspaceFileContent,
    WorkspaceFileSearchResponse,
    WorkspaceTreeEntry,
    WorkspaceTreeListing,
    WorktreeActionResponse,
    WorktreeDiffResponse,
    WorktreeFileDelta,
)
from backend.shared.subproc import run_hidden

MAX_FILE_READ_BYTES = 256 * 1024  # 256 KB cap
MAX_DIFF_BYTES = 200 * 1024  # 200 KB cap

_EXT_LANG: dict[str, str] = {
    ".py": "python",
    ".ts": "typescript",
    ".tsx": "tsx",
    ".js": "javascript",
    ".jsx": "jsx",
    ".json": "json",
    ".md": "markdown",
    ".css": "css",
    ".html": "html",
    ".sh": "bash",
    ".bash": "bash",
    ".zsh": "bash",
    ".yml": "yaml",
    ".yaml": "yaml",
    ".toml": "toml",
    ".rs": "rust",
    ".go": "go",
    ".sql": "sql",
    ".c": "c",
    ".h": "c",
    ".cpp": "cpp",
    ".hpp": "cpp",
    ".java": "java",
    ".rb": "ruby",
    ".xml": "xml",
}


def _run_git(ws_root: Path, args: list[str], timeout: float = 15.0) -> tuple[int, str, str]:
    git_env = dict(os.environ)
    if os.name != "nt":
        git_env["GIT_CONFIG_GLOBAL"] = os.devnull
        git_env["GIT_CONFIG_NOSYSTEM"] = "1"
    git_env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        proc = run_hidden(
            [
                "git",
                "-c",
                "core.fsmonitor=false",
                "-c",
                f"core.hooksPath={os.devnull}",
                *args,
            ],
            cwd=str(ws_root),
            env=git_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, "", str(exc)


def _infer_language(path: Path) -> str:
    name_lo = path.name.lower()
    if name_lo == "dockerfile":
        return "dockerfile"
    if name_lo == "makefile":
        return "makefile"
    return _EXT_LANG.get(path.suffix.lower(), "text")


def list_workspace_tree(
    workspace_root: str, subpath: str = "", dir_path: str = ""
) -> WorkspaceTreeListing:
    base_root = Path(workspace_root).resolve()
    ws_root, target = resolve_workspace_path(workspace_root, subpath, dir_path or ".")
    if not target.exists() or not target.is_dir():
        raise HTTPException(status_code=404, detail=f"Directory not found: {dir_path or '.'}")

    rel_sub = "" if ws_root == base_root else str(ws_root.relative_to(base_root))
    rel_dir = "" if target == ws_root else str(target.relative_to(ws_root))

    items: list[WorkspaceTreeEntry] = []
    children = sorted(
        target.iterdir(),
        key=lambda p: (not p.is_dir(), p.name.lower()),
    )
    for child in children:
        if child.name in IGNORED_DIRS:
            continue
        with contextlib.suppress(OSError):
            is_d = child.is_dir()
            rel_p = str(child.relative_to(ws_root)).replace("\\", "/")
            sz = 0 if is_d else child.stat().st_size
            items.append(
                WorkspaceTreeEntry(
                    name=child.name,
                    path=rel_p,
                    is_dir=is_d,
                    size_bytes=sz,
                )
            )
            if len(items) >= 300:
                break

    return WorkspaceTreeListing(
        root=str(base_root),
        subpath=rel_sub,
        dir_path=rel_dir,
        entries=items,
    )


def read_workspace_file(
    workspace_root: str, subpath: str, rel_path: str
) -> WorkspaceFileContent:
    if not rel_path.strip():
        raise HTTPException(status_code=400, detail="File path is required")
    ws_root, target = resolve_workspace_path(workspace_root, subpath, rel_path)
    if not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail=f"File not found: {rel_path}")

    size_bytes = target.stat().st_size
    with target.open("rb") as f:
        raw = f.read(MAX_FILE_READ_BYTES + 1)

    truncated = len(raw) > MAX_FILE_READ_BYTES
    if truncated:
        raw = raw[:MAX_FILE_READ_BYTES]

    if b"\x00" in raw:
        return WorkspaceFileContent(
            path=str(target.relative_to(ws_root)).replace("\\", "/"),
            content="",
            language="binary",
            size_bytes=size_bytes,
            truncated=False,
            is_binary=True,
        )

    return WorkspaceFileContent(
        path=str(target.relative_to(ws_root)).replace("\\", "/"),
        content=raw.decode("utf-8", errors="replace"),
        language=_infer_language(target),
        size_bytes=size_bytes,
        truncated=truncated,
        is_binary=False,
    )


def get_git_status(workspace_root: str, subpath: str = "") -> GitStatusResponse:
    ws_root, _ = resolve_workspace_path(workspace_root, subpath, ".")
    rc_top, _, _ = _run_git(ws_root, ["rev-parse", "--is-inside-work-tree"])
    if rc_top != 0:
        return GitStatusResponse(is_git_repo=False)

    rc, out, err = _run_git(ws_root, ["status", "--porcelain=v1", "-b", "-uall"])
    if rc != 0:
        return GitStatusResponse(is_git_repo=True, error=err.strip() or "git status failed")

    branch = ""
    ahead = 0
    behind = 0
    changes: list[GitFileChange] = []

    for line in out.splitlines():
        if line.startswith("## "):
            header = line[3:].strip()
            if "..." in header:
                branch_part, rest = header.split("...", 1)
                branch = branch_part.strip()
                if "[ahead " in rest:
                    with contextlib.suppress(ValueError):
                        ahead = int(rest.split("[ahead ", 1)[1].split("]", 1)[0].split(",", 1)[0])
                if "behind " in rest:
                    with contextlib.suppress(ValueError):
                        behind = int(rest.split("behind ", 1)[1].split("]", 1)[0])
            else:
                branch = header.split(" ", 1)[0]
            continue

        if len(line) < 4:
            continue
        idx_st = line[0]
        wt_st = line[1]
        raw_path = line[3:]
        if " -> " in raw_path:
            raw_path = raw_path.split(" -> ", 1)[1]
        rel_p = raw_path.strip().strip('"')
        untracked = idx_st == "?" and wt_st == "?"
        staged = idx_st not in (" ", "?")
        changes.append(
            GitFileChange(
                path=rel_p,
                index_status=idx_st,
                worktree_status=wt_st,
                staged=staged,
                untracked=untracked,
            )
        )

    return GitStatusResponse(
        is_git_repo=True,
        branch=branch,
        ahead=ahead,
        behind=behind,
        changes=changes,
    )


def get_git_diff(
    workspace_root: str, subpath: str, rel_path: str, staged: bool = False
) -> GitDiffResponse:
    if not rel_path.strip():
        raise HTTPException(status_code=400, detail="File path is required")
    ws_root, target = resolve_workspace_path(workspace_root, subpath, rel_path)
    clean_rel = str(target.relative_to(ws_root)).replace("\\", "/")

    args = ["diff", "--no-color"]
    if staged:
        args.append("--cached")
    args.extend(["--", clean_rel])
    rc, out, err = _run_git(ws_root, args)
    if rc != 0:
        raise HTTPException(status_code=400, detail=err.strip() or "git diff failed")

    if not out and not staged and target.is_file():
        # Untracked file preview as unified diff additions
        rc_ls, ls_out, _ = _run_git(ws_root, ["ls-files", "--others", "--exclude-standard", "--", clean_rel])
        if rc_ls == 0 and ls_out.strip():
            file_data = read_workspace_file(workspace_root, subpath, clean_rel)
            if file_data.is_binary:
                out = f"--- /dev/null\n+++ b/{clean_rel}\n@@ -0,0 +1 @@\n+[Binary file ({file_data.size_bytes} bytes)]"
            else:
                lines = file_data.content.splitlines()
                body = "\n".join(f"+{ln}" for ln in lines)
                out = f"--- /dev/null\n+++ b/{clean_rel}\n@@ -0,0 +1,{len(lines)} @@\n{body}"

    raw_b = out.encode("utf-8", errors="replace")
    truncated = len(raw_b) > MAX_DIFF_BYTES
    if truncated:
        out = raw_b[:MAX_DIFF_BYTES].decode("utf-8", errors="replace")

    return GitDiffResponse(path=clean_rel, staged=staged, diff=out, truncated=truncated)


def _validate_rel_paths(workspace_root: str, subpath: str, paths: list[str]) -> tuple[Path, list[str]]:
    if not paths:
        raise HTTPException(status_code=400, detail="At least one path is required")
    ws_root, _ = resolve_workspace_path(workspace_root, subpath, ".")
    clean: list[str] = []
    for p in paths:
        if not p.strip():
            continue
        _, target = resolve_workspace_path(workspace_root, subpath, p)
        clean.append(str(target.relative_to(ws_root)).replace("\\", "/"))
    if not clean:
        raise HTTPException(status_code=400, detail="No valid paths provided")
    return ws_root, clean


def git_stage_paths(workspace_root: str, subpath: str, paths: list[str]) -> GitActionResponse:
    ws_root, clean = _validate_rel_paths(workspace_root, subpath, paths)
    rc, out, err = _run_git(ws_root, ["add", "--", *clean])
    return GitActionResponse(ok=(rc == 0), output=out.strip(), error=(err.strip() if rc != 0 else None))


def git_unstage_paths(workspace_root: str, subpath: str, paths: list[str]) -> GitActionResponse:
    ws_root, clean = _validate_rel_paths(workspace_root, subpath, paths)
    rc, out, err = _run_git(ws_root, ["restore", "--staged", "--", *clean])
    if rc != 0:
        rc, out, err = _run_git(ws_root, ["reset", "HEAD", "--", *clean])
    return GitActionResponse(ok=(rc == 0), output=out.strip(), error=(err.strip() if rc != 0 else None))


def git_discard_paths(workspace_root: str, subpath: str, paths: list[str]) -> GitActionResponse:
    ws_root, clean = _validate_rel_paths(workspace_root, subpath, paths)
    for rel in clean:
        target = (ws_root / rel).resolve()
        rc_ls, ls_out, _ = _run_git(ws_root, ["ls-files", "--others", "--exclude-standard", "--", rel])
        if rc_ls == 0 and ls_out.strip() and target.is_file():
            target.unlink()
            continue
        rc, _, err = _run_git(ws_root, ["checkout", "--", rel])
        if rc != 0:
            return GitActionResponse(ok=False, error=err.strip() or f"Failed to discard {rel}")
    return GitActionResponse(ok=True, output=f"Discarded {len(clean)} path(s)")


def git_commit(workspace_root: str, subpath: str, message: str) -> GitActionResponse:
    msg = message.strip()
    if not msg:
        raise HTTPException(status_code=400, detail="Commit message cannot be empty")
    ws_root, _ = resolve_workspace_path(workspace_root, subpath, ".")
    rc, out, err = _run_git(ws_root, ["commit", "-m", msg], timeout=15.0)
    if rc != 0:
        return GitActionResponse(ok=False, output=out.strip(), error=err.strip() or "git commit failed")
    _, sha, _ = _run_git(ws_root, ["rev-parse", "--short", "HEAD"])
    return GitActionResponse(ok=True, output=out.strip(), commit_sha=sha.strip())


_WORKTREE_AGENT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")


def _validate_worktree_agent_id(agent_id: str) -> str:
    clean = (agent_id or "").strip()
    if not _WORKTREE_AGENT_ID_RE.fullmatch(clean):
        raise HTTPException(status_code=400, detail=f"Invalid agent_id for worktree: {agent_id!r}")
    return clean


def _worktree_paths(
    workspace_root: str, subpath: str, agent_id: str
) -> tuple[Path, Path, str, str]:
    base_root = Path(workspace_root).resolve()
    ws_root, _ = resolve_workspace_path(workspace_root, subpath, ".")
    clean_id = _validate_worktree_agent_id(agent_id)
    rc, top_out, err = _run_git(ws_root, ["rev-parse", "--show-toplevel"])
    if rc != 0 or not top_out.strip():
        raise HTTPException(status_code=400, detail=err.strip() or "Workspace is not a git repository")
    wt_root = (ws_root / ".splitch-worktrees" / clean_id).resolve()
    if not wt_root.is_relative_to(base_root):
        raise HTTPException(status_code=403, detail="Worktree path escapes workspace root")
    wt_subpath = str(wt_root.relative_to(base_root)).replace("\\", "/")
    return ws_root, wt_root, wt_subpath, clean_id


def _find_worktree_branch(ws_root: Path, wt_root: Path, agent_id: str) -> str:
    rc, wt_list, _ = _run_git(ws_root, ["worktree", "list", "--porcelain"])
    if rc == 0:
        cur_path = ""
        for line in wt_list.splitlines():
            if line.startswith("worktree "):
                cur_path = line[9:].strip()
            elif line.startswith("branch refs/heads/") and Path(cur_path).resolve() == wt_root:
                return line[len("branch refs/heads/") :].strip()
    rc_b, b_out, _ = _run_git(ws_root, ["branch", "--list", f"splitch/swarm-*-{agent_id}"])
    if rc_b == 0 and b_out.strip():
        return b_out.splitlines()[0].lstrip("* ").strip()
    return f"splitch/swarm-run-{agent_id}"


def create_git_worktree(
    workspace_root: str, subpath: str, agent_id: str, run_id: str = ""
) -> WorktreeActionResponse:
    ws_root, wt_root, wt_subpath, clean_id = _worktree_paths(workspace_root, subpath, agent_id)
    run_tag = re.sub(r"[^A-Za-z0-9_-]", "", (run_id or "run")[:8]) or "run"
    branch = f"splitch/swarm-{run_tag}-{clean_id}"

    # Ensure .splitch-worktrees is excluded from main repo status
    exclude_file = ws_root / ".git" / "info" / "exclude"
    if exclude_file.parent.is_dir():
        existing_exc = exclude_file.read_text(encoding="utf-8", errors="replace") if exclude_file.exists() else ""
        if ".splitch-worktrees" not in existing_exc:
            with contextlib.suppress(OSError):
                exclude_file.write_text(
                    existing_exc.rstrip("\n") + ("\n" if existing_exc.strip() else "") + ".splitch-worktrees/\n",
                    encoding="utf-8",
                )

    if wt_root.exists():
        cur_branch = _find_worktree_branch(ws_root, wt_root, clean_id)
        return WorktreeActionResponse(
            ok=True,
            agent_id=clean_id,
            worktree_subpath=wt_subpath,
            branch=cur_branch,
            detail="Worktree already exists",
        )

    wt_root.parent.mkdir(parents=True, exist_ok=True)
    _run_git(ws_root, ["branch", "-D", branch])
    rc, out, err = _run_git(
        ws_root, ["worktree", "add", "-b", branch, str(wt_root), "HEAD"], timeout=15.0
    )
    if rc != 0:
        return WorktreeActionResponse(
            ok=False,
            agent_id=clean_id,
            worktree_subpath=wt_subpath,
            branch=branch,
            detail=err.strip() or out.strip() or "git worktree add failed",
        )
    return WorktreeActionResponse(
        ok=True,
        agent_id=clean_id,
        worktree_subpath=wt_subpath,
        branch=branch,
        detail="Created worktree",
    )


def get_worktree_diff(
    workspace_root: str, subpath: str, agent_id: str
) -> WorktreeDiffResponse:
    ws_root, wt_root, wt_subpath, clean_id = _worktree_paths(workspace_root, subpath, agent_id)
    if not wt_root.is_dir():
        raise HTTPException(status_code=404, detail=f"Worktree not found for agent '{clean_id}'")
    branch = _find_worktree_branch(ws_root, wt_root, clean_id)

    files_map: dict[str, WorktreeFileDelta] = {}
    diff_parts: list[str] = []

    # 1. Committed delta vs main HEAD (if worker committed on its branch)
    rc_mb, mb_out, _ = _run_git(ws_root, ["merge-base", "HEAD", branch])
    base_ref = mb_out.strip() if rc_mb == 0 and mb_out.strip() else "HEAD"
    if rc_mb == 0:
        rc_ns, ns_out, _ = _run_git(ws_root, ["diff", "--numstat", f"{base_ref}..{branch}"])
        if rc_ns == 0:
            for line in ns_out.splitlines():
                parts = line.split("\t", 2)
                if len(parts) == 3:
                    add_n = int(parts[0]) if parts[0].isdigit() else 0
                    del_n = int(parts[1]) if parts[1].isdigit() else 0
                    files_map[parts[2]] = WorktreeFileDelta(
                        path=parts[2], status="M", additions=add_n, deletions=del_n
                    )
        rc_df, df_out, _ = _run_git(ws_root, ["diff", f"{base_ref}..{branch}"])
        if rc_df == 0 and df_out.strip():
            diff_parts.append(df_out.strip())

    # 2. Uncommitted tracked changes inside worktree
    rc_uns, uns_out, _ = _run_git(wt_root, ["diff", "--numstat", "HEAD"])
    if rc_uns == 0:
        for line in uns_out.splitlines():
            parts = line.split("\t", 2)
            if len(parts) == 3:
                add_n = int(parts[0]) if parts[0].isdigit() else 0
                del_n = int(parts[1]) if parts[1].isdigit() else 0
                prev = files_map.get(parts[2])
                files_map[parts[2]] = WorktreeFileDelta(
                    path=parts[2],
                    status="M",
                    additions=(prev.additions if prev else 0) + add_n,
                    deletions=(prev.deletions if prev else 0) + del_n,
                )
    rc_ud, ud_out, _ = _run_git(wt_root, ["diff", "HEAD"])
    if rc_ud == 0 and ud_out.strip():
        diff_parts.append(ud_out.strip())

    # 3. Untracked new files inside worktree
    rc_st, st_out, _ = _run_git(wt_root, ["status", "--porcelain"])
    if rc_st == 0:
        for line in st_out.splitlines():
            if line.startswith("?? "):
                rel = line[3:].strip()
                f_path = (wt_root / rel).resolve()
                add_n = 0
                if f_path.is_file() and f_path.is_relative_to(wt_root):
                    try:
                        txt = f_path.read_text(encoding="utf-8", errors="replace")
                        lines = txt.splitlines()
                        add_n = len(lines)
                        preview = "\n".join(f"+{ln}" for ln in lines[:120])
                        diff_parts.append(f"--- /dev/null\n+++ b/{rel}\n@@ -0,0 +1,{add_n} @@\n{preview}")
                    except OSError:
                        pass
                files_map[rel] = WorktreeFileDelta(
                    path=rel, status="A", additions=add_n, deletions=0
                )

    combined_diff = "\n".join(diff_parts)[:MAX_DIFF_BYTES]
    return WorktreeDiffResponse(
        ok=True,
        agent_id=clean_id,
        worktree_subpath=wt_subpath,
        branch=branch,
        files=sorted(files_map.values(), key=lambda f: f.path),
        diff=combined_diff,
    )


def merge_git_worktree(
    workspace_root: str, subpath: str, agent_id: str, strategy: str = "squash"
) -> WorktreeActionResponse:
    ws_root, wt_root, wt_subpath, clean_id = _worktree_paths(workspace_root, subpath, agent_id)
    if not wt_root.is_dir():
        raise HTTPException(status_code=404, detail=f"Worktree not found for agent '{clean_id}'")
    branch = _find_worktree_branch(ws_root, wt_root, clean_id)

    # Auto-commit any dirty changes inside the isolated worktree branch before merging
    rc_st, st_out, _ = _run_git(wt_root, ["status", "--porcelain"])
    if rc_st == 0 and st_out.strip():
        _run_git(wt_root, ["add", "-A"])
        rc_ci, _, ci_err = _run_git(
            wt_root,
            [
                "-c",
                "user.name=Splitch",
                "-c",
                "user.email=splitch@local",
                "commit",
                "-m",
                f"splitch swarm worker {clean_id}",
            ],
            timeout=15.0,
        )
        if rc_ci != 0:
            return WorktreeActionResponse(
                ok=False,
                agent_id=clean_id,
                worktree_subpath=wt_subpath,
                branch=branch,
                detail=ci_err.strip() or "Failed to stage worktree commit",
            )

    merge_args = ["merge", "--ff-only", branch] if strategy == "ff" else ["merge", "--squash", branch]
    rc_m, out_m, err_m = _run_git(ws_root, merge_args, timeout=15.0)
    if rc_m != 0:
        _, conf_out, _ = _run_git(ws_root, ["diff", "--name-only", "--diff-filter=U"])
        conflicts = [c.strip() for c in conf_out.splitlines() if c.strip()]
        _run_git(ws_root, ["merge", "--abort"])
        _run_git(ws_root, ["reset", "--merge"])
        return WorktreeActionResponse(
            ok=False,
            agent_id=clean_id,
            worktree_subpath=wt_subpath,
            branch=branch,
            conflicts=conflicts,
            detail=err_m.strip() or out_m.strip() or "Merge conflict detected",
        )

    return WorktreeActionResponse(
        ok=True,
        agent_id=clean_id,
        worktree_subpath=wt_subpath,
        branch=branch,
        detail=out_m.strip() or f"Merged {branch} ({strategy})",
    )


def remove_git_worktree(
    workspace_root: str, subpath: str, agent_id: str
) -> WorktreeActionResponse:
    ws_root, wt_root, wt_subpath, clean_id = _worktree_paths(workspace_root, subpath, agent_id)
    branch = _find_worktree_branch(ws_root, wt_root, clean_id)
    if wt_root.exists():
        rc, _, err = _run_git(ws_root, ["worktree", "remove", "--force", str(wt_root)], timeout=15.0)
        if rc != 0:
            return WorktreeActionResponse(
                ok=False,
                agent_id=clean_id,
                worktree_subpath=wt_subpath,
                branch=branch,
                detail=err.strip() or "Failed to remove worktree",
            )
    _run_git(ws_root, ["worktree", "prune"])
    _run_git(ws_root, ["branch", "-D", branch])
    return WorktreeActionResponse(
        ok=True,
        agent_id=clean_id,
        worktree_subpath=wt_subpath,
        branch=branch,
        detail="Removed worktree",
    )


def search_workspace_files(
    workspace_root: str, subpath: str = "", query: str = "", limit: int = 30
) -> WorkspaceFileSearchResponse:
    ws_root, target = resolve_workspace_path(workspace_root, subpath, ".")
    if not target.exists() or not target.is_dir():
        raise HTTPException(status_code=404, detail="Workspace directory not found")

    safe_limit = max(1, min(limit, 100))
    needle = query.strip().lower()
    matches: list[str] = []
    scanned = 0
    max_scan = 5000
    truncated = False

    for cur_dir, dirnames, filenames in os.walk(ws_root, followlinks=False):
        dirnames[:] = sorted(
            d for d in dirnames if d not in IGNORED_DIRS and not d.startswith(".git")
        )
        cur_path = Path(cur_dir)
        for fname in sorted(filenames):
            scanned += 1
            if scanned > max_scan:
                truncated = True
                break
            rel = str((cur_path / fname).relative_to(ws_root)).replace("\\", "/")
            if not needle or needle in rel.lower():
                matches.append(rel)
                if len(matches) >= safe_limit:
                    truncated = True
                    break
        if truncated:
            break

    return WorkspaceFileSearchResponse(
        subpath=subpath,
        query=query,
        files=matches,
        truncated=truncated,
    )


def _parse_git_refs(raw_refs: str) -> list[GitGraphRef]:
    refs: list[GitGraphRef] = []
    for part in raw_refs.split(","):
        token = part.strip()
        if not token:
            continue
        if token.startswith("HEAD -> "):
            target = token[len("HEAD -> ") :].strip()
            short = target.removeprefix("refs/heads/")
            refs.append(GitGraphRef(name=short, kind="head"))
            continue
        if token == "HEAD":
            refs.append(GitGraphRef(name="HEAD", kind="head"))
            continue
        if token.startswith("tag: "):
            tag_name = token[len("tag: ") :].strip().removeprefix("refs/tags/")
            refs.append(GitGraphRef(name=tag_name, kind="tag"))
            continue
        if token.startswith("refs/remotes/"):
            rem_full = token.removeprefix("refs/remotes/")
            if rem_full.endswith("/HEAD"):
                continue
            remote = rem_full.split("/", 1)[0] if "/" in rem_full else ""
            refs.append(GitGraphRef(name=rem_full, kind="remote", remote=remote))
            continue
        if token.startswith("refs/heads/"):
            refs.append(GitGraphRef(name=token.removeprefix("refs/heads/"), kind="branch"))
            continue
        refs.append(GitGraphRef(name=token, kind="branch"))
    return refs


def get_git_graph(
    workspace_root: str, subpath: str = "", limit: int = 40
) -> GitGraphResponse:
    ws_root, _ = resolve_workspace_path(workspace_root, subpath, ".")
    rc_top, top_out, _ = _run_git(ws_root, ["rev-parse", "--is-inside-work-tree"])
    if rc_top != 0 or top_out.strip() != "true":
        return GitGraphResponse(is_git_repo=False)

    _, branch_out, _ = _run_git(ws_root, ["rev-parse", "--abbrev-ref", "HEAD"])
    branch = branch_out.strip() or "HEAD"
    safe_limit = max(1, min(limit, 150))

    fmt = "%H%x1f%h%x1f%P%x1f%D%x1f%an%x1f%ar%x1f%s"
    rc_log, log_out, log_err = _run_git(
        ws_root,
        ["log", "--all", "--topo-order", "--decorate=full", f"--format={fmt}", "-n", str(safe_limit + 1)],
        timeout=10.0,
    )
    if rc_log != 0:
        err_lo = log_err.lower()
        if "does not have any commits yet" in err_lo or "unknown revision" in err_lo:
            return GitGraphResponse(is_git_repo=True, branch=branch, commits=[], has_more=False)
        return GitGraphResponse(
            is_git_repo=True, branch=branch, commits=[], error=log_err.strip() or "git log failed"
        )

    commits: list[GitGraphCommit] = []
    lines = [ln for ln in log_out.splitlines() if ln.strip()]
    has_more = len(lines) > safe_limit
    for ln in lines[:safe_limit]:
        parts = ln.split("\x1f", 6)
        if len(parts) < 7:
            continue
        full_h, short_h, parents_raw, refs_raw, author, rel_time, subject = parts
        commits.append(
            GitGraphCommit(
                hash=full_h.strip(),
                short_hash=short_h.strip(),
                parents=[p for p in parents_raw.strip().split() if p],
                subject=subject.strip(),
                author=author.strip(),
                relative_time=rel_time.strip(),
                refs=_parse_git_refs(refs_raw),
            )
        )
    return GitGraphResponse(
        is_git_repo=True,
        branch=branch,
        commits=commits,
        has_more=has_more,
    )


def get_git_commit_detail(
    workspace_root: str, subpath: str = "", commit_hash: str = ""
) -> GitCommitDetailResponse:
    ws_root, _ = resolve_workspace_path(workspace_root, subpath, ".")
    clean_hash = commit_hash.strip()
    if not re.fullmatch(r"[0-9a-fA-F]{4,40}", clean_hash):
        raise HTTPException(status_code=400, detail="Invalid commit hash")

    rc_meta, meta_out, meta_err = _run_git(
        ws_root,
        ["show", "--no-patch", "--format=%H%x1f%h%x1f%an%x1f%ar%x1f%s", clean_hash],
    )
    if rc_meta != 0:
        raise HTTPException(status_code=404, detail=meta_err.strip() or "Commit not found")
    parts = meta_out.strip().split("\x1f", 4)
    full_h = parts[0] if len(parts) > 0 else clean_hash
    short_h = parts[1] if len(parts) > 1 else clean_hash[:7]
    author = parts[2] if len(parts) > 2 else ""
    rel_time = parts[3] if len(parts) > 3 else ""
    subject = parts[4] if len(parts) > 4 else ""

    _, files_out, _ = _run_git(
        ws_root, ["diff-tree", "--no-commit-id", "--name-only", "-r", "--root", full_h]
    )
    files = [f.strip() for f in files_out.splitlines() if f.strip()]

    _, patch_out, _ = _run_git(
        ws_root, ["show", "--no-color", "--format=", "--patch", full_h], timeout=10.0
    )
    max_patch = 32 * 1024
    truncated = len(patch_out.encode("utf-8", errors="replace")) > max_patch
    diff_text = patch_out[:max_patch] if truncated else patch_out

    return GitCommitDetailResponse(
        hash=full_h,
        short_hash=short_h,
        subject=subject,
        author=author,
        relative_time=rel_time,
        files=files,
        diff=diff_text,
        truncated=truncated,
    )


def run_git_sync(
    workspace_root: str, subpath: str = "", action: str = "fetch"
) -> GitActionResponse:
    ws_root, _ = resolve_workspace_path(workspace_root, subpath, ".")
    if action == "fetch":
        args = ["fetch", "--prune"]
    elif action == "pull":
        args = ["pull", "--ff-only"]
    elif action == "push":
        args = ["push"]
    else:
        raise HTTPException(status_code=400, detail=f"Unsupported git sync action: {action}")

    rc, out, err = _run_git(ws_root, args, timeout=20.0)
    combined = "\n".join(x for x in (out.strip(), err.strip()) if x)
    if rc != 0:
        return GitActionResponse(ok=False, output=combined, error=err.strip() or out.strip() or f"git {action} failed")
    return GitActionResponse(ok=True, output=combined or f"git {action} completed")


def _validate_checkpoint_rel_path(workspace_root: str, subpath: str, rel_path: str) -> tuple[Path, Path, str]:
    clean = (rel_path or "").replace("\\", "/").strip()
    if not clean or clean.startswith("/") or clean == ".":
        raise HTTPException(status_code=403, detail=f"Invalid checkpoint file path: {rel_path}")
    ws_root, target = resolve_workspace_path(workspace_root, subpath, clean)
    try:
        rel_parts = target.resolve().relative_to(ws_root.resolve()).parts
    except ValueError as exc:
        raise HTTPException(status_code=403, detail=f"Path traversal blocked: {rel_path}") from exc
    if any(p.lower() == ".git" for p in rel_parts):
        raise HTTPException(status_code=403, detail=f"Refusing to touch protected .git path: {rel_path}")
    return ws_root, target, "/".join(rel_parts)


def create_git_checkpoint(workspace_root: str, subpath: str = "") -> GitCheckpointCreateResponse:
    """Create an ephemeral `git stash create` checkpoint without altering working tree or stash list."""
    ws_root, _ = resolve_workspace_path(workspace_root, subpath, ".")
    rc_top, top_out, _ = _run_git(ws_root, ["rev-parse", "--is-inside-work-tree"])
    if rc_top != 0 or top_out.strip() != "true":
        return GitCheckpointCreateResponse(
            ok=True,
            is_git_repo=False,
            message="Not a git repository",
        )
    rc_head, head_out, head_err = _run_git(ws_root, ["rev-parse", "HEAD"])
    if rc_head != 0:
        return GitCheckpointCreateResponse(
            ok=False,
            is_git_repo=True,
            message=head_err.strip() or "Could not resolve HEAD",
        )
    head_sha = head_out.strip()
    rc_untr, untr_out, _ = _run_git(ws_root, ["ls-files", "--others", "--exclude-standard"])
    existing_untracked = (
        [ln.strip().replace("\\", "/") for ln in untr_out.splitlines() if ln.strip()]
        if rc_untr == 0
        else []
    )
    rc_stash, stash_out, _ = _run_git(ws_root, ["stash", "create", "splitch-turn-checkpoint"])
    stash_sha = stash_out.strip() if rc_stash == 0 else ""
    return GitCheckpointCreateResponse(
        ok=True,
        is_git_repo=True,
        head_sha=head_sha,
        stash_sha=stash_sha,
        clean=(not bool(stash_sha)),
        existing_untracked=existing_untracked,
        created_at=time.time(),
        message="Checkpoint created" if stash_sha else "Clean tree checkpoint recorded",
    )


def restore_git_checkpoint(
    workspace_root: str, req: GitCheckpointRestoreRequest
) -> GitCheckpointRestoreResponse:
    """Safely restore only `req.touched_files` to a prior checkpoint (no `reset --hard` or `clean -fd`)."""
    ws_root, _ = resolve_workspace_path(workspace_root, req.subpath, ".")
    validated: list[tuple[Path, str]] = []
    for raw_p in req.touched_files:
        _root, target, rel_norm = _validate_checkpoint_rel_path(workspace_root, req.subpath, raw_p)
        validated.append((target, rel_norm))

    rc_top, top_out, _ = _run_git(ws_root, ["rev-parse", "--is-inside-work-tree"])
    if rc_top != 0 or top_out.strip() != "true":
        raise HTTPException(status_code=400, detail="Not a git repository")

    rc_head, cur_head_out, _ = _run_git(ws_root, ["rev-parse", "HEAD"])
    cur_head = cur_head_out.strip() if rc_head == 0 else ""
    if req.head_sha and cur_head and cur_head != req.head_sha and not req.force:
        raise HTTPException(
            status_code=409,
            detail=(
                f"HEAD moved since checkpoint ({req.head_sha[:8]} -> {cur_head[:8]}). "
                "Pass force=true to restore touched files anyway."
            ),
        )

    # Safety backup before mutating any file on disk
    rc_bak, bak_out, _ = _run_git(ws_root, ["stash", "create", "splitch-undo-backup"])
    backup_stash_sha = bak_out.strip() if rc_bak == 0 else ""

    base_ref = (req.stash_sha or req.head_sha).strip()
    if not base_ref or not re.fullmatch(r"[0-9a-fA-F]{7,40}", base_ref):
        raise HTTPException(status_code=400, detail="Invalid checkpoint ref")

    pre_untracked = {p.replace("\\", "/").strip() for p in req.existing_untracked if p.strip()}
    restored_files: list[str] = []
    removed_files: list[str] = []

    for target, rel_norm in validated:
        # Check whether the path existed in the checkpoint tree
        rc_ex, _, _ = _run_git(ws_root, ["cat-file", "-e", f"{base_ref}:{rel_norm}"])
        if rc_ex == 0:
            rc_co, _, co_err = _run_git(ws_root, ["checkout", base_ref, "--", rel_norm])
            if rc_co != 0:
                raise HTTPException(
                    status_code=500,
                    detail=f"Failed to restore {rel_norm}: {co_err.strip()}",
                )
            restored_files.append(rel_norm)
        elif rel_norm not in pre_untracked and target.is_file():
            target.unlink(missing_ok=True)
            removed_files.append(rel_norm)

    return GitCheckpointRestoreResponse(
        ok=True,
        restored_files=restored_files,
        removed_files=removed_files,
        backup_stash_sha=backup_stash_sha,
        message=f"Restored {len(restored_files)} file(s), removed {len(removed_files)} new file(s).",
    )
