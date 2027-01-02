#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
GEMINI_CONFIG="${GEMINI_CONFIG_DIR:-$HOME/.gemini/config}"
CODEX_CONFIG="${CODEX_HOME:-$HOME/.codex}"
MODE="--symlink"
ON_CONFLICT="abort" # abort | backup | force
SKIP_EXTENSION=0

usage() {
  cat <<'EOF'
Usage: scripts/install.sh [options]

Options:
  --symlink         Install skills and hook as symlinks into the repo (default)
  --copy            Install skills and hook as standalone copies
  --backup          Back up any existing conflicting targets under $GEMINI_CONFIG/.backups/ before installing
  --force           Overwrite existing conflicting targets without backup
  --skip-extension  Only install skills and hook; skip building/installing the VS Code VSIX
  -h, --help        Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --symlink|--copy) MODE="$1" ;;
    --backup) ON_CONFLICT="backup" ;;
    --force) ON_CONFLICT="force" ;;
    --skip-extension) SKIP_EXTENSION=1 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done

SKILLS=(read-codex-session read-agy-session audit-codex drive-codex drive-agy ccs-panel workflow-graph project-workspace-setup)
CODEX_SKILLS=(audit-agy project-workspace-setup)
HOOKS=(notify_user.py feishu_client.py feishu_bridge.py)

resolve_path() {
  python3 -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$1"
}

is_same_target() {
  local src="$1"
  local dst="$2"
  if [[ "$MODE" == "--symlink" ]]; then
    [[ -L "$dst" ]] && [[ "$(resolve_path "$dst")" == "$(resolve_path "$src")" ]]
  else
    [[ ! -L "$dst" && -e "$dst" ]] && diff -rq --exclude=__pycache__ "$src" "$dst" >/dev/null 2>&1
  fi
}

# Pre-flight conflict check before touching anything
conflicts=()
for skill in "${SKILLS[@]}"; do
  src="$REPO_ROOT/skills/$skill"
  dst="$GEMINI_CONFIG/skills/$skill"
  if [[ -e "$dst" || -L "$dst" ]] && ! is_same_target "$src" "$dst"; then
    conflicts+=("skill:$skill|$src|$dst")
  fi
done
for hook in "${HOOKS[@]}"; do
  src="$REPO_ROOT/hooks/$hook"
  dst="$GEMINI_CONFIG/hooks/$hook"
  if [[ -e "$dst" || -L "$dst" ]] && ! is_same_target "$src" "$dst"; then
    conflicts+=("hook:$hook|$src|$dst")
  fi
done
for cskill in "${CODEX_SKILLS[@]}"; do
  src="$REPO_ROOT/codex-skills/$cskill"
  dst="$CODEX_CONFIG/skills/$cskill"
  if [[ -e "$dst" || -L "$dst" ]] && ! is_same_target "$src" "$dst"; then
    conflicts+=("codex-skill:$cskill|$src|$dst")
  fi
done

if [[ ${#conflicts[@]} -gt 0 && "$ON_CONFLICT" == "abort" ]]; then
  echo "ERROR: Refusing to overwrite existing targets in $GEMINI_CONFIG:" >&2
  for entry in "${conflicts[@]}"; do
    IFS='|' read -r label src dst <<< "$entry"
    echo "  - $label -> $dst" >&2
    if [[ -e "$dst" && ! -L "$dst" ]]; then
      if diff -rq --exclude=__pycache__ "$src" "$dst" >/dev/null 2>&1; then
        echo "      (identical contents, currently a standalone copy rather than a symlink)" >&2
      else
        echo "      (LOCAL DIFFERENCES DETECTED! Inspect with: diff -ru --exclude=__pycache__ \"$src\" \"$dst\")" >&2
      fi
    elif [[ -L "$dst" ]]; then
      echo "      (currently symlinked to $(readlink "$dst"))" >&2
    fi
  done
  echo "" >&2
  echo "Re-run with --backup to move existing targets safely into $GEMINI_CONFIG/.backups/ before installing," >&2
  echo "or --force to overwrite them directly." >&2
  exit 1
fi

BACKUP_ROOT=""
if [[ ${#conflicts[@]} -gt 0 && "$ON_CONFLICT" == "backup" ]]; then
  BACKUP_ROOT="$GEMINI_CONFIG/.backups/agenta-graph-$(date +%Y%m%d-%H%M%S)"
  mkdir -p "$BACKUP_ROOT/skills" "$BACKUP_ROOT/hooks" "$BACKUP_ROOT/codex-skills"
  echo "==> Backing up existing targets to $BACKUP_ROOT"
fi

install_item() {
  local kind="$1" # skills | hooks
  local name="$2"
  local src="$3"
  local dst="$4"

  if is_same_target "$src" "$dst"; then
    echo "  $kind/$name -> $dst (already up to date)"
    return
  fi

  if [[ -e "$dst" || -L "$dst" ]]; then
    if [[ "$ON_CONFLICT" == "backup" ]]; then
      mv "$dst" "$BACKUP_ROOT/$kind/$name"
    else
      rm -rf "$dst"
    fi
  fi

  if [[ "$MODE" == "--copy" ]]; then
    cp -R "$src" "$dst"
  else
    ln -s "$src" "$dst"
  fi
  echo "  $kind/$name -> $dst"
}

echo "==> Installing agenta-graph skills and hooks into $GEMINI_CONFIG and $CODEX_CONFIG ($MODE)"
mkdir -p "$GEMINI_CONFIG/skills" "$GEMINI_CONFIG/hooks" "$CODEX_CONFIG/skills"

for skill in "${SKILLS[@]}"; do
  install_item "skills" "$skill" "$REPO_ROOT/skills/$skill" "$GEMINI_CONFIG/skills/$skill"
done

for cskill in "${CODEX_SKILLS[@]}"; do
  install_item "codex-skills" "$cskill" "$REPO_ROOT/codex-skills/$cskill" "$CODEX_CONFIG/skills/$cskill"
done

for hook in "${HOOKS[@]}"; do
  install_item "hooks" "$hook" "$REPO_ROOT/hooks/$hook" "$GEMINI_CONFIG/hooks/$hook"
done

if [[ ! -f "$GEMINI_CONFIG/notify.json" ]]; then
  (umask 077; cp "$REPO_ROOT/hooks/notify.example.json" "$GEMINI_CONFIG/notify.json")
  echo "  config: created $GEMINI_CONFIG/notify.json from example"
fi
chmod 600 "$GEMINI_CONFIG/notify.json"

if [[ "$SKIP_EXTENSION" -eq 1 ]]; then
  echo "==> Done (--skip-extension set)."
  exit 0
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
