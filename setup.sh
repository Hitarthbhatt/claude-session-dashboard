#!/usr/bin/env bash
# Installs the Claude session dashboard. Safe to run again: it updates in place.
#   ./setup.sh               install or update
#   ./setup.sh --uninstall   remove everything this script added (never your sessions)
# Everything is checked first. If something is wrong, nothing is changed.
if [ -z "${BASH_VERSION:-}" ]; then echo "Please run this with bash: bash setup.sh" >&2; exit 1; fi
set -euo pipefail

REPO_RAW="https://raw.githubusercontent.com/Hitarthbhatt/claude-session-dashboard/${REF:-main}"
BIN_DIR="$HOME/.local/bin"
BIN="$BIN_DIR/claude-sessions"
BEGIN="# >>> claude session dashboard >>>"
END="# <<< claude session dashboard <<<"
BEGIN2="# >>> claude session dashboard (login) >>>"
END2="# <<< claude session dashboard (login) <<<"
MARK="claude-session-dashboard"

say()  { printf '  \033[32m✓\033[0m %s\n' "$*"; }
warn() { printf '  \033[33m!\033[0m %s\n' "$*"; }
die()  { printf '  \033[31m✗\033[0m %s\n' "$*" >&2; exit 1; }

TMPS=""
cleanup() { local f; for f in $TMPS; do rm -f "$f"; done; }
trap cleanup EXIT
NEWTMP=""
newtmp() { NEWTMP="$(mktemp)"; TMPS="$TMPS $NEWTMP"; }  # sets NEWTMP (not run in a subshell, so cleanup sees it)

set_dirs() {
  CLAUDE_DIR="${1:-$HOME/.claude}"
  case "$CLAUDE_DIR" in /*) ;; *) CLAUDE_DIR="$PWD/$CLAUDE_DIR" ;; esac
  APP_DIR="$CLAUDE_DIR/session-dashboard"
  COMMAND_FILE="$CLAUDE_DIR/commands/session.md"
}
set_dirs "${CLAUDE_CONFIG_DIR:-}"

# ---- quoting for generated shell code
sq()      { printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")"; }
fish_sq() { printf "'%s'" "$(printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e "s/'/\\\\'/g")"; }

dq() { printf '%s' "$1" | sed -e 's/[\\"$`]/\\&/g'; }  # for use inside double quotes

shell_name() { local s="${SHELL:-}"; s="${s##*/}"; printf '%s' "${s#-}"; }

# ---- marker blocks in rc files
# Prints none, ok (exactly one start line before exactly one end line) or broken.
block_state() {
  [ -f "$1" ] || { echo none; return 0; }
  awk -v b="$2" -v e="$3" '
    $0 == b { eb++; if (!bl) bl = NR }  $0 == e { ee++; if (!el) el = NR }
    END { if (!eb && !ee) print "none";
          else if (eb == 1 && ee == 1 && bl < el) print "ok";
          else print "broken" }' "$1"
}

without_block() { awk -v b="$2" -v e="$3" '$0==b{skip=1} !skip{print} $0==e{skip=0}' "$1"; }

# Whether we can write to a file, or create it (and its folders)
can_write() {
  local p="$1"
  if [ -L "$p" ] && [ ! -e "$p" ]; then return 1; fi
  if [ -e "$p" ]; then [ -w "$p" ] && [ -f "$p" ]; return; fi
  p="$(dirname "$p")"
  while [ ! -e "$p" ] && [ "$p" != / ] && [ "$p" != . ]; do p="$(dirname "$p")"; done
  [ -d "$p" ] && [ -w "$p" ]
}

# ---- where the claude function goes
RC=""; KIND=""; LOGIN=""
plan_shell() {
  local z="${ZDOTDIR:-$HOME}" f
  case "$(shell_name)" in
    zsh)  RC="$z/.zshrc"; KIND=posix ;;
    bash) RC="$HOME/.bashrc"; KIND=posix
          # Login shells (every macOS terminal tab) read only the first of these, so make sure it loads .bashrc
          for f in "$HOME/.bash_profile" "$HOME/.bash_login" "$HOME/.profile"; do
            if [ -e "$f" ]; then LOGIN="$f"; break; fi
          done
          if [ -z "$LOGIN" ]; then LOGIN="$HOME/.bash_profile"; fi
          if [ -n "$LOGIN" ] && [ -f "$LOGIN" ] && grep -v '^[[:space:]]*#' "$LOGIN" | grep -q 'bashrc' \
             && [ "$(block_state "$LOGIN" "$BEGIN2" "$END2")" = none ]; then LOGIN=""; fi ;;
    fish) RC="${XDG_CONFIG_HOME:-$HOME/.config}/fish/config.fish"; KIND=fish ;;
    *)    RC=""; KIND="" ;;
  esac
}

