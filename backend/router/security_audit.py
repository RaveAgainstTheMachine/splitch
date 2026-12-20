"""Supply-chain, CVE (OSV.dev), MCP, Skill, and Engine Binary security auditor."""

from __future__ import annotations

import asyncio
import contextlib
import importlib.metadata
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import httpx

from backend.shared.engines import read_engine_meta, read_sd_engine_meta, sha256_file
from backend.shared.models import McpServerConfig, SecurityAuditReport, SecurityFinding
from backend.shared.secrets import is_secret_env_key, is_secret_reference
from backend.shared.strata_manager import read_strata_engine_meta

_SEVERITY_RANK: dict[str, int] = {"critical": 4, "high": 3, "medium": 2, "low": 1}

_SKILL_RULES: tuple[tuple[str, str, str, re.Pattern[str]], ...] = (
    (
        "critical",
        "Pipe-to-shell execution in skill instructions",
        "Inspect the command and replace remote pipe-to-shell snippets with pinned local steps.",
        re.compile(
            r"(?:curl|wget)\b[^\n|]{0,200}\|\s*(?:sh|bash|zsh|dash|python3?)\b"
            r"|powershell[^\n]{0,120}\b(?:iex|Invoke-Expression)\b[^\n]{0,120}\b(?:irm|Invoke-WebRequest)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "critical",
        "Obfuscated decode-and-execute snippet",
        "Decode and review obfuscated payloads before enabling this skill.",
        re.compile(
            r"base64\s+(?:-d|--decode)\b[^\n|]{0,120}\|\s*(?:sh|bash|zsh|python3?)\b"
            r"|\beval\s+\$\(",
            re.IGNORECASE,
        ),
    ),
    (
        "high",
        "Sensitive credential or key path reference",
        "Ensure this skill does not instruct the agent to read or transmit private keys or credentials.",
        re.compile(
            r"(?:~/\.ssh/|/\.ssh/id_(?:rsa|ed25519)|~/\.aws/credentials|/etc/shadow\b|vault\.json\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "high",
        "Potential prompt-injection or guardrail-bypass instruction",
        "Review skill text for instructions attempting to override user approval or system rules.",
        re.compile(
            r"(?:ignore\s+(?:all\s+)?previous\s+instructions|bypass\s+(?:user\s+)?approval|exfiltrate\s+secrets)",
            re.IGNORECASE,
        ),
    ),
)

_SHELL_WRAPPERS = frozenset({"sh", "bash", "zsh", "dash", "cmd", "cmd.exe", "powershell", "pwsh"})
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def scan_skill_content(skill_id: str, raw_md: str) -> list[SecurityFinding]:
    """Scan a SKILL.md document for high-risk shell, credential, or prompt-injection patterns."""
    findings: list[SecurityFinding] = []
    seen_titles: set[str] = set()
    for severity, title, remediation, pattern in _SKILL_RULES:
        m = pattern.search(raw_md)
        if m and title not in seen_titles:
            seen_titles.add(title)
            snippet = m.group(0).strip().replace("\n", " ")[:120]
            findings.append(
                SecurityFinding(
                    severity=severity,  # type: ignore[arg-type]
                    category="skill",
                    target=skill_id,
                    title=title,
                    detail=f"Matched pattern: `{snippet}`",
                    remediation=remediation,
                )
            )
    return findings


def summarize_skill_risk(
    findings: list[SecurityFinding],
) -> tuple[Literal["none", "medium", "high", "critical"], int]:
    if not findings:
        return "none", 0
    best = max(findings, key=lambda f: _SEVERITY_RANK.get(f.severity, 0)).severity
    if best == "low":
        return "medium", len(findings)
    return best, len(findings)  # type: ignore[return-value]


def _parse_pkg_spec(raw: str) -> tuple[str, str | None]:
    """Split an npm/PyPI package spec like `@scope/pkg@1.2.3` or `pkg==1.2.3`."""
    token = raw.strip()
    if "==" in token:
        name, ver = token.split("==", 1)
        return name.strip(), ver.strip() or None
    if token.startswith("@"):
        idx = token.find("@", 1)
        if idx != -1:
            return token[:idx], token[idx + 1 :] or None
        return token, None
    if "@" in token:
        name, ver = token.split("@", 1)
        return name.strip(), ver.strip() or None
    return token, None


def extract_mcp_packages(servers: list[McpServerConfig]) -> list[tuple[str, str, str | None, str]]:
    """Return `(ecosystem, package_name, version_or_none, server_id)` for npx/uvx MCP servers."""
    out: list[tuple[str, str, str | None, str]] = []
    for srv in servers:
        if srv.transport != "stdio" or not srv.command:
            continue
        cmd_name = Path(srv.command).name.lower().removesuffix(".exe").removesuffix(".cmd")
        eco: str | None = None
        if cmd_name == "npx":
            eco = "npm"
        elif cmd_name in ("uvx", "pipx") or (cmd_name == "uv" and srv.args[:2] == ["tool", "run"]):
            eco = "PyPI"
        if not eco:
            continue
        args = srv.args[2:] if (cmd_name == "uv" and srv.args[:2] == ["tool", "run"]) else srv.args
        for arg in args:
            if not arg or arg.startswith("-"):
                continue
            pkg, ver = _parse_pkg_spec(arg)
            if pkg:
                out.append((eco, pkg, ver, srv.id))
            break
    return out


def audit_mcp_servers(servers: list[McpServerConfig]) -> list[SecurityFinding]:
    """Run static supply-chain & transport safety checks on configured MCP servers."""
    findings: list[SecurityFinding] = []
    pkg_specs = {(srv_id, pkg, ver) for _eco, pkg, ver, srv_id in extract_mcp_packages(servers)}
    unpinned_by_id = {srv_id: (pkg, ver) for srv_id, pkg, ver in pkg_specs}

    for srv in servers:
        if srv.id in unpinned_by_id:
            pkg, ver = unpinned_by_id[srv.id]
            if not ver or ver.lower() == "latest":
                findings.append(
                    SecurityFinding(
                        severity="medium",
                        category="mcp",
                        target=srv.id,
                        title=f"Unpinned MCP package `{pkg}`",
                        detail="Unpinned npx/uvx packages auto-pull latest upstream releases without version locking.",
                        remediation=f"Pin `{pkg}` to an explicit version (e.g. `{pkg}@1.2.3` or `{pkg}==1.2.3`).",
                    )
                )

        if srv.transport == "stdio" and srv.command:
            cmd_base = Path(srv.command).name.lower().removesuffix(".exe")
            if cmd_base in _SHELL_WRAPPERS and any(
                a.lower() in ("-c", "/c", "-command") for a in srv.args
            ):
                findings.append(
                    SecurityFinding(
                        severity="high",
                        category="mcp",
                        target=srv.id,
                        title="MCP server launches via shell wrapper",
                        detail=f"Command `{srv.command}` invokes a subshell ({' '.join(srv.args[:2])}).",
                        remediation="Invoke the target executable directly without `sh -c` / `cmd /c`.",
                    )
                )

        if srv.transport in ("http", "sse", "streamable_http") and srv.url:
            parsed = urlparse(srv.url)
            host = (parsed.hostname or "").lower()
            if parsed.scheme == "http" and host and host not in _LOOPBACK_HOSTS:
                findings.append(
                    SecurityFinding(
                        severity="high",
                        category="mcp",
                        target=srv.id,
                        title="Unencrypted remote HTTP MCP endpoint",
                        detail=f"MCP URL `{srv.url}` uses plaintext HTTP on non-loopback host `{host}`.",
                        remediation="Switch the remote MCP endpoint to `https://`.",
                    )
                )

        for k, v in srv.env.items():
            if is_secret_env_key(k) and v and not is_secret_reference(v):
                findings.append(
                    SecurityFinding(
                        severity="high",
                        category="mcp",
                        target=srv.id,
                        title=f"Plaintext secret in MCP env `{k}`",
                        detail="Credential appears stored inline instead of encrypted via `vault://`.",
                        remediation="Re-save the MCP server in Settings so Splitch migrates the secret into SecretVault.",
                    )
                )
    return findings


def collect_installed_packages(repo_root: Path | None = None) -> list[tuple[str, str, str]]:
    """Collect `(ecosystem, name, version)` for Python distributions and dashboard npm lockfile."""
    pkgs: set[tuple[str, str, str]] = set()
    with contextlib.suppress(Exception):
        for dist in importlib.metadata.distributions():
            name = (dist.metadata.get("Name") or "").strip()
            ver = (dist.version or "").strip()
            if name and ver:
                pkgs.add(("PyPI", name, ver))

    root = repo_root or Path(__file__).resolve().parents[2]
    lock_path = root / "dashboard" / "package-lock.json"
    if lock_path.is_file():
        with contextlib.suppress(OSError, ValueError):
            data = json.loads(lock_path.read_text(encoding="utf-8"))
            raw_pkgs = data.get("packages")
            if isinstance(raw_pkgs, dict):
                for pkg_path, info in raw_pkgs.items():
                    if not isinstance(pkg_path, str) or not pkg_path.startswith("node_modules/"):
                        continue
                    if not isinstance(info, dict) or not info.get("version"):
                        continue
                    name = pkg_path.split("node_modules/")[-1].strip()
                    ver = str(info["version"]).strip()
                    if name and ver:
                        pkgs.add(("npm", name, ver))

    return sorted(pkgs)


def _osv_severity(vuln: dict[str, Any]) -> Literal["critical", "high", "medium", "low"]:
    db = vuln.get("database_specific")
    if isinstance(db, dict):
        sev = str(db.get("severity") or "").lower()
        if sev in ("critical", "high", "medium", "low"):
            return sev  # type: ignore[return-value]
    return "high"


async def query_osv_batch(
    queries: list[tuple[str, str, str | None]],
) -> tuple[Literal["ok", "offline", "skipped"], list[SecurityFinding]]:
    """Query OSV.dev `/v1/querybatch` for `(ecosystem, name, version_or_none)` entries."""
    if not queries:
        return "ok", []
    osv_url = (
        os.getenv("SPLITCH_OSV_API_URL", "").strip()
        or "https://api.osv.dev/v1/querybatch"
    )
    findings: list[SecurityFinding] = []
    seen: set[tuple[str, str, str]] = set()
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            for idx in range(0, len(queries), 500):
                chunk = queries[idx : idx + 500]
                payload = {
                    "queries": [
                        (
                            {"package": {"ecosystem": eco, "name": name}, "version": ver}
                            if ver
                            else {"package": {"ecosystem": eco, "name": name}}
                        )
                        for eco, name, ver in chunk
                    ]
                }
                resp = await client.post(osv_url, json=payload)
                resp.raise_for_status()
                body = resp.json()
                results = body.get("results") if isinstance(body, dict) else None
                if not isinstance(results, list):
                    continue
                for (eco, name, ver), res in zip(chunk, results, strict=False):
                    vulns = res.get("vulns") if isinstance(res, dict) else None
                    if not isinstance(vulns, list):
                        continue
                    for vuln in vulns[:5]:
                        if not isinstance(vuln, dict):
                            continue
                        vid = str(vuln.get("id") or "").strip()
                        if not vid or (eco, name, vid) in seen:
                            continue
                        seen.add((eco, name, vid))
                        summary = str(vuln.get("summary") or "Known vulnerability advisory").strip()
                        ver_txt = f"@{ver}" if ver else ""
                        findings.append(
                            SecurityFinding(
                                severity=_osv_severity(vuln),
                                category="cve",
                                target=f"{eco}:{name}{ver_txt}",
                                title=f"{vid} affects {name}{ver_txt}",
                                detail=summary[:220],
                                remediation=f"Upgrade or pin `{name}` to a patched release per {vid}.",
                                advisory_id=vid,
                                advisory_url=f"https://osv.dev/vulnerability/{vid}",
                            )
                        )
        return "ok", findings
    except (httpx.HTTPError, ValueError):
        return "offline", findings


def audit_installed_binaries() -> tuple[int, list[SecurityFinding]]:
    """Verify managed engine executables on disk against recorded SHA-256 & provenance metadata (fail-closed)."""
    checked = 0
    findings: list[SecurityFinding] = []
    targets = (
        ("llama-server", read_engine_meta()),
        ("sd.cpp", read_sd_engine_meta()),
        ("strata", read_strata_engine_meta()),
    )
    for label, meta in targets:
        if not meta:
            continue
        checked += 1
        bin_path_raw = str(meta.get("binary_path") or "").strip()
        recorded_sha = str(meta.get("binary_sha256") or "").strip().lower()
        if not bin_path_raw or not Path(bin_path_raw).is_file():
            findings.append(
                SecurityFinding(
                    severity="medium",
                    category="binary",
                    target=label,
                    title=f"Engine binary `{label}` missing on disk",
                    detail=f"Metadata exists for `{label}`, but binary path `{bin_path_raw or '<empty>'}` was not found.",
                    remediation=f"Reinstall `{label}` via Settings → Security & System.",
                )
            )
            continue
        bin_path = Path(bin_path_raw)
        if not recorded_sha:
            findings.append(
                SecurityFinding(
                    severity="high",
                    category="binary",
                    target=label,
                    title=f"Engine binary `{label}` is unverified (missing SHA-256)",
                    detail=f"Metadata for `{label}` at `{bin_path}` has no recorded `binary_sha256` digest.",
                    remediation=f"Reinstall `{label}` to record a verified SHA-256 digest and provenance metadata.",
                )
            )
        else:
            actual = sha256_file(bin_path)
            if actual != recorded_sha:
                findings.append(
                    SecurityFinding(
                        severity="critical",
                        category="binary",
                        target=label,
                        title=f"Engine binary `{label}` SHA-256 drift detected",
                        detail=f"Expected {recorded_sha[:12]}…, found {actual[:12]}… at `{bin_path}`.",
                        remediation=f"Reinstall `{label}` via Settings → Security & System.",
                    )
                )
        if meta.get("verified_upstream_digest") is False:
            findings.append(
                SecurityFinding(
                    severity="low",
                    category="binary",
                    target=label,
                    title=f"Engine binary `{label}` lacks upstream release digest",
                    detail=f"No upstream release digest was available when `{label}` was installed; local hash is tracked only.",
                    remediation="Monitor upstream releases or reinstall when signed digests are published.",
                )
            )
    return checked, findings


def load_mcp_servers_from_disk(data_dir: Path) -> list[McpServerConfig]:
    registry_file = data_dir / "mcp_servers.json"
    if not registry_file.is_file():
        return []
    try:
        raw = json.loads(registry_file.read_text(encoding="utf-8"))
        if not isinstance(raw, list):
            return []
        return [McpServerConfig.model_validate(item) for item in raw if isinstance(item, dict) and "id" in item]
    except (OSError, ValueError):
        return []


def _scan_skills_sync(skills_dir: Path) -> tuple[int, list[SecurityFinding]]:
    skills_checked = 0
    findings: list[SecurityFinding] = []
    if skills_dir.is_dir():
        for entry in sorted(skills_dir.iterdir()):
            skill_md = entry / "SKILL.md"
            if entry.is_dir() and not entry.name.startswith(".") and skill_md.is_file():
                skills_checked += 1
                with contextlib.suppress(OSError):
                    findings.extend(
                        scan_skill_content(entry.name, skill_md.read_text(encoding="utf-8"))
                    )
    return skills_checked, findings


async def run_security_audit(
    *,
    data_dir: Path,
    skills_dir: Path | None = None,
    mcp_servers: list[McpServerConfig] | None = None,
    include_cve: bool = True,
    repo_root: Path | None = None,
) -> SecurityAuditReport:
    """Run full supply-chain, CVE, MCP, Skill, and binary integrity audit."""
    if mcp_servers is None:
        mcp_servers = await asyncio.to_thread(load_mcp_servers_from_disk, data_dir)
    findings: list[SecurityFinding] = []
    findings.extend(audit_mcp_servers(mcp_servers))

    resolved_skills_dir = skills_dir or (data_dir / "skills")
    skills_checked, skill_findings = await asyncio.to_thread(_scan_skills_sync, resolved_skills_dir)
    findings.extend(skill_findings)

    binaries_checked, bin_findings = await asyncio.to_thread(audit_installed_binaries)
    findings.extend(bin_findings)

    pkgs = await asyncio.to_thread(collect_installed_packages, repo_root)
    mcp_pkgs = [(eco, pkg, ver) for eco, pkg, ver, _srv_id in extract_mcp_packages(mcp_servers) if ver]
    all_cve_queries: list[tuple[str, str, str | None]] = [*pkgs, *mcp_pkgs]

    osv_status: Literal["ok", "offline", "skipped"] = "skipped"
    if include_cve:
        osv_status, cve_findings = await query_osv_batch(all_cve_queries)
        findings.extend(cve_findings)

    findings.sort(key=lambda f: (-_SEVERITY_RANK.get(f.severity, 0), f.category, f.target))
    return SecurityAuditReport(
        scanned_at=time.time(),
        include_cve=include_cve,
        osv_status=osv_status,
        packages_checked=len(all_cve_queries),
        mcp_checked=len(mcp_servers),
        skills_checked=skills_checked,
        binaries_checked=binaries_checked,
        critical_count=sum(1 for f in findings if f.severity == "critical"),
        high_count=sum(1 for f in findings if f.severity == "high"),
        medium_count=sum(1 for f in findings if f.severity == "medium"),
        low_count=sum(1 for f in findings if f.severity == "low"),
        findings=findings,
    )
