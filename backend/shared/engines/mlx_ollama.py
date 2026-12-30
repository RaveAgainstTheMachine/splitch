"""Apple Silicon MLX (`mlx-lm`) and Ollama engine installation/update helpers."""

from __future__ import annotations

import shutil
import stat
import sys
import time
from pathlib import Path
from typing import Literal

import httpx

from backend.shared.engines.common import (
    _managed_mlx_dir,
    _norm_arch,
    _norm_os,
    _run_cmd,
    read_mlx_engine_meta,
    write_mlx_engine_meta,
)
from backend.shared.engines.models import MLX_LM_PYPI_API, EngineActionResult
from backend.shared.progress import TerminalProgress, null_step


def fetch_latest_mlx_version() -> str:
    """Fetch the latest `mlx-lm` release version from PyPI."""
    with httpx.Client(timeout=15.0, follow_redirects=True) as client:
        r = client.get(MLX_LM_PYPI_API, headers={"Accept": "application/json"})
        r.raise_for_status()
        data = r.json()
    info = data.get("info") if isinstance(data, dict) else {}
    return str(info.get("version") or "").strip()


def _write_mlx_shim(venv_py: Path, bin_dir: Path) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    server_script = Path(__file__).resolve().parents[1] / "mlx_server.py"
    shim = bin_dir / "splitch-mlx-server"
    content = (
        "#!/bin/sh\n"
        "# Managed by Splitch — runs Apple Silicon MLX OpenAI server in isolated venv\n"
        f'exec "{venv_py}" "{server_script}" "$@"\n'
    )
    shim.write_text(content, encoding="utf-8")
    shim.chmod(shim.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return shim


def _install_or_update_mlx(
    *,
    version: str = "latest",
    bin_dir: Path | None = None,
    force: bool = False,
    dry_run: bool = False,
    progress: TerminalProgress | None = None,
) -> EngineActionResult:
    step_ctx = progress.step if progress is not None else null_step
    os_name = _norm_os()
    arch = _norm_arch()
    if os_name != "macos" or arch != "arm64":
        return EngineActionResult(
            ok=False,
            engine="mlx-lm",
            backend="metal",
            error=f"mlx-lm requires Apple Silicon macOS (macos/arm64); detected {os_name}/{arch}",
        )

    prev_meta = read_mlx_engine_meta()
    prev_ver = str(prev_meta.get("version") or "")
    target_ver = ""
    if version and version != "latest":
        target_ver = version.lstrip("v")
    else:
        try:
            with step_ctx("Resolving latest mlx-lm release from PyPI"):
                target_ver = fetch_latest_mlx_version()
        except (httpx.HTTPError, ValueError) as exc:
            if not prev_ver:
                return EngineActionResult(
                    ok=False,
                    engine="mlx-lm",
                    backend="metal",
                    error=f"Failed to resolve mlx-lm version from PyPI: {exc}",
                )

    venv_dir = _managed_mlx_dir() / ".venv"
    venv_py = venv_dir / "bin" / "python"
    resolved_bin_dir = bin_dir or (Path.home() / ".local" / "bin")
    pkg_spec = f"mlx-lm=={target_ver}" if target_ver else "mlx-lm"

    if prev_ver and target_ver and prev_ver == target_ver and venv_py.is_file() and not force:
        return EngineActionResult(
            ok=True,
            engine="mlx-lm",
            action="noop",
            previous_tag=prev_ver,
            current_tag=prev_ver,
            backend="metal",
            binary_path=str(venv_py),
            shim_path=str(prev_meta.get("shim_path") or ""),
            steps=[f"Managed mlx-lm is already up to date ({prev_ver})"],
        )

    if dry_run:
        steps = [
            f"Resolved mlx-lm {target_ver or 'latest'} for macos/arm64 (backend=metal)",
            f"Would create/update isolated venv at {venv_dir}",
            f"Would install {pkg_spec}",
            f"Would write shim at {resolved_bin_dir / 'splitch-mlx-server'}",
        ]
        return EngineActionResult(
            ok=True,
            engine="mlx-lm",
            action="dry-run",
            previous_tag=prev_ver,
            current_tag=target_ver or "latest",
            backend="metal",
            steps=steps,
        )

    uv_bin = shutil.which("uv")
    steps: list[str] = []
    venv_dir.parent.mkdir(parents=True, exist_ok=True)
    if not venv_py.is_file():
        create_cmd = [uv_bin, "venv", str(venv_dir)] if uv_bin else [sys.executable, "-m", "venv", str(venv_dir)]
        with step_ctx("Creating isolated mlx-lm virtual environment"):
            rc, _, err = _run_cmd(create_cmd, timeout=120.0)
        if rc != 0:
            return EngineActionResult(
                ok=False,
                engine="mlx-lm",
                backend="metal",
                previous_tag=prev_ver,
                error=f"Failed to create mlx-lm venv: {err}",
            )
        steps.append(f"Created isolated venv at {venv_dir}")

    install_cmd = (
        [uv_bin, "pip", "install", "--python", str(venv_py), "--upgrade", pkg_spec]
        if uv_bin
        else [str(venv_py), "-m", "pip", "install", "--upgrade", pkg_spec]
    )
    with step_ctx(f"Installing {pkg_spec} into isolated venv"):
        rc, _, err = _run_cmd(install_cmd, timeout=600.0)
    if rc != 0:
        return EngineActionResult(
            ok=False,
            engine="mlx-lm",
            backend="metal",
            previous_tag=prev_ver,
            error=f"Failed to install {pkg_spec}: {err}",
        )
    steps.append(f"Installed {pkg_spec}")

    rc_smoke, _, err_smoke = _run_cmd(
        [str(venv_py), "-c", "import mlx_lm; import mlx_lm.server"],
        timeout=15.0,
    )
    if rc_smoke != 0:
        rb_note = ""
        if prev_ver:
            rb_spec = f"mlx-lm=={prev_ver}"
            rb_cmd = (
                [uv_bin, "pip", "install", "--python", str(venv_py), rb_spec]
                if uv_bin
                else [str(venv_py), "-m", "pip", "install", rb_spec]
            )
            rc_rb, _, _ = _run_cmd(rb_cmd, timeout=300.0)
            if rc_rb == 0:
                rb_note = f" (rolled back to {prev_ver})"
        return EngineActionResult(
            ok=False,
            engine="mlx-lm",
            backend="metal",
            previous_tag=prev_ver,
            error=f"mlx-lm post-install smoke check failed{rb_note}: {err_smoke[:240]}",
        )

    _, installed_ver, _ = _run_cmd(
        [str(venv_py), "-c", "import importlib.metadata as m; print(m.version('mlx-lm'))"],
        timeout=10.0,
    )
    cur_ver = installed_ver.strip() or target_ver or "installed"
    shim_path = _write_mlx_shim(venv_py, resolved_bin_dir)
    steps.append(f"Wrote shim: {shim_path}")

    write_mlx_engine_meta(
        {
            "engine": "mlx-lm",
            "version": cur_ver,
            "backend": "metal",
            "venv_path": str(venv_dir),
            "binary_path": str(venv_py),
            "shim_path": str(shim_path),
            "updated_at": time.time(),
        }
    )
    return EngineActionResult(
        ok=True,
        engine="mlx-lm",
        action="update" if prev_ver else "install",
        previous_tag=prev_ver,
        current_tag=cur_ver,
        backend="metal",
        binary_path=str(venv_py),
        shim_path=str(shim_path),
        steps=steps,
    )


def _install_or_update_ollama(
    *, dry_run: bool = False, progress: TerminalProgress | None = None
) -> EngineActionResult:
    step_ctx = progress.step if progress is not None else null_step
    os_name = _norm_os()
    existing = shutil.which("ollama")
    action: Literal["install", "update", "dry-run"] = (
        "dry-run" if dry_run else ("update" if existing else "install")
    )

    if os_name == "macos":
        if shutil.which("brew"):
            cmd = ["brew", "upgrade" if existing else "install", "ollama"]
            if dry_run:
                return EngineActionResult(
                    ok=True, engine="ollama", action="dry-run", steps=[f"Would run: {' '.join(cmd)}"]
                )
            with step_ctx(f"Running {' '.join(cmd)}"):
                rc, _, err = _run_cmd(cmd, timeout=300.0)
            if rc != 0:
                return EngineActionResult(ok=False, engine="ollama", action=action, error=err)
            return EngineActionResult(
                ok=True,
                engine="ollama",
                action=action,
                binary_path=shutil.which("ollama") or "",
                steps=[f"Completed: {' '.join(cmd)}"],
            )
        return EngineActionResult(
            ok=False,
            engine="ollama",
            action=action,
            error="Install Homebrew or download Ollama from https://ollama.com/download/mac",
        )

    if os_name == "win":
        if shutil.which("winget"):
            cmd = [
                "winget",
                "upgrade" if existing else "install",
                "--id",
                "Ollama.Ollama",
                "-e",
                "--accept-source-agreements",
                "--accept-package-agreements",
            ]
            if dry_run:
                return EngineActionResult(
                    ok=True, engine="ollama", action="dry-run", steps=[f"Would run: {' '.join(cmd)}"]
                )
            with step_ctx("Installing Ollama via winget"):
                rc, _, err = _run_cmd(cmd, timeout=300.0)
            if rc != 0:
                return EngineActionResult(ok=False, engine="ollama", action=action, error=err)
            return EngineActionResult(
                ok=True,
                engine="ollama",
                action=action,
                binary_path=shutil.which("ollama") or "",
                steps=[f"Completed: {' '.join(cmd)}"],
            )
        return EngineActionResult(
            ok=False,
            engine="ollama",
            action=action,
            error="winget not found; download Ollama from https://ollama.com/download/windows",
        )

    # Linux
    if dry_run:
        return EngineActionResult(
            ok=True,
            engine="ollama",
            action="dry-run",
            steps=["Would run: curl -fsSL https://ollama.com/install.sh | sh"],
        )
    with step_ctx("Installing Ollama"):
        rc, _, err = _run_cmd(["sh", "-c", "curl -fsSL https://ollama.com/install.sh | sh"], timeout=300.0)
    if rc != 0:
        return EngineActionResult(ok=False, engine="ollama", action=action, error=err)
    return EngineActionResult(
        ok=True,
        engine="ollama",
        action=action,
        binary_path=shutil.which("ollama") or "",
        steps=["Installed/updated Ollama via official install script"],
    )