block_text() {
  if [ "$KIND" = fish ]; then
    cat <<RCF
$BEGIN
set -g _csd_bin $(fish_sq "$BIN")
if not set -q _csd_loaded
  set -g _csd_loaded 1
  if functions -q claude
    functions -c claude _csd_prev_claude
  end
end
function claude
  if contains -- "\$argv[1]" --session --sessions
    \$_csd_bin \$argv[2..-1]
  else if functions -q _csd_prev_claude
    _csd_prev_claude \$argv
  else
    command claude \$argv
  end
end
$END
RCF
  else
    cat <<RCP
$BEGIN
_csd_bin=$(sq "$BIN")
if _csd_a=\$(alias claude 2>/dev/null); then
  _csd_a=\${_csd_a#alias }
  eval "_csd_pre=\${_csd_a#claude=}"
  unalias claude 2>/dev/null
fi
unset _csd_a
if ! typeset -f claude >/dev/null 2>&1; then
  eval 'claude() {
  if [ "\${1:-}" = "--session" ] || [ "\${1:-}" = "--sessions" ]; then
    shift
    "\$_csd_bin" "\$@"
  elif [ -n "\${_csd_pre:-}" ] && [ -z "\${_csd_busy:-}" ]; then
    _csd_busy=1
    eval "\$_csd_pre \\"\\\$@\\""
    _csd_rc=\$?
    unset _csd_busy
    return \$_csd_rc
  else
    command claude "\$@"
  fi
}'
fi
$END
RCP
  fi
}

login_block_text() {
  printf '%s\n%s\n%s\n' "$BEGIN2" '[ -f "$HOME/.bashrc" ] && . "$HOME/.bashrc"' "$END2"
}

# Is there a claude function that is not ours, in the user's own interactive shell?
foreign_function() {
  local sh out pid wd text
  sh="$(command -v "$(shell_name)" 2>/dev/null)" || return 1
  newtmp; out="$NEWTMP"
  "$sh" -i -c 'typeset -f claude' </dev/null >"$out" 2>/dev/null &
  pid=$!
  ( sleep 5; kill "$pid" 2>/dev/null ) >/dev/null 2>&1 &
  wd=$!
  wait "$pid" 2>/dev/null || true
  kill "$wd" 2>/dev/null || true
  text="$(cat "$out" 2>/dev/null || true)"
  [ -n "$text" ] && ! printf '%s' "$text" | grep -q '_csd_bin'
}

backup_once() { if [ -f "$1" ] && [ ! -e "$1.claude-sessions.bak" ]; then cp -p "$1" "$1.claude-sessions.bak" 2>/dev/null || cp "$1" "$1.claude-sessions.bak"; fi; }

# put_block FILE BEGIN END TEXT_FUNCTION : add or refresh our block, touching nothing else
put_block() {
  local rc="$1" b="$2" e="$3" fn="$4" new
  newtmp; new="$NEWTMP"
  if [ -f "$rc" ]; then
    if [ "$(block_state "$rc" "$b" "$e")" = ok ]; then without_block "$rc" "$b" "$e" > "$new"; else cat "$rc" > "$new"; fi
  fi
  if [ -s "$new" ] && [ -n "$(tail -c1 "$new")" ]; then echo >> "$new"; fi
  "$fn" >> "$new"
  if [ -f "$rc" ] && cmp -s "$new" "$rc"; then return 0; fi
  mkdir -p "$(dirname "$rc")"
  backup_once "$rc"
  cat "$new" > "$rc"  # writes through symlinks, keeps permissions
  return 0
}

# take_block FILE BEGIN END : remove our block. Returns 2 if the markers are damaged (file left alone)
take_block() {
  local rc="$1" st new
  st="$(block_state "$rc" "$2" "$3")"
  case "$st" in
    none) return 0 ;;
    broken) return 2 ;;
  esac
  [ -w "$rc" ] || return 3
  newtmp; new="$NEWTMP"
  without_block "$rc" "$2" "$3" > "$new"
  cat "$new" > "$rc"
  say "Removed our shell lines from $rc"
  # the copy made at install time is no longer needed when the file is back to what it was
  if [ -f "$rc.claude-sessions.bak" ] && cmp -s "$rc" "$rc.claude-sessions.bak"; then rm -f "$rc.claude-sessions.bak"; fi
  [ -s "$rc" ] || rm -f "$rc"  # nothing left: we created it, or it only held our lines
  return 0
}

