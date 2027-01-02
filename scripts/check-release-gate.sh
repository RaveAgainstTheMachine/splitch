#!/usr/bin/env sh
# Release-gate check: blocks auto-merge to `main` when security-sensitive paths
# changed since <base> without a recorded human or cross-family `Reviewed-By:` trailer
# covering the latest sensitive commit.
#
# Usage:
#   ./scripts/check-release-gate.sh [base-ref]   # default: main

set -eu

BASE_REF="${1:-main}"
REPO_ROOT="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"
cd "$REPO_ROOT"

if ! git rev-parse --verify "${BASE_REF}^{commit}" >/dev/null 2>&1; then
  echo "[release-gate] Base ref '${BASE_REF}' not found; skipping."
  exit 0
fi

CHANGED="$(git diff --name-only "${BASE_REF}..HEAD")"
if [ -z "$CHANGED" ]; then
  echo "[release-gate] No changes since ${BASE_REF}."
  exit 0
fi

SENSITIVE_HITS=""
SENSITIVE_PATHS=""
NL='
'
while IFS= read -r f; do
  case "$f" in
    backend/shared/secrets.py|\
    backend/shared/security.py|\
    backend/shared/updater.py|\
    backend/shared/updater/*|\
    backend/shared/breadcrumb.py|\
    backend/shared/tls.py|\
    backend/shared/cluster_join.py|\
    backend/shared/engines.py|\
    backend/shared/engines/*|\
    backend/cli_commands/tls.py|\
    backend/cli_commands/secrets.py|\
    backend/shared/archive.py|\
    backend/shared/runtime_manifest.py|\
    backend/router/app.py|\
    backend/router/auth.py|\
    backend/router/policy.py|\
    backend/router/telemetry.py|\
    backend/router/provision_api.py|\
    backend/router/mcp_api.py|\
    backend/router/settings_api.py|\
    backend/router/system_ops_api.py|\
    backend/router/bench_api.py|\
    backend/shared/bench_kv.py|\
    backend/router/review_api.py|\
    backend/router/vault_kb.py|\
    backend/router/chat_context.py|\
    backend/router/chat_mcp.py|\
    backend/router/chat_builtin_tools.py|\
    backend/router/security_audit.py|\
    backend/agent/main.py|\
    backend/agent/tools.py|\
    backend/agent/win_sandbox.py|\
    backend/agent/workspace_acl.py|\
    backend/agent/engine_config_routes.py|\
    backend/agent/kv_routes.py|\
    backend/agent/system_ops_routes.py|\
    backend/shared/system_ops.py|\
    install.sh|\
    install.ps1|\
    scripts/check-release-gate.sh|\
    .github/workflows/*)
      SENSITIVE_HITS="${SENSITIVE_HITS}${f}${NL}"
      SENSITIVE_PATHS="${SENSITIVE_PATHS}${f}${NL}"
      ;;
  esac
done <<EOF
$CHANGED
EOF

if [ -z "$SENSITIVE_HITS" ]; then
  TIP_SHA="$(git rev-parse HEAD)"
  TIP_REVIEW="$(git log -n 1 --format=%B "$TIP_SHA" | grep -E '^[[:space:]]*Reviewed-By:[[:space:]]+.+' || true)"
  if [ -n "$TIP_REVIEW" ]; then
    echo "[release-gate] ✓ No security-sensitive paths modified since ${BASE_REF}, and release approval recorded:"
    printf '%s\n' "$TIP_REVIEW" | sed 's/^/    /'
    exit 0
  fi
  echo "[release-gate] BLOCKED: Hold-on-dev policy requires explicit release approval ('Reviewed-By:' trailer on tip ${TIP_SHA}) before merging to '${BASE_REF}'." >&2
  exit 1
fi

# Find the most recent commit touching any sensitive path in base..HEAD
# and require a `Reviewed-By:` trailer on that commit or a later commit.
LATEST_SENSITIVE_SHA="$(git log -n 1 --format=%H "${BASE_REF}..HEAD" -- $(printf '%s' "$SENSITIVE_PATHS") 2>/dev/null || true)"
if [ -n "$LATEST_SENSITIVE_SHA" ]; then
  REVIEW_RANGE="${LATEST_SENSITIVE_SHA}~1..HEAD"
  if ! git rev-parse --verify "${LATEST_SENSITIVE_SHA}~1" >/dev/null 2>&1; then
    REVIEW_RANGE="HEAD"
  fi
else
  REVIEW_RANGE="${BASE_REF}..HEAD"
fi

REVIEW_LOG="$(git log "$REVIEW_RANGE" --format=%B | grep -E '^[[:space:]]*Reviewed-By:[[:space:]]+.+' || true)"
if [ -n "$REVIEW_LOG" ]; then
  echo "[release-gate] ✓ Sensitive paths modified and review recorded covering ${LATEST_SENSITIVE_SHA:-HEAD}:"
  printf '%s\n' "$REVIEW_LOG" | sed 's/^/    /'
  exit 0
fi

echo "[release-gate] BLOCKED: Security-sensitive paths changed since ${BASE_REF} without a recorded review covering ${LATEST_SENSITIVE_SHA:-HEAD}:" >&2
printf '%s' "$SENSITIVE_HITS" | sed 's/^/    - /' >&2
echo "" >&2
echo "  Required by AGENTS.md §4 (Human / Cross-Family Stop):" >&2
echo "  Leave changes on 'dev' until a human or cross-family reviewer approves," >&2
echo "  then record a 'Reviewed-By: <name/model>' trailer on or after the latest sensitive commit." >&2
exit 1
