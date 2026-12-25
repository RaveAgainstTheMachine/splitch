#!/usr/bin/env sh
# Splitch Pre-Flight Audit & Verification Harness
# Usage:
#   ./scripts/preflight.sh [--quick]
#
# --quick skips the full dashboard vite build and headless Chromium UI E2E test.

set -eu
export PYTHONUTF8=1

QUICK=0
for arg in "$@"; do
  case "$arg" in
    --quick) QUICK=1 ;;
    *) echo "[preflight] Unknown argument: $arg" >&2; exit 1 ;;
  esac
done

REPO_ROOT="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"
cd "$REPO_ROOT"

echo "[preflight 1/5] Checking tracked files for private LAN IPs, paths, or secrets..."
python3 - <<'PY'
import re, subprocess, sys
from pathlib import Path

files = subprocess.check_output(["git", "ls-files"], text=True).splitlines()
patterns = [
    re.compile(r"-----BEGIN (?:OPENSSH|RSA|EC|DSA|PRIVATE) KEY-----"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b"),
    re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{32,}\b"),
    re.compile(r"\bxox[baprs]-[0-9]{8,}-[A-Za-z0-9-]{16,}\b"),
]
local_pat_file = Path(".preflight.local.patterns")
if local_pat_file.is_file():
    for raw in local_pat_file.read_text(encoding="utf-8").splitlines():
        line_pat = raw.strip()
        if line_pat and not line_pat.startswith("#"):
            patterns.append(re.compile(line_pat))

leaks: list[str] = []
for rel in files:
    p = Path(rel)
    if not p.is_file() or p.suffix in {".png", ".jpg", ".jpeg", ".gif", ".ico", ".woff2"}:
        continue
    try:
        text = p.read_text(encoding="utf-8")
    except Exception:
        continue
    for idx, line in enumerate(text.splitlines(), 1):
        if any(pat.search(line) for pat in patterns):
            leaks.append(f"  {rel}:{idx}: {line.strip()[:120]}")

if leaks:
    print("[preflight] ERROR: Potential private data leak in tracked files:", file=sys.stderr)
    print("\n".join(leaks), file=sys.stderr)
    sys.exit(1)
print("  ✓ 0 private data leaks across", len(files), "tracked files")

import json, tomllib
from backend.version import __version__ as py_ver, is_valid_semver

assert is_valid_semver(py_ver), f"Invalid SemVer in backend/version.py: {py_ver}"
proj_ver = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
dash_ver = json.loads(Path("dashboard/package.json").read_text(encoding="utf-8"))["version"]
if not (py_ver == proj_ver == dash_ver):
    print(
        f"[preflight] ERROR: Version drift detected: backend/version.py={py_ver}, "
        f"pyproject.toml={proj_ver}, dashboard/package.json={dash_ver}",
        file=sys.stderr,
    )
    sys.exit(1)
ul_path = Path("uv.lock")
if ul_path.is_file():
    m_ul = re.search(
        r'\[\[package\]\]\s*\nname = "splitch"\s*\nversion = "([^"]+)"',
        ul_path.read_text(encoding="utf-8"),
    )
    if m_ul and m_ul.group(1) != py_ver:
        print(
            f"[preflight] ERROR: uv.lock version drift: uv.lock={m_ul.group(1)}, "
            f"backend/version.py={py_ver}. Run ./scripts/bump-version.sh or uv lock --offline.",
            file=sys.stderr,
        )
        sys.exit(1)
print(f"  ✓ SemVer 2.0.0 parity verified: v{py_ver}")

def _parse_ver(v: str) -> tuple[int, int, int]:
    core = v.lstrip("v").split("-", 1)[0].split("+", 1)[0]
    parts = [int(x) for x in core.split(".")]
    return (parts[0], parts[1], parts[2])

tag_proc = subprocess.run(
    ["git", "describe", "--tags", "--abbrev=0", "--match", "v[0-9]*.[0-9]*.[0-9]*"],
    capture_output=True,
    text=True,
    check=False,
)
if tag_proc.returncode == 0 and tag_proc.stdout.strip():
    last_tag = tag_proc.stdout.strip()
    tag_tuple = _parse_ver(last_tag)
    cur_tuple = _parse_ver(py_ver)
    subjects = subprocess.check_output(
        ["git", "log", f"{last_tag}..HEAD", "--format=%s"], text=True
    ).splitlines()
    changed_since_tag = subprocess.check_output(
        ["git", "diff", "--name-only", f"{last_tag}..HEAD"], text=True
    ).splitlines()
    dirty_files = subprocess.check_output(
        ["git", "diff", "--name-only", "HEAD"], text=True
    ).splitlines()
    code_prefixes = ("backend/", "dashboard/src/", "install.sh", "install.ps1")
    code_changed = any(
        f.startswith(code_prefixes) for f in (*changed_since_tag, *dirty_files)
    )
    has_feat = any(re.match(r"^feat(\([^)]+\))?!?:", s) for s in subjects)
    has_breaking = any(
        re.match(r"^[a-z]+(\([^)]+\))?!:", s) or "BREAKING CHANGE" in s for s in subjects
    )
    if has_breaking and cur_tuple[0] == 0 and cur_tuple[:2] <= tag_tuple[:2]:
        print(
            f"[preflight] ERROR: Breaking change since {last_tag} requires a MINOR bump (0.x) "
            f"from v{py_ver}. Run: ./scripts/bump-version.sh minor",
            file=sys.stderr,
        )
        sys.exit(1)
    if has_breaking and cur_tuple[0] > 0 and cur_tuple[0] <= tag_tuple[0]:
        print(
            f"[preflight] ERROR: Breaking change since {last_tag} requires a MAJOR bump "
            f"from v{py_ver}. Run: ./scripts/bump-version.sh major",
            file=sys.stderr,
        )
        sys.exit(1)
    if has_feat and cur_tuple[:2] <= tag_tuple[:2]:
        print(
            f"[preflight] ERROR: Feature commit(s) since {last_tag} require a MINOR bump "
            f"(still at v{py_ver}). Run: ./scripts/bump-version.sh minor",
            file=sys.stderr,
        )
        sys.exit(1)
    if code_changed and cur_tuple <= tag_tuple:
        print(
            f"[preflight] ERROR: Code changes since {last_tag} require at least a PATCH bump "
            f"(still at v{py_ver}). Run: ./scripts/bump-version.sh patch",
            file=sys.stderr,
        )
        sys.exit(1)
    print(f"  ✓ SemVer progression verified: {last_tag} -> v{py_ver}")
PY

echo "[preflight 1b/6] Verifying docs, wiki, and splitch.example.toml parity..."
uv run --no-sync python - <<'PY'
import re, sys, tomllib
from pathlib import Path
from backend.router.config import SplitchConfig
from backend.version import __version__ as ver

raw_toml = tomllib.loads(Path("splitch.example.toml").read_text(encoding="utf-8"))
SplitchConfig.model_validate(raw_toml)

agents_txt = Path("AGENTS.md").read_text(encoding="utf-8")
if f"v{ver}" not in agents_txt:
    print(f"[preflight] ERROR: AGENTS.md does not reference current version v{ver}", file=sys.stderr)
    sys.exit(1)

changelog_txt = Path("CHANGELOG.md").read_text(encoding="utf-8")
if f"## [{ver}]" not in changelog_txt:
    print(f"[preflight] ERROR: CHANGELOG.md missing release heading '## [{ver}]'", file=sys.stderr)
    sys.exit(1)
cl_headings = re.findall(r"(?m)^## \[([^\]]+)\]", changelog_txt)
dup_headings = sorted({h for h in cl_headings if cl_headings.count(h) > 1})
if dup_headings:
    print(f"[preflight] ERROR: Duplicate CHANGELOG.md release headings: {dup_headings}", file=sys.stderr)
    sys.exit(1)

readme_txt = Path("README.md").read_text(encoding="utf-8")
stale_pins = [
    m.group(0)
    for pat in (
        r"raw\.githubusercontent\.com/RaveAgainstTheMachine/splitch/v([0-9]+\.[0-9]+\.[0-9]+)",
        r"SPLITCH_REF=v([0-9]+\.[0-9]+\.[0-9]+)",
    )
    for m in re.finditer(pat, readme_txt)
    if m.group(1) != ver
]
if stale_pins:
    print(f"[preflight] ERROR: README.md has stale release pin(s) (expected v{ver}): {stale_pins}", file=sys.stderr)
    sys.exit(1)

broken: list[str] = []
doc_files = [Path("README.md"), Path("AGENTS.md"), *sorted(Path("docs/wiki").glob("*.md"))]
link_re = re.compile(r"\[[^\]]+\]\(([^)#]+)(?:#[^)]*)?\)")
for doc in doc_files:
    text = doc.read_text(encoding="utf-8")
    for target in link_re.findall(text):
        t = target.strip()
        if not t or "://" in t or t.startswith("mailto:"):
            continue
        resolved = (doc.parent / t).resolve()
        if not resolved.exists():
            broken.append(f"  {doc}: broken link -> {t}")
if broken:
    print("[preflight] ERROR: Broken documentation link(s) detected:", file=sys.stderr)
    print("\n".join(broken), file=sys.stderr)
    sys.exit(1)

# API route & SplitchConfig parity against docs/wiki/
from backend.router.app import app as _router_app
from backend.shared.doctor_registry import DOCTOR_COMPAT_VERSION
if DOCTOR_COMPAT_VERSION != ".".join(ver.split(".")[:2]):
    print(
        f"[preflight] ERROR: DOCTOR_COMPAT_VERSION drift: {DOCTOR_COMPAT_VERSION} "
        f"!= {'.'.join(ver.split('.')[:2])} (v{ver})",
        file=sys.stderr,
    )
    sys.exit(1)
api_ref = Path("docs/wiki/API-Reference.md").read_text(encoding="utf-8")
cfg_doc = Path("docs/wiki/Configuration-and-Routing.md").read_text(encoding="utf-8")
ex_toml = Path("splitch.example.toml").read_text(encoding="utf-8")
openapi_paths = sorted(
    p for p in _router_app.openapi().get("paths", {})
    if p.startswith(("/api/", "/v1/", "/infill"))
)
missing_routes = [
    p for p in openapi_paths
    if p not in api_ref and p.split("{", 1)[0].rstrip("/") not in api_ref
]
if missing_routes:
    print("[preflight] ERROR: Undocumented router path(s) missing from docs/wiki/API-Reference.md:", file=sys.stderr)
    for mr in missing_routes:
        print(f"  {mr}", file=sys.stderr)
    sys.exit(1)

missing_cfg = []
for sec_name in ("router", "guards", "tls", "security"):
    sec_cls = type(getattr(SplitchConfig(), sec_name))
    for field in sec_cls.model_fields:
        if field not in ex_toml and field not in cfg_doc:
            missing_cfg.append(f"{sec_name}.{field}")
if missing_cfg:
    print("[preflight] ERROR: Undocumented SplitchConfig field(s):", file=sys.stderr)
    for mc in missing_cfg:
        print(f"  {mc}", file=sys.stderr)
    sys.exit(1)

print(
    f"  ✓ splitch.example.toml valid, AGENTS.md/CHANGELOG.md match v{ver}, "
    f"0 broken doc links, {len(openapi_paths)} API paths & config fields documented"
)
PY

echo "[preflight 2/6] Validating POSIX shell scripts..."
sh -n install.sh
sh -n scripts/preflight.sh
sh -n scripts/bump-version.sh
sh -n scripts/sync-wiki.sh
sh -n scripts/check-release-gate.sh
echo "  ✓ install.sh, scripts/preflight.sh, scripts/bump-version.sh, scripts/sync-wiki.sh, and scripts/check-release-gate.sh syntax valid"
python3 - <<'PY'
# install.ps1 must stay BOM-free and pure ASCII: Windows PowerShell 5.1's
# parser does not treat a UTF-8 BOM (U+FEFF) as whitespace, so a BOM glues to
# the first-line '#' comment and the whole script fails to parse (the
# "The ampersand (&) character is not allowed" cascade). Non-ASCII literals
# are likewise unsafe under 5.1's ANSI codepage fallback when piped via iex.
import sys
from pathlib import Path

ps1 = Path("install.ps1").read_bytes()
problems = []
if ps1.startswith(b"\xef\xbb\xbf"):
    problems.append("UTF-8 BOM (EF BB BF) present at byte 0")
# Report distinct non-ASCII characters (decoded as UTF-8) for a clear message.
non_ascii = sorted({c for c in ps1.decode("utf-8", "replace") if ord(c) > 0x7F})
if non_ascii:
    problems.append("non-ASCII characters: " + ", ".join(f"{c!r} (U+{ord(c):04X})" for c in non_ascii))
if problems:
    print(f"[preflight] ERROR: install.ps1 must be BOM-free pure ASCII -> {problems}", file=sys.stderr)
    raise SystemExit(1)
print("  ✓ install.ps1 is BOM-free pure ASCII (PowerShell 5.1 iex-safe)")
PY

echo "[preflight 3/6] Enforcing anti-internal-mock gate on tests/..."
python3 - <<'PY'
import re, subprocess, sys
from pathlib import Path

bad: list[str] = []
for p in sorted(Path("tests").glob("test_*.py")):
    for idx, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
        if re.search(r"\b(unittest\.mock|MagicMock|AsyncMock)\b", line):
            bad.append(f"  {p}:{idx}: forbidden unittest.mock usage: {line.strip()}")

diff_proc = subprocess.run(
    ["git", "diff", "-U0", "HEAD", "--", "tests/"],
    capture_output=True,
    text=True,
    check=False,
)
allowed_attr_re = re.compile(
    r"(?:API_KEY|API_KEY_HASH|SESSION_SECRET|AGENT_TOKEN|ROUTER_PUBLIC_KEY|"
    r"ALLOW_UNAUTH_TOOLS|WORKSPACE_ROOT|ENABLE_TOOLS|STORAGE_PATH|ENGINE_URL|_CMD_TIMEOUT_S|CMD_SANDBOX|"
    r"data_dir|trusted_proxies|login_max_attempts|login_window_s|"
    r"httpx|websockets|subprocess|socket|Path|sys|platform|asyncio\.sleep|wait_for|shutil|webbrowser)"
)
cur_file = ""
diff_lines = diff_proc.stdout.splitlines()
i = 0
while i < len(diff_lines):
    raw = diff_lines[i]
    if raw.startswith("+++ b/"):
        cur_file = raw[6:]
    elif raw.startswith("+") and not raw.startswith("+++"):
        line = raw[1:]
        if "monkeypatch.setattr(" in line:
            stmt = line
            j = i + 1
            while ")" not in stmt and j < len(diff_lines) and j < i + 6 and diff_lines[j].startswith("+"):
                stmt += " " + diff_lines[j][1:].strip()
                j += 1
            if "# allow-mock:" not in stmt and not allowed_attr_re.search(stmt):
                bad.append(f"  {cur_file}: disallowed internal mock in new test: {stmt.strip()}")
    i += 1

if bad:
    print("[preflight] ERROR: Forbidden internal mock(s) detected in tests/:", file=sys.stderr)
    print("\n".join(bad), file=sys.stderr)
    sys.exit(1)
print("  ✓ 0 forbidden internal mocks in tests/")
PY

echo "[preflight 4/6] Running Ruff linter..."
uv run --no-sync ruff check backend tests
echo "  ✓ ruff check passed"

if [ "$QUICK" = "0" ]; then
  echo "[preflight 5/6] Building frontend TypeScript & Vite bundle..."
  if grep -rnE "999px|9999px|rounded-full" dashboard/src/ >/dev/null 2>&1; then
    echo "[preflight] ERROR: Pill-shaped border-radius (999px/9999px/rounded-full) found in dashboard/src/:" >&2
    grep -rnE "999px|9999px|rounded-full" dashboard/src/ >&2
    exit 1
  fi
  HEX_HITS="$(grep -rnE '#[0-9a-fA-F]{6}\b' dashboard/src/components/ \
    --exclude='ThemeDialog.tsx' --exclude='SettingsDialog.tsx' \
    --exclude='GitGraphSection.tsx' --exclude='ArtifactPreview.tsx' \
    --exclude='SplitchLogo.tsx' --exclude-dir='settings' --exclude-dir='__tests__' || true)"
  if [ -n "$HEX_HITS" ]; then
    echo "[preflight] ERROR: Raw hardcoded hex color(s) in dashboard/src/components/ (use CSS var(--...) tokens per dashboard/DESIGN_SYSTEM.md):" >&2
    printf '%s\n' "$HEX_HITS" >&2
    exit 1
  fi
  (cd dashboard && npm test >/dev/null && npm run build >/dev/null)
  echo "  ✓ dashboard tests & build passed (0 pill shapes)"

  echo "[preflight 6/6] Running full pytest suite..."
  uv run --no-sync pytest -q
else
  echo "[preflight 5/6] Skipped dashboard build (--quick)"
  echo "[preflight 6/6] Running fast unit/API pytest suite (--quick)..."
  uv run --no-sync pytest --ignore=tests/test_ui_e2e.py -q
fi

echo "[preflight] All checks passed!"
