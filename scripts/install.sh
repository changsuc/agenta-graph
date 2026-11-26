#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
GEMINI_CONFIG="${GEMINI_CONFIG_DIR:-$HOME/.gemini/config}"
MODE="${1:---symlink}" # --symlink (default) or --copy

echo "==> Installing agenta-graph skills and hooks into $GEMINI_CONFIG ($MODE)"
mkdir -p "$GEMINI_CONFIG/skills" "$GEMINI_CONFIG/hooks"

for skill in read-codex-session audit-codex drive-codex workflow-graph; do
  src="$REPO_ROOT/skills/$skill"
  dst="$GEMINI_CONFIG/skills/$skill"
  rm -rf "$dst"
  if [[ "$MODE" == "--copy" ]]; then
    cp -R "$src" "$dst"
  else
    ln -s "$src" "$dst"
  fi
  echo "  skill: $skill -> $dst"
done

hook_src="$REPO_ROOT/hooks/notify_user.py"
hook_dst="$GEMINI_CONFIG/hooks/notify_user.py"
rm -f "$hook_dst"
if [[ "$MODE" == "--copy" ]]; then
  cp "$hook_src" "$hook_dst"
else
  ln -s "$hook_src" "$hook_dst"
fi
chmod +x "$hook_src"
echo "  hook:  notify_user.py -> $hook_dst"

if [[ ! -f "$GEMINI_CONFIG/notify.json" ]]; then
  cp "$REPO_ROOT/hooks/notify.example.json" "$GEMINI_CONFIG/notify.json"
  echo "  config: created $GEMINI_CONFIG/notify.json from example"
fi

echo "==> Building and packaging VS Code extension"
cd "$REPO_ROOT/extension"
npm install
npm run compile
npx --yes @vscode/vsce@4.1.1 package --no-dependencies --allow-missing-repository

VSIX="$(ls -t "$REPO_ROOT"/extension/*.vsix | head -n 1)"
CODE_BIN="$(command -v code || echo "/Applications/Visual Studio Code.app/Contents/Resources/app/bin/code")"
if [[ -x "$CODE_BIN" ]]; then
  "$CODE_BIN" --install-extension "$VSIX" --force
  echo "==> Installed $VSIX into VS Code. Reload VS Code to activate."
else
  echo "==> Packaged $VSIX (install manually via VS Code 'Install from VSIX...')."
fi
