#!/usr/bin/env bash
# Installs the Claude session dashboard. Safe to run again: it updates in place.
#   ./setup.sh               install or update
#   ./setup.sh --uninstall   remove everything this script added (never your sessions)
set -euo pipefail

REPO_RAW="https://raw.githubusercontent.com/Hitarthbhatt/claude-session-dashboard/${REF:-main}"
CLAUDE_DIR="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"
APP_DIR="$CLAUDE_DIR/session-dashboard"
COMMAND_FILE="$CLAUDE_DIR/commands/session.md"
BIN_DIR="$HOME/.local/bin"
BIN="$BIN_DIR/claude-sessions"
BEGIN="# >>> claude session dashboard >>>"
END="# <<< claude session dashboard <<<"
MARK="claude-session-dashboard"

say()  { printf '  \033[32m✓\033[0m %s\n' "$*"; }
warn() { printf '  \033[33m!\033[0m %s\n' "$*"; }
die()  { printf '  \033[31m✗\033[0m %s\n' "$*" >&2; exit 1; }

rc_file() {
  case "$(basename "${SHELL:-sh}")" in
    zsh)  echo "${ZDOTDIR:-$HOME}/.zshrc" ;;
    bash) if [ "$(uname)" = Darwin ] && [ ! -f "$HOME/.bashrc" ]; then echo "$HOME/.bash_profile"; else echo "$HOME/.bashrc"; fi ;;
    fish) echo "${XDG_CONFIG_HOME:-$HOME/.config}/fish/config.fish" ;;
    *)    echo "" ;;
  esac
}

# Remove our block from an rc file. Writes through symlinks so dotfile setups survive.
strip_block() {
  local rc="$1" tmp
  grep -qF "$BEGIN" "$rc" 2>/dev/null || return 0
  grep -qF "$END" "$rc" || die "$rc has a start marker but no end marker. Please fix it by hand."
  tmp="$(mktemp)"
  awk -v b="$BEGIN" -v e="$END" '$0==b{skip=1} !skip{print} $0==e{skip=0}' "$rc" > "$tmp"
  cat "$tmp" > "$rc"
  rm -f "$tmp"
}

backup() { if [ -f "$1" ]; then cp "$1" "$1.bak-$(date +%Y%m%d%H%M%S)"; fi; }

uninstall() {
  local rc; rc="$(rc_file)"
  if [ -n "$rc" ] && grep -qF "$BEGIN" "$rc" 2>/dev/null; then
    backup "$rc"; strip_block "$rc"; say "Removed shell function from $rc"
  fi
  if grep -qF "$MARK" "$COMMAND_FILE" 2>/dev/null; then rm -f "$COMMAND_FILE"; say "Removed /session"; fi
  if grep -qF "$MARK" "$BIN" 2>/dev/null; then rm -f "$BIN"; say "Removed $BIN"; fi
  rm -f "$APP_DIR/sessions_tui.py" "$APP_DIR/cache.json" "$APP_DIR/state.json"
  rm -rf "$APP_DIR/__pycache__"
  rmdir "$APP_DIR" 2>/dev/null || true
  say "Uninstalled. Your Claude sessions were not touched."
}

install() {
  local py="" c src tmp rc q_app q_py
  for c in python3 /opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3; do
    if "$c" -c 'import sys, curses; sys.exit(sys.version_info < (3, 8))' 2>/dev/null; then
      py="$(command -v "$c")"; break
    fi
  done
  [ -n "$py" ] || die "Python 3.8+ with curses is required."
  say "Python: $py"
  command -v claude >/dev/null 2>&1 || warn "claude is not on your PATH yet. Install Claude Code to open sessions."

  # 1. The dashboard: from this clone, or downloaded when piped from curl
  mkdir -p "$APP_DIR" "$BIN_DIR" "$(dirname "$COMMAND_FILE")"
  src=""
  if [ -n "${BASH_SOURCE[0]:-}" ] && [ -f "$(dirname "${BASH_SOURCE[0]}")/sessions_tui.py" ]; then
    src="$(dirname "${BASH_SOURCE[0]}")/sessions_tui.py"
  fi
  tmp="$(mktemp)"
  if [ -n "$src" ]; then cp "$src" "$tmp"; else curl -fsSL "$REPO_RAW/sessions_tui.py" -o "$tmp"; fi
  "$py" "$tmp" --version >/dev/null || die "The dashboard file did not run. Nothing was installed."
  cp "$tmp" "$APP_DIR/sessions_tui.py"; rm -f "$tmp"
  chmod 755 "$APP_DIR/sessions_tui.py"
  say "Dashboard: $APP_DIR/sessions_tui.py"

  # 2. Standalone command
  printf -v q_py '%q' "$py"; printf -v q_app '%q' "$APP_DIR/sessions_tui.py"
  if [ -e "$BIN" ] && ! grep -qF "$MARK" "$BIN"; then
    die "$BIN already exists and is not ours. Move it away and run setup again."
  fi
  printf '#!/usr/bin/env bash\n# %s\nexec %s %s "$@"\n' "$MARK" "$q_py" "$q_app" > "$BIN"
  chmod 755 "$BIN"
  say "Command: $BIN"

  # 3. /session inside Claude Code (only runs when you type it)
  if [ -f "$COMMAND_FILE" ] && ! grep -qF "$MARK" "$COMMAND_FILE"; then
    warn "$COMMAND_FILE already exists and is not ours. Skipped /session."
  else
    cat > "$COMMAND_FILE" <<CMD
---
description: Open the session dashboard in a new terminal
disable-model-invocation: true
allowed-tools: Bash("$BIN" --launch)
---
<!-- $MARK -->
!\`"$BIN" --launch\`

Repeat the line above to the user and stop. Do not use any tools.
CMD
    say "Slash command: /session"
  fi

  # 4. claude --session
  rc="$(rc_file)"
  if [ -z "$rc" ]; then
    warn "Unknown shell. Use $BIN instead of claude --session."
  else
    mkdir -p "$(dirname "$rc")"
    if grep -qE '^[[:space:]]*alias claude=' "$rc" 2>/dev/null; then
      warn "$rc has an alias named claude, which hides claude --session. Use claude-sessions instead."
    else
      backup "$rc"; touch "$rc"; strip_block "$rc"
      if [ -s "$rc" ] && [ -n "$(tail -c1 "$rc")" ]; then echo >> "$rc"; fi
      if [ "$(basename "$SHELL")" = fish ]; then
        cat >> "$rc" <<RC
$BEGIN
function claude
  if contains -- "\$argv[1]" --session --sessions
    "$BIN" \$argv[2..-1]
  else
    command claude \$argv
  end
end
$END
RC
      else
        cat >> "$rc" <<RC
$BEGIN
claude() {
  if [ "\${1:-}" = "--session" ] || [ "\${1:-}" = "--sessions" ]; then
    shift
    "$BIN" "\$@"
  else
    command claude "\$@"
  fi
}
$END
RC
      fi
      say "Shell function added to $rc (backup saved next to it)"
    fi
  fi

  printf '\n  Done. Open a new terminal, then run:  claude --session\n'
  printf '  Inside Claude Code (restart it first):  /session\n\n'
}

case "${1:-}" in
  "")          install ;;
  --uninstall) uninstall ;;
  *)           die "Unknown option: $1 (use --uninstall or nothing)" ;;
esac
