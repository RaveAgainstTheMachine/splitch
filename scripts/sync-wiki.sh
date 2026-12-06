#!/usr/bin/env sh
# Sync docs/wiki/*.md to the GitHub Wiki repository (splitch.wiki.git).
set -eu

WIKI_URL="${1:-git@github.com:RaveAgainstTheMachine/splitch.wiki.git}"
SRC_DIR="${SRC_DIR:-docs/wiki}"

if [ ! -d "$SRC_DIR" ]; then
  echo "[sync-wiki] ERROR: source directory '$SRC_DIR' not found." >&2
  exit 1
fi

TMP_DIR="$(mktemp -d)"
cleanup() {
  rm -rf "$TMP_DIR"
}
trap cleanup EXIT INT TERM

echo "[sync-wiki] Cloning $WIKI_URL..."
if ! git clone --depth 1 "$WIKI_URL" "$TMP_DIR/wiki" 2>/dev/null; then
  echo "[sync-wiki] ERROR: Could not clone $WIKI_URL." >&2
  echo "[sync-wiki] Hint: Ensure GitHub Wiki is initialized once via Wiki -> Create the first page." >&2
  exit 1
fi

cp "$SRC_DIR"/*.md "$TMP_DIR/wiki/"
cd "$TMP_DIR/wiki"
git add *.md
if git diff --cached --quiet; then
  echo "[sync-wiki] Wiki is already up to date."
  exit 0
fi

git commit -m "docs: sync docs/wiki from main"
git push origin HEAD:master
echo "[sync-wiki] Synced $(ls -1 *.md | wc -l | tr -d ' ') wiki pages to $WIKI_URL."
