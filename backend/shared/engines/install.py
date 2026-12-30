"""Top-level install/update orchestrator across llama.cpp, sd.cpp, mlx-lm, strata, and ollama."""

from __future__ import annotations

import tempfile
from pathlib import Path

import httpx

from backend.shared.engines.common import (
    _compare_build_tags,
    _download_file,
    _extract_asset_sha256,
    _norm_arch,
    _norm_os,
    detect_engine_hardware,
    read_engine_meta,
    read_sd_engine_meta,
)
from backend.shared.engines.llama import (
    fetch_latest_llama_release,
    install_llama_from_archives,
    select_llama_assets,
)
from backend.shared.engines.mlx_ollama import _install_or_update_mlx, _install_or_update_ollama
from backend.shared.engines.models import EngineActionResult, EngineBackend, EngineTarget
from backend.shared.engines.sd import (
    fetch_latest_sd_release,
    install_sd_from_archives,
    select_sd_assets,
)
from backend.shared.progress import TerminalProgress, null_step
from backend.shared.runtime_manifest import EngineChannel, resolve_target_engine_version


def install_or_update_engine(
    engine: EngineTarget = "llama.cpp",
    *,
    backend: EngineBackend = "auto",
    version: str = "auto",
    channel: EngineChannel | None = None,
    bin_dir: Path | None = None,
    force: bool = False,
    dry_run: bool = False,
    progress: TerminalProgress | None = None,
) -> EngineActionResult:
    step_ctx = progress.step if progress is not None else null_step
    resolved_version = resolve_target_engine_version(
        engine, channel=channel, explicit_version=version
    )
    if engine == "ollama":
        return _install_or_update_ollama(dry_run=dry_run, progress=progress)
    if engine == "mlx-lm":
        return _install_or_update_mlx(
            version=resolved_version,
            bin_dir=bin_dir,
            force=force,
            dry_run=dry_run,
            progress=progress,
        )
    if engine == "strata":
        from backend.shared.strata_manager import install_or_update_strata

        return install_or_update_strata(
            version=resolved_version,
            bin_dir=bin_dir,
            force=force,
            dry_run=dry_run,
            progress=progress,
        )
    if engine == "sd.cpp":
        os_name = _norm_os()
        arch = _norm_arch()
        rec_backend, _ = detect_engine_hardware()
        eff_backend = rec_backend if backend == "auto" else backend
        prev_meta = read_sd_engine_meta()
        prev_tag = str(prev_meta.get("tag") or "")
        prev_backend = str(prev_meta.get("backend") or "").strip().lower()
        backend_changed = bool(prev_backend and eff_backend and prev_backend != eff_backend)
        try:
            with step_ctx("Resolving stable-diffusion.cpp release"):
                tag, assets = fetch_latest_sd_release(resolved_version)
        except (httpx.HTTPError, RuntimeError, ValueError) as exc:
            return EngineActionResult(
                ok=False,
                engine="sd.cpp",
                backend=eff_backend,
                previous_tag=prev_tag,
                error=f"Failed to resolve stable-diffusion.cpp release '{resolved_version}': {exc}",
            )
        if prev_tag and not force and not backend_changed and prev_tag == tag:
            if progress:
                progress.ok(f"stable-diffusion.cpp already up to date ({prev_tag})")
            return EngineActionResult(
                ok=True,
                engine="sd.cpp",
                action="noop",
                previous_tag=prev_tag,
                current_tag=prev_tag,
                backend=eff_backend,
                binary_path=str(prev_meta.get("binary_path") or ""),
                shim_path=str(prev_meta.get("shim_path") or ""),
                steps=[f"Managed stable-diffusion.cpp is already up to date ({prev_tag})"],
            )
        main_a, rt_a = select_sd_assets(
            assets, os_name=os_name, arch=arch, backend=eff_backend
        )
        if not main_a:
            return EngineActionResult(
                ok=False,
                engine="sd.cpp",
                backend=eff_backend,
                previous_tag=prev_tag,
                error=f"No prebuilt stable-diffusion.cpp binary found for {os_name}/{arch} ({eff_backend}) in {tag}",
            )
        if dry_run:
            steps = [
                f"Resolved stable-diffusion.cpp {tag} for {os_name}/{arch} (backend={eff_backend})",
                f"Would download: {main_a['name']}",
            ]
            if rt_a:
                steps.append(f"Would download CUDA runtime: {rt_a['name']}")
            return EngineActionResult(
                ok=True,
                engine="sd.cpp",
                action="dry-run",
                previous_tag=prev_tag,
                current_tag=tag,
                backend=eff_backend,
                steps=steps,
            )
        with tempfile.TemporaryDirectory(prefix="splitch-sd-dl-") as td:
            tmp_dir = Path(td)
            main_path = tmp_dir / str(main_a["name"])
            rt_path: Path | None = None
            try:
                _download_file(
                    str(main_a["browser_download_url"]),
                    main_path,
                    progress=progress,
                    label=str(main_a["name"]),
                    expected_sha256=_extract_asset_sha256(main_a),
                )
                if rt_a:
                    rt_path = tmp_dir / str(rt_a["name"])
                    _download_file(
                        str(rt_a["browser_download_url"]),
                        rt_path,
                        progress=progress,
                        label=str(rt_a["name"]),
                        expected_sha256=_extract_asset_sha256(rt_a),
                    )
            except (httpx.HTTPError, ValueError) as exc:
                return EngineActionResult(
                    ok=False,
                    engine="sd.cpp",
                    backend=eff_backend,
                    previous_tag=prev_tag,
                    error=f"Download failed: {exc}",
                )
            with step_ctx(
                f"Extracting stable-diffusion.cpp ({tag}, {eff_backend})",
                done_label=f"Installed stable-diffusion.cpp ({tag}, {eff_backend})",
            ):
                sd_digest = _extract_asset_sha256(main_a) or ""
                return install_sd_from_archives(
                    tag=tag,
                    main_archive=main_path,
                    cudart_archive=rt_path,
                    backend=eff_backend,
                    bin_dir=bin_dir,
                    source_url=str(main_a.get("browser_download_url") or ""),
                    platform_str=f"{os_name}/{arch}",
                    asset_sha256=sd_digest,
                    verified_upstream_digest=bool(sd_digest),
                )

    os_name = _norm_os()
    arch = _norm_arch()
    rec_backend, cuda_ver = detect_engine_hardware()
    eff_backend = rec_backend if backend == "auto" else backend
    prev_meta = read_engine_meta()
    prev_tag = str(prev_meta.get("tag") or "")
    prev_backend = str(prev_meta.get("backend") or "").strip().lower()
    backend_changed = bool(prev_backend and eff_backend and prev_backend != eff_backend)

    try:
        with step_ctx("Resolving llama.cpp release"):
            tag, assets = fetch_latest_llama_release(resolved_version)
    except (httpx.HTTPError, RuntimeError, ValueError) as exc:
        return EngineActionResult(
            ok=False,
            engine="llama.cpp",
            backend=eff_backend,
            previous_tag=prev_tag,
            error=f"Failed to resolve llama.cpp release '{resolved_version}': {exc}",
        )

    if prev_tag and not force and not backend_changed and not _compare_build_tags(prev_tag, tag):
        if progress:
            progress.ok(f"llama.cpp already up to date ({prev_tag})")
        return EngineActionResult(
            ok=True,
            engine="llama.cpp",
            action="noop",
            previous_tag=prev_tag,
            current_tag=prev_tag,
            backend=eff_backend,
            binary_path=str(prev_meta.get("binary_path") or ""),
            shim_path=str(prev_meta.get("shim_path") or ""),
            steps=[f"Managed llama.cpp is already up to date ({prev_tag})"],
        )

    main_a, rt_a = select_llama_assets(
        assets,
        os_name=os_name,
        arch=arch,
        backend=eff_backend,
        cuda_version=cuda_ver,
    )
    if not main_a:
        return EngineActionResult(
            ok=False,
            engine="llama.cpp",
            backend=eff_backend,
            previous_tag=prev_tag,
            error=f"No prebuilt llama.cpp binary found for {os_name}/{arch} ({eff_backend}) in {tag}",
        )

    if dry_run:
        steps = [
            f"Resolved llama.cpp {tag} for {os_name}/{arch} (backend={eff_backend})",
            f"Would download: {main_a['name']}",
        ]
        if rt_a:
            steps.append(f"Would download CUDA runtime: {rt_a['name']}")
        return EngineActionResult(
            ok=True,
            engine="llama.cpp",
            action="dry-run",
            previous_tag=prev_tag,
            current_tag=tag,
            backend=eff_backend,
            steps=steps,
        )

    with tempfile.TemporaryDirectory(prefix="splitch-llama-dl-") as td:
        tmp_dir = Path(td)
        main_path = tmp_dir / str(main_a["name"])
        rt_path: Path | None = None
        try:
            _download_file(
                str(main_a["browser_download_url"]),
                main_path,
                progress=progress,
                label=str(main_a["name"]),
                expected_sha256=_extract_asset_sha256(main_a),
            )
            if rt_a:
                rt_path = tmp_dir / str(rt_a["name"])
                _download_file(
                    str(rt_a["browser_download_url"]),
                    rt_path,
                    progress=progress,
                    label=str(rt_a["name"]),
                    expected_sha256=_extract_asset_sha256(rt_a),
                )
        except (httpx.HTTPError, ValueError) as exc:
            return EngineActionResult(
                ok=False,
                engine="llama.cpp",
                backend=eff_backend,
                previous_tag=prev_tag,
                error=f"Download failed: {exc}",
            )

        with step_ctx(
            f"Extracting llama.cpp ({tag}, {eff_backend})",
            done_label=f"Installed llama.cpp ({tag}, {eff_backend})",
        ):
            llama_digest = _extract_asset_sha256(main_a) or ""
            return install_llama_from_archives(
                tag=tag,
                main_archive=main_path,
                cudart_archive=rt_path,
                backend=eff_backend,
                bin_dir=bin_dir,
                source_url=str(main_a.get("browser_download_url") or ""),
                platform_str=f"{os_name}/{arch}",
                asset_sha256=llama_digest,
                verified_upstream_digest=bool(llama_digest),
            )