# ---------------------------------------------------------------- uninstall
uninstall() {
  local f rc bad=0 z="${ZDOTDIR:-$HOME}" d r
  # a custom config folder chosen at install time is remembered by the command we installed
  if [ -z "${CLAUDE_CONFIG_DIR:-}" ] && [ -f "$BIN" ] && grep -qF "$MARK" "$BIN"; then
    d="$(sed -n 's/^# config-dir: //p' "$BIN" | head -1)"
    [ -n "$d" ] && set_dirs "$d"
  fi
  for f in "$z/.zshrc" "$HOME/.zshrc" "$HOME/.bashrc" "$HOME/.bash_profile" "$HOME/.bash_login" "$HOME/.profile" \
           "${XDG_CONFIG_HOME:-$HOME/.config}/fish/config.fish"; do
    [ -f "$f" ] || continue
    for r in 1 2; do
      if [ "$r" = 1 ]; then set -- "$BEGIN" "$END"; else set -- "$BEGIN2" "$END2"; fi
      rc=0; take_block "$f" "$1" "$2" || rc=$?
      case "$rc" in
        0) if grep -qF "$1" "$f" 2>/dev/null; then :; fi ;;
        2) warn "$f has damaged claude session dashboard markers. Left it unchanged: remove those lines by hand."; bad=1 ;;
        *) warn "$f is not writable. Left it unchanged."; bad=1 ;;
      esac
    done
  done
  if grep -qF "$MARK" "$COMMAND_FILE" 2>/dev/null; then rm -f "$COMMAND_FILE"; say "Removed /session"; fi
  if grep -qF "$MARK" "$BIN" 2>/dev/null; then rm -f "$BIN"; say "Removed $BIN"; fi
  rm -f "$APP_DIR/sessions_tui.py" "$APP_DIR/cache.json" "$APP_DIR/state.json"
  rm -rf "$APP_DIR/__pycache__"
  rmdir "$APP_DIR" "$(dirname "$COMMAND_FILE")" "$BIN_DIR" "$HOME/.local" "$CLAUDE_DIR" 2>/dev/null || true
  if [ "$bad" = 1 ]; then die "Some files could not be cleaned (see above). Your Claude sessions were not touched."; fi
  say "Uninstalled. Your Claude sessions were not touched."
}

