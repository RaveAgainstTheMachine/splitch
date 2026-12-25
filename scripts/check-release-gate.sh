#!/usr/bin/env sh
# Release-gate check: blocks auto-merge to `main` when security-sensitive paths
# changed since <base> without a recorded human or cross-family `Reviewed-By:` trailer.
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
while IFS= read -r f; do
  case "$f" in
    backend/shared/secrets.py|\
    backend/shared/security.py|\
    backend/shared/updater.py|\
    backend/shared/breadcrumb.py|\
    backend/router/vault_kb.py|\
    backend/router/chat_context.py|\
    backend/router/chat_mcp.py|\
    backend/router/chat_builtin_tools.py|\
    backend/router/app.py|\
    backend/agent/main.py|\
    backend/agent/workspace_acl.py|\
    backend/agent/engine_config_routes.py|\
    install.sh|\
    install.ps1)
      SENSITIVE_HITS="${SENSITIVE_HITS}${f}\n"
      ;;
  esac
done <<EOF
$CHANGED
EOF

if [ -z "$SENSITIVE_HITS" ]; then
  echo "[release-gate] ✓ No security-sensitive paths modified since ${BASE_REF}."
  exit 0
fi

REVIEW_LOG="$(git log "${BASE_REF}..HEAD" --format=%B | grep -E '^[[:space:]]*Reviewed-By:[[:space:]]+.+' || true)"
if [ -n "$REVIEW_LOG" ]; then
  echo "[release-gate] ✓ Sensitive paths modified and review recorded:"
  printf '%s\n' "$REVIEW_LOG" | sed 's/^/    /'
  exit 0
fi

echo "[release-gate] BLOCKED: Security-sensitive paths changed since ${BASE_REF} without a recorded review:" >&2
printf '%b' "$SENSITIVE_HITS" | sed 's/^/    - /' >&2
echo "" >&2
echo "  Required by AGENTS.md §4 (Human / Cross-Family Stop):" >&2
echo "  Leave changes on 'dev' until a human or cross-family reviewer approves," >&2
echo "  then record a 'Reviewed-By: <name/model>' trailer before merging to 'main'." >&2
exit 1
