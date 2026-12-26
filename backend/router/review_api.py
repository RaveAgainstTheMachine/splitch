"""
Cross-Model Second Opinion, Disagreement Synthesis & Executable Verification (`/api/review/*`).

Minimal loop: ask -> compare (N diverse families, cold prompts) -> highlight disagreement -> verify.
Execution outranks consensus: sandboxed verification probes override LLM consensus when run.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import secrets
import time
import uuid
from typing import Any
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, HTTPException

from backend.router.chat_context import (
    compute_static_prefix_hash,
    matches_cmd_prefix_or_pattern,
)
from backend.router.chat_mcp import resolve_exec_node
from backend.router.policy import estimate_node_model_vram_mb, resolve_route
from backend.router.telemetry import ClusterState
from backend.shared.models import (
    ClusterEvent,
    ExternalReviewerConfig,
    ReviewCandidateModel,
    ReviewCandidatesResponse,
    ReviewerResponseItem,
    ReviewMode,
    ReviewVerdict,
    SecondOpinionRequest,
    SecondOpinionResult,
    TraceEntry,
    VerificationProbeResult,
)
from backend.shared.secrets import sign_tool_approval_ed25519
from backend.shared.security import sign_tool_approval

_FAMILY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("qwen", re.compile(r"(?:^|[^a-z])qwen|qwq", re.IGNORECASE)),
    ("llama", re.compile(r"(?:^|[^a-z])(?:meta-)?llama|codellama", re.IGNORECASE)),
    ("gemma", re.compile(r"(?:^|[^a-z])gemma", re.IGNORECASE)),
    ("deepseek", re.compile(r"deepseek", re.IGNORECASE)),
    ("mistral", re.compile(r"mistral|mixtral|codestral|devstral|pixtral", re.IGNORECASE)),
    ("phi", re.compile(r"(?:^|[^a-z])phi[-_ ]?[234]", re.IGNORECASE)),
    ("claude", re.compile(r"claude", re.IGNORECASE)),
    ("gpt", re.compile(r"(?:^|[^a-z])(?:gpt[-_]?[345]|o1|o3|o4|chatgpt)", re.IGNORECASE)),
    ("gemini", re.compile(r"gemini", re.IGNORECASE)),
    ("command", re.compile(r"command[-_ ]?r", re.IGNORECASE)),
    ("glm", re.compile(r"(?:^|[^a-z])(?:chat)?glm", re.IGNORECASE)),
    ("starcoder", re.compile(r"starcoder", re.IGNORECASE)),
    ("yi", re.compile(r"(?:^|[^a-z])yi[-_ ]?\d", re.IGNORECASE)),
)

_SECURITY_SENSITIVE_MARKERS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("auth", re.compile(r"\b(?:auth\.py|csrf|bearer|cookie|session_token|scrypt|ed25519)\b", re.IGNORECASE)),
    ("approvals", re.compile(r"\b(?:requires_tool_approval|approval_policy|auto_approve|hitl)\b", re.IGNORECASE)),
    ("sandbox", re.compile(r"\b(?:win_sandbox|bwrap|seatbelt|appcontainer|sandbox)\b", re.IGNORECASE)),
    ("updater", re.compile(r"\b(?:updater\.py|perform_update|perform_rollback|verify-commit)\b", re.IGNORECASE)),
    ("installer", re.compile(r"\b(?:install\.sh|install\.ps1|splitch\.iss)\b", re.IGNORECASE)),
    ("tls_secrets", re.compile(r"\b(?:tls\.py|secrets\.py|vault|private_key|ca_bundle)\b", re.IGNORECASE)),
)

_VERDICT_LINE_RE = re.compile(
    r"(?:^|\n)\s*(?:\*\*|__)?VERDICT(?:\s*[:\-]\s*(?:\*\*|__)?\s*|(?:\*\*|__)\s*[:\-]\s*(?:\*\*|__)?\s*)"
    r"(approve|approved|pass|agree|caution|warn|request_changes|needs_changes|block|reject|disagree|fail)\b",
    re.IGNORECASE,
)

_SANDBOXED_MODES = frozenset({"bwrap", "seatbelt", "appcontainer", "wsl-bwrap"})


def infer_model_family(model_id: str) -> str:
    """Classify a model identifier into its architectural family for cross-family weighting."""
    raw = (model_id or "").strip()
    if not raw:
        return "other"
    for family, pat in _FAMILY_PATTERNS:
        if pat.search(raw):
            return family
    return "other"


def detect_security_triggers(text: str) -> list[str]:
    """Identify security-sensitive surface areas referenced in a prompt or diff."""
    found: list[str] = []
    for label, pat in _SECURITY_SENSITIVE_MARKERS:
        if pat.search(text or ""):
            found.append(label)
    return found


def parse_verdict_from_text(text: str) -> ReviewVerdict:
    """Extract structured verdict from a reviewer response."""
    m = _VERDICT_LINE_RE.search(text or "")
    if not m:
        return "unknown"
    token = m.group(1).strip().lower()
    if token in ("approve", "approved", "pass", "agree"):
        return "approve"
    if token in ("caution", "warn", "request_changes", "needs_changes"):
        return "caution"
    if token in ("block", "reject", "disagree", "fail"):
        return "block"
    return "unknown"


def compute_family_consensus(
    reviewers: list[ReviewerResponseItem],
) -> tuple[list[str], bool, float, ReviewVerdict, list[str]]:
    """
    Aggregate verdicts across model families.
    Same-family agreement is down-weighted; each distinct family gets at most 1.0 total vote.
    """
    ok_items = [r for r in reviewers if r.ok]
    if not ok_items:
        return [], False, 0.0, "unknown", []

    families = list(dict.fromkeys(r.family for r in ok_items))
    same_family_warning = len(ok_items) >= 2 and len(families) == 1
    diversity_weight = round(len(families) / len(ok_items), 2)

    # Group by family so N models from the same family share weight 1.0 instead of N.0
    by_family: dict[str, list[ReviewerResponseItem]] = {}
    for item in ok_items:
        by_family.setdefault(item.family, []).append(item)

    scores: dict[ReviewVerdict, float] = {"approve": 0.0, "caution": 0.0, "block": 0.0, "unknown": 0.0}
    for fam_items in by_family.values():
        per_item_weight = 1.0 / len(fam_items)
        for item in fam_items:
            scores[item.verdict] = scores.get(item.verdict, 0.0) + per_item_weight

    voted = {k: v for k, v in scores.items() if k != "unknown" and v > 0.0}
    if not voted:
        consensus: ReviewVerdict = "unknown"
    elif voted.get("block", 0.0) >= max(voted.get("approve", 0.0), voted.get("caution", 0.0)):
        consensus = "block"
    elif voted.get("caution", 0.0) >= voted.get("approve", 0.0):
        consensus = "caution"
    else:
        consensus = "approve"

    disagreements: list[str] = []
    distinct_verdicts = {r.verdict for r in ok_items if r.verdict != "unknown"}
    if len(distinct_verdicts) > 1:
        for r in ok_items:
            disagreements.append(
                f"{r.resolved_model} ({r.family}): {r.verdict}"
            )
    if same_family_warning:
        disagreements.append(
            f"All {len(ok_items)} reviewers belong to the '{families[0]}' family — "
            "same-family agreement is down-weighted; add a second model family for independent review."
        )
    return families, same_family_warning, diversity_weight, consensus, disagreements


def _build_reviewer_system_prompt(mode: ReviewMode, shared_prefix: str = "") -> str:
    parts: list[str] = []
    if shared_prefix.strip():
        parts.append(shared_prefix.strip())
    if mode == "security_review":
        parts.append(
            "You are an independent security code reviewer evaluating a security-sensitive change "
            "(auth, approvals, sandbox, updater, installer, TLS, or secrets). "
            "Do NOT assume the author is right. List concrete vulnerabilities or edge cases with "
            "severity tags ([CRITICAL], [HIGH], [MEDIUM], [LOW]).\n"
            "End your response with a single line: `VERDICT: approve` or `VERDICT: caution` or `VERDICT: block`."
        )
    else:
        parts.append(
            "You are an independent technical reviewer giving a cold second opinion. "
            "Be concise, concrete, and skeptical of unverified claims. Highlight risks, missing edge cases, "
            "or better alternatives.\n"
            "End your response with a single line: `VERDICT: approve` or `VERDICT: caution` or `VERDICT: block`."
        )
    return "\n\n".join(parts)


def _list_diverse_candidates(cluster: ClusterState) -> ReviewCandidatesResponse:
    seen: set[str] = set()
    candidates: list[ReviewCandidateModel] = []
    for node in sorted(cluster.nodes.values(), key=lambda n: n.node_id):
        if not node.online or node.telemetry is None:
            continue
        all_models = [
            *node.telemetry.models,
            *node.telemetry.strata_models,
            *node.telemetry.mlx_models,
        ]
        for m in all_models:
            low = (m.id or "").lower()
            if m.is_component or "mmproj" in low or "imatrix" in low or "embed" in low:
                continue
            if m.model_kind in ("embed", "image-gen", "video-gen", "audio", "component"):
                continue
            if m.id in seen:
                continue
            seen.add(m.id)
            candidates.append(
                ReviewCandidateModel(
                    model=m.id,
                    node_id=node.node_id,
                    family=infer_model_family(m.id),
                    loaded=(m.status == "loaded"),
                )
            )
    candidates.sort(key=lambda c: (not c.loaded, c.family, c.model))

    # Pick up to 3 recommended reviewers prioritizing distinct families
    recommended: list[str] = []
    used_families: set[str] = set()
    for c in candidates:
        if len(recommended) >= 3:
            break
        if c.family not in used_families:
            recommended.append(c.model)
            used_families.add(c.family)
    if len(recommended) < 2:
        for c in candidates:
            if len(recommended) >= 2:
                break
            if c.model not in recommended:
                recommended.append(c.model)
    return ReviewCandidatesResponse(candidates=candidates, recommended=recommended)


def _validate_external_url(url: str) -> str:
    cleaned = url.strip().rstrip("/")
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc or not parsed.hostname:
        raise ValueError(f"Invalid external upstream URL: '{url}' (must be http:// or https://)")
    if parsed.username or parsed.password:
        raise ValueError(f"Invalid external upstream URL: '{url}' (embedded credentials not allowed)")
    return cleaned


async def _run_local_reviewer(
    cluster: ClusterState,
    *,
    reviewer_idx: int,
    requested_model: str,
    system_prompt: str,
    user_prompt: str,
    prefix_hash: str,
    temperature: float,
    max_tokens: int,
) -> ReviewerResponseItem:
    t0 = time.perf_counter()
    req_body: dict[str, Any] = {
        "model": requested_model,
        "stream": False,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }

    kv_affinity_list: list[str] = []
    if prefix_hash:
        for n in cluster.nodes.values():
            if n.telemetry and n.telemetry.kv_cache_keys:
                for k in n.telemetry.kv_cache_keys:
                    if k.startswith("pfx_") and k.endswith(f"_{prefix_hash}") and k not in kv_affinity_list:
                        kv_affinity_list.append(k)

    decision, skip_reasons = resolve_route(
        endpoint="/v1/chat/completions",
        requested_model=requested_model,
        body=req_body,
        nodes=cluster.nodes,
        aliases=cluster.aliases,
        control=cluster.control,
        guards=cluster.config.guards,
        heavy_char_threshold=cluster.config.router.auto_heavy_char_threshold,
        reserved_vram_mb=cluster.reserved_vram_mb,
        active_model_slots=cluster.active_model_slots,
        kv_affinity_keys=tuple(kv_affinity_list),
    )
    if decision is None:
        return ReviewerResponseItem(
            reviewer_id=f"local-{reviewer_idx}",
            requested_model=requested_model,
            resolved_model=requested_model,
            node_id="",
            family=infer_model_family(requested_model),
            ok=False,
            error=f"No eligible node: {skip_reasons}",
            duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        )

    req_body["model"] = decision.target_model
    kv_prefix_hit = False
    est_mb = estimate_node_model_vram_mb(decision.node, decision.target_model)
    lease = cluster.acquire_gpu_lease(decision.node, decision.target_model, est_vram_mb=est_mb)
    is_llama = (
        decision.node.telemetry is not None
        and decision.node.telemetry.engine == "llama-server"
        and not decision.use_strata_proxy
    )
    kv_slots_total = max(
        1, int(getattr(decision.node.telemetry, "kv_slots_total", 1) or 1)
    )
    slot_id = (reviewer_idx - 1) % kv_slots_total
    try:
        if prefix_hash and is_llama:
            req_body["cache_prompt"] = True
            req_body["id_slot"] = slot_id
            safe_slug = (
                "".join(
                    c if c.isalnum() or c in "._-" else "_"
                    for c in decision.target_model
                ).strip("._")[:64]
                or "default"
            )
            pfx_key = f"pfx_{safe_slug}_{prefix_hash}"
            if pfx_key in set(decision.node.telemetry.kv_cache_keys or ()):
                with contextlib.suppress(httpx.HTTPError, OSError, ValueError):
                    r_kv = await cluster.proxy_client.post(
                        f"{decision.node.agent_url}/kv/restore",
                        json={"key": pfx_key, "model": decision.target_model, "slot_id": slot_id},
                        auth=cluster.agent_auth(),
                        timeout=8.0,
                    )
                    if r_kv.status_code == 200 and r_kv.json().get("ok"):
                        kv_prefix_hit = True

        target_url, upstream_auth = cluster.resolve_upstream_target(decision, "/v1/chat/completions")
        resp = await cluster.proxy_client.post(
            target_url,
            json=req_body,
            auth=upstream_auth,
            timeout=90.0,
        )
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        if resp.status_code >= 400:
            return ReviewerResponseItem(
                reviewer_id=f"local-{reviewer_idx}",
                requested_model=requested_model,
                resolved_model=decision.target_model,
                node_id=decision.node.node_id,
                family=infer_model_family(decision.target_model),
                ok=False,
                error=f"Upstream HTTP {resp.status_code}: {resp.text[:240]}",
                duration_ms=elapsed_ms,
                kv_prefix_hit=kv_prefix_hit,
            )
        data = resp.json()
        choices = data.get("choices") or []
        content = ""
        if choices and isinstance(choices[0], dict):
            msg = choices[0].get("message") or {}
            content = str(msg.get("content") or "").strip()
        usage = data.get("usage") or {}
        comp_tokens = int(usage.get("completion_tokens") or 0)
        tps = round(comp_tokens / max(0.05, elapsed_ms / 1000.0), 1) if comp_tokens > 0 else None
        return ReviewerResponseItem(
            reviewer_id=f"local-{reviewer_idx}",
            requested_model=requested_model,
            resolved_model=decision.target_model,
            node_id=decision.node.node_id,
            family=infer_model_family(decision.target_model),
            leaves_machine=False,
            ok=True,
            verdict=parse_verdict_from_text(content),
            content=content,
            duration_ms=elapsed_ms,
            tokens_per_sec=tps,
            kv_prefix_hit=kv_prefix_hit,
        )
    except (httpx.HTTPError, ValueError) as exc:
        return ReviewerResponseItem(
            reviewer_id=f"local-{reviewer_idx}",
            requested_model=requested_model,
            resolved_model=decision.target_model,
            node_id=decision.node.node_id,
            family=infer_model_family(decision.target_model),
            ok=False,
            error=str(exc),
            duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            kv_prefix_hit=kv_prefix_hit,
        )
    finally:
        lease.release()


async def _run_external_reviewer(
    cluster: ClusterState,
    *,
    ext_idx: int,
    ext: ExternalReviewerConfig,
    system_prompt: str,
    user_prompt: str,
    temperature: float,
    max_tokens: int,
) -> ReviewerResponseItem:
    t0 = time.perf_counter()
    try:
        base = _validate_external_url(ext.base_url)
    except ValueError as exc:
        return ReviewerResponseItem(
            reviewer_id=f"ext-{ext_idx}",
            requested_model=ext.model,
            resolved_model=ext.model,
            node_id=f"external:{ext.label}",
            family=infer_model_family(ext.model),
            leaves_machine=True,
            ok=False,
            error=str(exc),
            duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        )

    headers: dict[str, str] = {"Content-Type": "application/json"}
    if ext.vault_secret_name.strip():
        secret_name = ext.vault_secret_name.strip()
        vault = getattr(cluster, "vault", None)
        if vault is None or not vault.has(secret_name):
            return ReviewerResponseItem(
                reviewer_id=f"ext-{ext_idx}",
                requested_model=ext.model,
                resolved_model=ext.model,
                node_id=f"external:{ext.label}",
                family=infer_model_family(ext.model),
                leaves_machine=True,
                ok=False,
                error=f"Vault secret '{secret_name}' not found",
                duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )
        bound_hosts = vault.get_allowed_hosts(secret_name)
        if not bound_hosts:
            return ReviewerResponseItem(
                reviewer_id=f"ext-{ext_idx}",
                requested_model=ext.model,
                resolved_model=ext.model,
                node_id=f"external:{ext.label}",
                family=infer_model_family(ext.model),
                leaves_machine=True,
                ok=False,
                error=(
                    f"Vault secret '{secret_name}' has no allowed_hosts binding; "
                    f"bind an allowed host via 'splitch secret set {secret_name} --allowed-host <host>'"
                ),
                duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )
        if not vault.is_host_allowed(secret_name, base):
            parsed_host = (urlparse(base).hostname or base).lower()
            return ReviewerResponseItem(
                reviewer_id=f"ext-{ext_idx}",
                requested_model=ext.model,
                resolved_model=ext.model,
                node_id=f"external:{ext.label}",
                family=infer_model_family(ext.model),
                leaves_machine=True,
                ok=False,
                error=(
                    f"Host '{parsed_host}' is not allowed for vault secret '{secret_name}'"
                ),
                duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )
        secret_val = vault.get(secret_name)
        if not secret_val:
            return ReviewerResponseItem(
                reviewer_id=f"ext-{ext_idx}",
                requested_model=ext.model,
                resolved_model=ext.model,
                node_id=f"external:{ext.label}",
                family=infer_model_family(ext.model),
                leaves_machine=True,
                ok=False,
                error=f"Vault secret '{secret_name}' failed integrity check or is empty",
                duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )
        headers["Authorization"] = f"Bearer {secret_val}"

    endpoint_url = (
        base if base.endswith("/chat/completions") else f"{base}/chat/completions"
    )
    payload = {
        "model": ext.model,
        "stream": False,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(60.0, connect=5.0),
            follow_redirects=False,
        ) as client:
            resp = await client.post(endpoint_url, json=payload, headers=headers)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        if resp.status_code >= 400:
            return ReviewerResponseItem(
                reviewer_id=f"ext-{ext_idx}",
                requested_model=ext.model,
                resolved_model=ext.model,
                node_id=f"external:{ext.label}",
                family=infer_model_family(ext.model),
                leaves_machine=True,
                ok=False,
                error=f"External HTTP {resp.status_code}: {resp.text[:240]}",
                duration_ms=elapsed_ms,
            )
        data = resp.json()
        choices = data.get("choices") or []
        content = ""
        if choices and isinstance(choices[0], dict):
            msg = choices[0].get("message") or {}
            content = str(msg.get("content") or "").strip()
        return ReviewerResponseItem(
            reviewer_id=f"ext-{ext_idx}",
            requested_model=ext.model,
            resolved_model=ext.model,
            node_id=f"external:{ext.label}",
            family=infer_model_family(ext.model),
            leaves_machine=True,
            ok=True,
            verdict=parse_verdict_from_text(content),
            content=content,
            duration_ms=elapsed_ms,
        )
    except (httpx.HTTPError, ValueError) as exc:
        return ReviewerResponseItem(
            reviewer_id=f"ext-{ext_idx}",
            requested_model=ext.model,
            resolved_model=ext.model,
            node_id=f"external:{ext.label}",
            family=infer_model_family(ext.model),
            leaves_machine=True,
            ok=False,
            error=str(exc),
            duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        )


async def _run_verification_probe(
    cluster: ClusterState,
    *,
    command: str,
    exec_node_id: str,
    workspace_subpath: str,
) -> VerificationProbeResult:
    t0 = time.perf_counter()
    node = resolve_exec_node(cluster, exec_node_id)
    if node is None or not node.online or node.telemetry is None:
        return VerificationProbeResult(
            command=command,
            ran=False,
            ok=False,
            detail="No online workspace execution node available for verification probe",
        )
    if not node.telemetry.tools_enabled:
        return VerificationProbeResult(
            command=command,
            ran=False,
            ok=False,
            node_id=node.node_id,
            detail=f"Workspace tools are disabled on node '{node.node_id}'",
        )
    sandbox = str(node.telemetry.cmd_sandbox or "unknown").strip().lower()
    if sandbox not in _SANDBOXED_MODES:
        return VerificationProbeResult(
            command=command,
            ran=False,
            ok=False,
            sandbox=sandbox,
            node_id=node.node_id,
            detail=(
                f"Refused verification probe: node '{node.node_id}' sandbox is '{sandbox}' "
                "(requires OS sandbox: bwrap, seatbelt, appcontainer, or wsl-bwrap)"
            ),
        )

    denylist = list(getattr(cluster.config.router, "shell_denylist", []) or [])
    if matches_cmd_prefix_or_pattern(command, denylist, anywhere=True):
        return VerificationProbeResult(
            command=command,
            ran=False,
            ok=False,
            sandbox=sandbox,
            node_id=node.node_id,
            detail="Refused verification probe: command matched router shell_denylist",
        )

    try:
        parsed_args: dict[str, Any] = {"command": command, "timeout_s": 30}
        approval_nonce = secrets.token_hex(8)
        target_node = (
            node.telemetry.node_id
            if node.telemetry and node.telemetry.node_id
            else node.node_id
        )
        tool_headers: dict[str, str] = {
            "X-Splitch-Router-Approved": "1",
            "X-Splitch-Approval-Nonce": approval_nonce,
            "X-Splitch-Approval-Node": target_node,
        }
        if cluster.router_private_key is not None:
            ts_hdr, sig_hdr = sign_tool_approval_ed25519(
                cluster.router_private_key,
                "run_command",
                parsed_args,
                workspace_subpath,
                nonce=approval_nonce,
                target_node_id=target_node,
            )
            tool_headers["X-Splitch-Approval-Ts"] = ts_hdr
            tool_headers["X-Splitch-Approval-Sig"] = sig_hdr
        elif cluster.agent_token:
            ts_hdr, sig_hdr = sign_tool_approval(
                cluster.agent_token,
                "run_command",
                parsed_args,
                workspace_subpath,
                nonce=approval_nonce,
                target_node_id=target_node,
            )
            tool_headers["X-Splitch-Approval-Ts"] = ts_hdr
            tool_headers["X-Splitch-Approval-Sig"] = sig_hdr

        resp = await cluster.proxy_client.post(
            f"{node.agent_url}/tools/execute",
            json={
                "tool": "run_command",
                "arguments": parsed_args,
                "workspace_subpath": workspace_subpath,
            },
            headers=tool_headers,
            auth=cluster.agent_auth(),
            timeout=35.0,
        )
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        if resp.status_code >= 400:
            return VerificationProbeResult(
                command=command,
                ran=False,
                ok=False,
                sandbox=sandbox,
                node_id=node.node_id,
                duration_ms=elapsed_ms,
                detail=f"Verification command rejected (HTTP {resp.status_code}): {resp.text[:240]}",
            )
        body = resp.json()
        raw_exit = body.get("exit_code")
        exit_code = int(raw_exit) if raw_exit is not None else (0 if body.get("ok") else 1)
        output_text = str(body.get("output") or "")
        stdout = output_text[:1200] if exit_code == 0 else ""
        stderr = "" if exit_code == 0 else output_text[:1200]
        return VerificationProbeResult(
            command=command,
            ran=True,
            ok=bool(body.get("ok", exit_code == 0)),
            exit_code=exit_code,
            sandbox=str(body.get("sandbox") or sandbox),
            node_id=node.node_id,
            stdout_excerpt=stdout,
            stderr_excerpt=stderr,
            duration_ms=elapsed_ms,
            detail="Passed" if exit_code == 0 else f"Exited with code {exit_code}",
        )
    except (httpx.HTTPError, ValueError) as exc:
        return VerificationProbeResult(
            command=command,
            ran=False,
            ok=False,
            sandbox=sandbox,
            node_id=node.node_id,
            duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            detail=f"Verification transport error: {exc}",
        )


async def _synthesize_disagreements(
    cluster: ClusterState,
    *,
    reviewers: list[ReviewerResponseItem],
    synthesizer_model: str,
    verification: VerificationProbeResult | None,
) -> str:
    ok_items = [r for r in reviewers if r.ok]
    if not ok_items:
        return "No reviewers succeeded."
    if len(ok_items) == 1:
        r0 = ok_items[0]
        return f"Single reviewer ({r0.resolved_model}, family={r0.family}): verdict `{r0.verdict}`."

    # Deterministic fallback summary
    fallback_lines = [
        f"- **{r.resolved_model}** (`{r.family}`{', external' if r.leaves_machine else ''}): `{r.verdict}`"
        for r in ok_items
    ]
    if verification and verification.ran:
        note = (
            "blocks approval"
            if not verification.ok
            else "confirms execution passed; cannot override a reviewer block"
        )
        fallback_lines.insert(
            0,
            f"- **Executable Verification (`{verification.command}`)**: "
            f"{'PASS' if verification.ok else 'FAIL'} (exit {verification.exit_code}, {note})",
        )
    fallback_summary = "\n".join(fallback_lines)

    candidates = [m for m in (synthesizer_model, "heavy", "fast", ok_items[0].resolved_model) if m]
    decision = None
    synth_body = {
        "model": candidates[0],
        "stream": False,
        "temperature": 0.1,
        "max_tokens": 350,
        "messages": [
            {
                "role": "system",
                "content": (
                    "Synthesize these independent model reviews into 3 concise bullets:\n"
                    "1. **Where They Agree**\n"
                    "2. **Where They Differ**\n"
                    "3. **Recommended Next Step**\n"
                    "If an executable verification probe failed, treat it as blocking ground truth. "
                    "If a probe passed, note it without overriding a reviewer block verdict."
                ),
            },
            {
                "role": "user",
                "content": "\n\n---\n\n".join(
                    f"Reviewer: {r.resolved_model} (family={r.family}, verdict={r.verdict})\n{r.content[:2000]}"
                    for r in ok_items
                ),
            },
        ],
    }
    for cand in candidates:
        synth_body["model"] = cand
        decision, _ = resolve_route(
            endpoint="/v1/chat/completions",
            requested_model=cand,
            body=synth_body,
            nodes=cluster.nodes,
            aliases=cluster.aliases,
            control=cluster.control,
            guards=cluster.config.guards,
            heavy_char_threshold=cluster.config.router.auto_heavy_char_threshold,
        )
        if decision is not None:
            break
    if decision is None:
        return fallback_summary

    synth_body["model"] = decision.target_model
    target_url, upstream_auth = cluster.resolve_upstream_target(decision, "/v1/chat/completions")
    est_mb = estimate_node_model_vram_mb(decision.node, decision.target_model)
    lease = cluster.acquire_gpu_lease(decision.node, decision.target_model, est_vram_mb=est_mb)
    try:
        with contextlib.suppress(httpx.HTTPError, ValueError):
            resp = await cluster.proxy_client.post(
                target_url, json=synth_body, auth=upstream_auth, timeout=30.0
            )
            if resp.status_code == 200:
                data = resp.json()
                choices = data.get("choices") or []
                if choices and isinstance(choices[0], dict):
                    txt = str((choices[0].get("message") or {}).get("content") or "").strip()
                    if txt:
                        return txt
    finally:
        lease.release()
    return fallback_summary


def build_review_router(cluster: ClusterState) -> APIRouter:
    """Build `/api/review/*` Cross-Model Second Opinion endpoints."""
    router = APIRouter(prefix="/api/review", tags=["review"])

    @router.get("/candidates", response_model=ReviewCandidatesResponse)
    async def list_review_candidates() -> ReviewCandidatesResponse:
        return _list_diverse_candidates(cluster)

    @router.get("/history", response_model=list[SecondOpinionResult])
    async def list_review_history(limit: int = 20) -> list[SecondOpinionResult]:
        if cluster.trace_store is None:
            return []
        rows = await cluster.trace_store.recent_review_runs(limit=max(1, min(limit, 100)))
        out: list[SecondOpinionResult] = []
        for row in rows:
            with contextlib.suppress(ValueError):
                out.append(SecondOpinionResult.model_validate(row))
        return out

    @router.post("/run", response_model=SecondOpinionResult)
    async def run_second_opinion(req: SecondOpinionRequest) -> SecondOpinionResult:
        t0 = time.perf_counter()
        models = [m.strip() for m in req.models if m.strip()]
        if not models and not req.external_upstreams:
            cand = _list_diverse_candidates(cluster)
            models = cand.recommended
        if not models and not req.external_upstreams:
            raise HTTPException(
                status_code=503,
                detail="No eligible local or external reviewer models available",
            )

        sec_triggers = detect_security_triggers(f"{req.shared_prefix}\n{req.prompt}")
        system_prompt = _build_reviewer_system_prompt(req.mode, req.shared_prefix)
        prefix_hash, _ = (
            compute_static_prefix_hash(system_prompt, []) if req.shared_prefix.strip() else ("", 0)
        )

        tasks = [
            _run_local_reviewer(
                cluster,
                reviewer_idx=i + 1,
                requested_model=m,
                system_prompt=system_prompt,
                user_prompt=req.prompt,
                prefix_hash=prefix_hash,
                temperature=req.temperature,
                max_tokens=req.max_tokens,
            )
            for i, m in enumerate(models)
        ]
        for j, ext in enumerate(req.external_upstreams):
            tasks.append(
                _run_external_reviewer(
                    cluster,
                    ext_idx=j + 1,
                    ext=ext,
                    system_prompt=system_prompt,
                    user_prompt=req.prompt,
                    temperature=req.temperature,
                    max_tokens=req.max_tokens,
                )
            )

        probe_task = (
            _run_verification_probe(
                cluster,
                command=req.verify_command.strip(),
                exec_node_id=req.exec_node,
                workspace_subpath=req.workspace_subpath,
            )
            if req.verify_command.strip()
            else None
        )

        if probe_task is not None:
            gathered = await asyncio.gather(*tasks, probe_task)
            reviewers = list(gathered[:-1])
            verification: VerificationProbeResult | None = gathered[-1]  # type: ignore[assignment]
        else:
            reviewers = list(await asyncio.gather(*tasks))
            verification = None

        families, same_fam_warn, div_weight, consensus, disagreements = compute_family_consensus(
            reviewers
        )

        outranked = False
        overall: ReviewVerdict = consensus
        any_reviewer_blocked = any(r.ok and r.verdict == "block" for r in reviewers)
        if verification is not None and verification.ran:
            if not verification.ok:
                overall = "block"
                outranked = True
            elif consensus == "block" or any_reviewer_blocked:
                overall = "block" if consensus == "block" else consensus
                outranked = False
                disagreements.append(
                    "Verification probe passed, but reviewer block verdict is preserved "
                    "(passing probes cannot override block)."
                )
            else:
                overall = "approve"
                outranked = consensus != "approve"

        synthesis = ""
        if req.synthesize:
            synthesis = await _synthesize_disagreements(
                cluster,
                reviewers=reviewers,
                synthesizer_model=req.synthesizer_model,
                verification=verification,
            )

        run_id = uuid.uuid4().hex[:12]
        result = SecondOpinionResult(
            id=run_id,
            timestamp=time.time(),
            mode=req.mode,
            security_sensitive_detected=bool(sec_triggers),
            security_triggers=sec_triggers,
            reviewers=reviewers,
            distinct_families=families,
            same_family_warning=same_fam_warn,
            diversity_weight=div_weight,
            consensus_verdict=consensus,
            overall_verdict=overall,
            verification=verification,
            outranked_by_verification=outranked,
            disagreements=disagreements,
            synthesis_summary=synthesis,
            has_external_reviewers=bool(req.external_upstreams),
        )

        # Log full provenance to TraceStore
        if cluster.trace_store is not None:
            total_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            with contextlib.suppress(Exception):
                await cluster.trace_store.append_review_run(result.model_dump())
                await cluster.trace_store.append_event(
                    ClusterEvent(
                        id=f"rev_{run_id}",
                        timestamp=result.timestamp,
                        kind="second_opinion",
                        node_id="router",
                        detail=(
                            f"mode={req.mode} reviewers={len(reviewers)} "
                            f"families={','.join(families) or 'none'} "
                            f"verdict={overall}"
                            + (f" verify_exit={verification.exit_code}" if verification and verification.ran else "")
                            + (" external=true" if result.has_external_reviewers else "")
                        ),
                    )
                )
                await cluster.trace_store.append_trace(
                    TraceEntry(
                        id=f"rev_{run_id}",
                        timestamp=result.timestamp,
                        endpoint="/api/review/run",
                        requested_model=",".join(models[:4]) or "external",
                        resolved_node="router",
                        resolved_model=f"second_opinion:{overall}",
                        status_code=200,
                        duration_ms=total_ms,
                    )
                )

        return result

    return router