# ---------------------------------------------------------------- install
find_python() {
  local c p
  for c in python3 /opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3; do
    p="$(command -v "$c" 2>/dev/null)" || continue
    # not a virtualenv or conda environment: they can disappear
    if "$p" -c 'import sys, curses; sys.exit(sys.version_info < (3, 8) or sys.prefix != getattr(sys, "base_prefix", sys.prefix))' 2>/dev/null; then
      case "$p" in "${VIRTUAL_ENV:-/nonexistent-venv}"/*|"${CONDA_PREFIX:-/nonexistent-conda}"/*) continue ;; esac
      printf '%s' "$p"; return 0
    fi
  done
  return 1
}

install() {
  local py src tmp q_py q_app fn_ok=1 problems="" st own_cmd=1

  # ---- 1. check everything before changing anything
  py="$(find_python)" || die "Python 3.8+ with curses is required (virtualenv pythons are skipped). Nothing was changed."
  if [ -e "$BIN" ] && ! grep -qF "$MARK" "$BIN" 2>/dev/null; then
    die "$BIN already exists and is not ours. Move it away and run setup again. Nothing was changed."
  fi
  if [ -d "$BIN" ]; then die "$BIN is a folder. Nothing was changed."; fi
  if [ -e "$BIN" ] && [ ! -w "$BIN" ]; then die "$BIN is not writable. Nothing was changed."; fi
  if [ -e "$APP_DIR/sessions_tui.py" ] && [ ! -w "$APP_DIR/sessions_tui.py" ]; then die "$APP_DIR/sessions_tui.py is not writable. Nothing was changed."; fi
  for d in "$APP_DIR" "$BIN_DIR" "$(dirname "$COMMAND_FILE")"; do
    p="$d"; while [ ! -e "$p" ] && [ "$p" != / ]; do p="$(dirname "$p")"; done
    [ -d "$p" ] && [ -w "$p" ] || die "Cannot create or write $d. Nothing was changed."
  done
  if [ -f "$COMMAND_FILE" ] && grep -qF "$MARK" "$COMMAND_FILE" && [ ! -w "$COMMAND_FILE" ]; then
    die "$COMMAND_FILE is not writable. Nothing was changed."
  fi
  plan_shell
  if [ -n "$RC" ]; then
    st="$(block_state "$RC" "$BEGIN" "$END")"
    [ "$st" != broken ] || die "$RC has damaged claude session dashboard markers (they must be one start line followed by one end line, exactly as we wrote them). Fix or remove those lines by hand. Nothing was changed."
    can_write "$RC" || die "$RC cannot be written to (read-only, or a broken link). Nothing was changed."
    if [ -n "$LOGIN" ]; then
      [ "$(block_state "$LOGIN" "$BEGIN2" "$END2")" != broken ] || die "$LOGIN has damaged claude session dashboard markers. Fix them by hand. Nothing was changed."
      can_write "$LOGIN" || die "$LOGIN cannot be written to. Nothing was changed."
    fi
    # a claude function of your own: leave it alone
    local rest; newtmp; rest="$NEWTMP"
    if [ -f "$RC" ]; then
      if [ "$st" = ok ]; then without_block "$RC" "$BEGIN" "$END" > "$rest"; else cat "$RC" > "$rest"; fi
    fi
    if grep -Eq '^[[:space:]]*(function[[:space:]]+claude([[:space:]]|\(|\{|$)|claude[[:space:]]*\(\))' "$rest" 2>/dev/null; then
      fn_ok=0
    elif [ "$KIND" = posix ] && foreign_function; then
      fn_ok=0
    fi
  fi

  # ---- 2. the dashboard: from this clone, or downloaded when piped from curl
  say "Python: $py"
  command -v claude >/dev/null 2>&1 || warn "claude is not on your PATH yet. Install Claude Code to open sessions."
  src=""
  if [ -n "${BASH_SOURCE[0]:-}" ] && [ -f "$(dirname "${BASH_SOURCE[0]}")/sessions_tui.py" ]; then
    src="$(dirname "${BASH_SOURCE[0]}")/sessions_tui.py"
  fi
  newtmp; tmp="$NEWTMP"
  if [ -n "$src" ]; then cp "$src" "$tmp"; else curl -fsSL "$REPO_RAW/sessions_tui.py" -o "$tmp" || die "Download failed. Nothing was changed."; fi
  "$py" "$tmp" --version >/dev/null || die "The dashboard file did not run. Nothing was changed."

  # ---- 3. install
  mkdir -p "$APP_DIR" "$BIN_DIR" "$(dirname "$COMMAND_FILE")"
  cp "$tmp" "$APP_DIR/sessions_tui.py"
  chmod 755 "$APP_DIR/sessions_tui.py"
  say "Dashboard: $APP_DIR/sessions_tui.py"

  printf -v q_py '%q' "$py"; printf -v q_app '%q' "$APP_DIR/sessions_tui.py"
  newtmp; tmp="$NEWTMP"
  {
    printf '#!/usr/bin/env bash\n# %s\n' "$MARK"
    if [ -n "${CLAUDE_CONFIG_DIR:-}" ]; then
      printf '# config-dir: %s\n: ${CLAUDE_CONFIG_DIR:=%q}\nexport CLAUDE_CONFIG_DIR\n' "$CLAUDE_DIR" "$CLAUDE_DIR"
    fi
    printf 'exec %s %s "$@"\n' "$q_py" "$q_app"
  } > "$tmp"
  chmod 755 "$tmp"
  cat "$tmp" > "$BIN"
  chmod 755 "$BIN"
  say "Command: $BIN"

  if [ -f "$COMMAND_FILE" ] && ! grep -qF "$MARK" "$COMMAND_FILE"; then
    warn "$COMMAND_FILE already exists and is not ours. Skipped /session."
  else
    cat > "$COMMAND_FILE" <<CMD
---
description: Open the session dashboard in a new terminal
disable-model-invocation: true
allowed-tools: Bash("$(dq "$BIN")" --launch)
---
<!-- $MARK -->
!\`"$(dq "$BIN")" --launch\`

Repeat the line above to the user and stop. Do not use any tools.
CMD
    say "Slash command: /session"
  fi

  # ---- 4. claude --session
  if [ -z "$RC" ]; then
    warn "Unknown shell (${SHELL:-not set}). Use claude-sessions instead of claude --session."
    fn_ok=0
  elif [ "$fn_ok" = 0 ]; then
    warn "You already define a claude function in your shell. Left it alone. Use claude-sessions instead of claude --session."
  else
    put_block "$RC" "$BEGIN" "$END" block_text
    say "Shell function added to $RC"
    if [ -n "$LOGIN" ]; then
      put_block "$LOGIN" "$BEGIN2" "$END2" login_block_text
      say "Login shells now load .bashrc (via $LOGIN)"
    fi
  fi

  case ":$PATH:" in
    *":$BIN_DIR:"*) ;;
    *) warn "$BIN_DIR is not on your PATH. Add it, or use the full path $BIN." ;;
  esac
  if [ "$fn_ok" = 1 ]; then
    printf '\n  Done. Open a new terminal, then run:  claude --session\n'
  else
    printf '\n  Done. Run:  claude-sessions\n'
  fi
  printf '  Inside Claude Code (restart it first):  /session\n\n'
}

case "${1:-}" in
  "")          install ;;
  --uninstall) uninstall ;;
  *)           die "Unknown option: $1 (use --uninstall or nothing)" ;;
esac
