#!/usr/bin/env bash
# Installs the Claude session dashboard. Safe to run again: it updates in place.
#   ./setup.sh               install or update
#   ./setup.sh --uninstall   remove everything this script added (never your sessions)
set -euo pipefail

REPO_RAW="https://raw.githubusercontent.com/Hitarthbhatt/claude-session-dashboard/${REF:-main}"
BIN_DIR="$HOME/.local/bin"
BIN="$BIN_DIR/claude-sessions"
BEGIN="# >>> claude session dashboard >>>"
END="# <<< claude session dashboard <<<"
BEGIN2="# >>> claude session dashboard login >>>"
END2="# <<< claude session dashboard login <<<"
MARK="claude-session-dashboard"
CUSTOM_DIR=""
PLUGIN="session-dashboard"
MARKETPLACE="${CS_MARKETPLACE:-Hitarthbhatt/claude-session-dashboard}"

# claude, pointed at the same config folder as the rest of the install
plugin_claude() {
  if [ -n "$CUSTOM_DIR" ]; then CLAUDE_CONFIG_DIR="$CLAUDE_DIR" claude "$@"; else claude "$@"; fi
}

say()  { printf '  \033[32m✓\033[0m %s\n' "$*"; }
warn() { printf '  \033[33m!\033[0m %s\n' "$*"; }
die()  { printf '  \033[31m✗\033[0m %s\n' "$*" >&2; exit 1; }

# Absolute path to the Claude config folder (a relative CLAUDE_CONFIG_DIR is resolved now).
resolve_dir() {
  case "$1" in
    "~")   printf '%s' "$HOME" ;;
    "~/"*) printf '%s' "$HOME/${1#\~/}" ;;
    /*)    printf '%s' "$1" ;;
    *)     printf '%s' "$PWD/$1" ;;
  esac
}

# Shell-safe single quoting for bash and zsh (and sh)
q_sh() { printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")"; }
# ... and for fish, where backslash and quote are escaped inside single quotes
q_fish() { printf "'%s'" "$(printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e "s/'/\\\\'/g")"; }

# Every file that could hold our shell function
rc_candidates() {
  printf '%s\n' "${ZDOTDIR:-$HOME}/.zshrc" "$HOME/.zshrc" "$HOME/.bashrc" "$HOME/.bash_profile" \
    "$HOME/.bash_login" "$HOME/.profile" "${XDG_CONFIG_HOME:-$HOME/.config}/fish/config.fish"
}

# First login file bash reads (bash does not read the later ones when an earlier one exists)
bash_login_file() {
  local f
  for f in "$HOME/.bash_profile" "$HOME/.bash_login" "$HOME/.profile"; do
    if [ -f "$f" ]; then printf '%s' "$f"; return; fi
  done
}

# Where the claude function goes for the current shell. Prints nothing for an unknown shell.
rc_file() {
  local f
  case "$(basename "${SHELL:-sh}")" in
    zsh)  echo "${ZDOTDIR:-$HOME}/.zshrc" ;;
    bash) if [ "$(uname)" = Darwin ] && [ ! -f "$HOME/.bashrc" ]; then
            f="$(bash_login_file)"; echo "${f:-$HOME/.bash_profile}"
          else echo "$HOME/.bashrc"; fi ;;
    fish) echo "${XDG_CONFIG_HOME:-$HOME/.config}/fish/config.fish" ;;
    *)    echo "" ;;
  esac
}

# block_state FILE BEGIN END -> none | ok | broken
# ok means exactly one start line and one end line, in that order, each exactly our marker.
block_state() {
  [ -f "$1" ] || { echo none; return; }
  LC_ALL=C awk -v b="$2" -v e="$3" '
    index($0, b) { nb++; if ($0 != b || st != 0) bad = 1; st = 1; next }
    index($0, e) { ne++; if ($0 != e || st != 1) bad = 1; st = 0; next }
    END { if (bad || nb != ne || st != 0 || nb > 1) print "broken"; else if (nb == 1) print "ok"; else print "none" }
  ' "$1"
}

# Remove our block (only when it is exactly one well-formed pair). Writes through symlinks.
strip_block() {
  local rc="$1" b="$2" e="$3" tmp first last
  [ "$(block_state "$rc" "$b" "$e")" = ok ] || return 0
  # cut by line number: head and tail copy every byte as it is
  first="$(LC_ALL=C awk -v b="$b" '$0==b{print NR; exit}' "$rc")"
  last="$(LC_ALL=C awk -v e="$e" '$0==e{print NR; exit}' "$rc")"
  tmp="$(mktemp)"
  { if [ "$first" -gt 1 ]; then head -n "$((first - 1))" "$rc"; fi; tail -n "+$((last + 1))" "$rc"; } > "$tmp"
  cat "$tmp" > "$rc"
  rm -f "$tmp"
}

# One backup per file, of the original: re-running never piles up more.
backup() { if [ -f "$1" ] && [ ! -e "$1.claude-sessions.bak" ] && ! grep -qF "claude session dashboard" "$1"; then cp -p "$1" "$1.claude-sessions.bak"; fi; }

writable() {  # a file we can write, or one we could create
  local f="$1"
  if [ -e "$f" ]; then [ -w "$f" ]; return; fi
  if [ -L "$f" ]; then return 1; fi  # a link to nowhere
  f="$(dirname "$f")"
  while [ ! -d "$f" ] && [ "$f" != "/" ] && [ "$f" != "." ]; do f="$(dirname "$f")"; done
  [ -w "$f" ]
}

uninstall() {
  local rc f b e pair dir
  # the installed command remembers a custom config folder
  if [ -z "$CUSTOM_DIR" ] && [ -f "$BIN" ] && grep -qF "$MARK" "$BIN"; then
    f="$(sed -n "s/^# $MARK-dir: //p" "$BIN" | head -n 1)"
    if [ -n "$f" ]; then CLAUDE_DIR="$f"; fi
  fi
  while IFS= read -r rc; do
    [ -f "$rc" ] || continue
    for pair in "$BEGIN|$END" "$BEGIN2|$END2"; do
      b="${pair%%|*}"; e="${pair#*|}"
      case "$(block_state "$rc" "$b" "$e")" in
        ok) if [ ! -w "$rc" ]; then warn "$rc is read-only. Please remove the claude session dashboard block by hand."; continue; fi
            strip_block "$rc" "$b" "$e"; say "Removed shell function from $rc"
            # an empty file without a backup is one that setup created
            if [ ! -s "$rc" ] && [ ! -L "$rc" ] && [ ! -e "$rc.claude-sessions.bak" ]; then rm -f "$rc"; break; fi ;;
        broken) warn "$rc has damaged claude session dashboard markers. Left it alone: please remove the block by hand." ;;
      esac
    done
    if ! grep -qF "claude session dashboard" "$rc" 2>/dev/null; then rm -f "$rc.claude-sessions.bak"; fi
  done <<EOF2
$(rc_candidates | awk '!seen[$0]++')
EOF2
  if grep -qF "$MARK" "$BIN" 2>/dev/null; then rm -f "$BIN"; say "Removed $BIN"; fi
  if command -v claude >/dev/null 2>&1 \
      && plugin_claude plugin uninstall "$PLUGIN@claude-session-dashboard" </dev/null >/dev/null 2>&1; then
    plugin_claude plugin marketplace remove claude-session-dashboard </dev/null >/dev/null 2>&1 || true
    say "Removed the /session plugin"
  fi
  for dir in "$CLAUDE_DIR" "$HOME/.claude"; do  # the default folder too: it may hold an older install
    APP_DIR="$dir/session-dashboard"
    COMMAND_FILE="$dir/commands/session.md"
    if grep -qF "$MARK" "$COMMAND_FILE" 2>/dev/null; then rm -f "$COMMAND_FILE"; say "Removed /session"; fi
    rm -f "${APP_DIR:?}/sessions_tui.py" "${APP_DIR:?}/cache.json" "${APP_DIR:?}/state.json" "${APP_DIR:?}/dashboard.lock"
    rm -f "${APP_DIR:?}"/cache.json.*.tmp "${APP_DIR:?}"/state.json.*.tmp
    rm -rf "${APP_DIR:?}/__pycache__"
    rmdir "$APP_DIR" 2>/dev/null || true
  done
  say "Uninstalled. Your Claude sessions were not touched."
}

find_python() {
  local c dir clean="" old_ifs="$IFS" venv="${VIRTUAL_ENV:-}"
  # skip an active virtualenv: it would be hard-coded and vanish with it
  IFS=:
  for dir in $PATH; do
    if [ -n "$venv" ] && [ "$dir" = "$venv/bin" ]; then continue; fi
    clean="$clean${clean:+:}$dir"
  done
  IFS="$old_ifs"
  for c in python3 /opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3; do
    if PATH="$clean" "$c" -c 'import sys, curses; sys.exit(sys.version_info < (3, 8))' 2>/dev/null; then
      PATH="$clean" command -v "$c"
      return
    fi
  done
}

install() {
  local py src tmp rc q_bin f login pair fn_ok="" slash=""
  py="$(find_python || true)"
  [ -n "$py" ] || die "Python 3.8+ with curses is required (python3 not found)."
  say "Python: $py"
  command -v claude >/dev/null 2>&1 || warn "claude is not on your PATH yet. Install Claude Code to open sessions."

  # ---- check everything first, so a problem never leaves a half install
  APP_DIR="$CLAUDE_DIR/session-dashboard"
  COMMAND_FILE="$CLAUDE_DIR/commands/session.md"
  if [ -e "$BIN" ] && ! grep -qF "$MARK" "$BIN" 2>/dev/null; then
    die "$BIN already exists and is not ours. Move it away and run setup again. Nothing was changed."
  fi
  mkdir -p "$APP_DIR" "$BIN_DIR" "$(dirname "$COMMAND_FILE")" 2>/dev/null \
    || die "Cannot create folders under $CLAUDE_DIR or $BIN_DIR. Nothing was changed."
  { [ -w "$APP_DIR" ] && [ -w "$BIN_DIR" ] && [ -w "$(dirname "$COMMAND_FILE")" ]; } \
    || die "Cannot write to $APP_DIR, $BIN_DIR or $(dirname "$COMMAND_FILE"). Nothing was changed."
  for f in "$BIN" "$COMMAND_FILE" "$APP_DIR/sessions_tui.py"; do
    if [ -d "$f" ] || ! writable "$f"; then die "Cannot write to $f. Nothing was changed."; fi
  done
  rc="$(rc_file)"
  login=""
  if [ -n "$rc" ] && [ "$(basename "${SHELL:-sh}")" = bash ] && [ "$(uname)" = Darwin ] && [ -f "$HOME/.bashrc" ]; then
    rc="$HOME/.bashrc"
    login="$(bash_login_file)"; login="${login:-$HOME/.bash_profile}"
  fi
  if [ -n "$rc" ]; then
    for f in "$rc" "$login"; do
      [ -n "$f" ] || continue
      for pair in "$BEGIN|$END" "$BEGIN2|$END2"; do
        if [ "$(block_state "$f" "${pair%%|*}" "${pair#*|}")" = broken ]; then
          die "$f has damaged claude session dashboard markers (a missing, repeated, out of order or edited start/end line). Fix or remove those lines by hand, then run setup again. Nothing was changed."
        fi
      done
    done
  fi

  # ---- 1. The dashboard: from this clone, or downloaded when piped from curl
  src=""
  if [ -f "${BASH_SOURCE[0]:-/nonexistent}" ] && [ -f "$(dirname "${BASH_SOURCE[0]}")/sessions_tui.py" ]; then
    src="$(dirname "${BASH_SOURCE[0]}")/sessions_tui.py"
  fi
  tmp="$(mktemp)"
  if [ -n "$src" ]; then
    cp "$src" "$tmp"
  elif ! curl -fsSL "$REPO_RAW/sessions_tui.py" -o "$tmp"; then
    rm -f "$tmp"; die "Download failed. Nothing was installed."
  fi
  "$py" "$tmp" --version >/dev/null || { rm -f "$tmp"; die "The dashboard file did not run. Nothing was installed."; }
  cp "$tmp" "$APP_DIR/sessions_tui.py"; rm -f "$tmp"
  chmod 755 "$APP_DIR/sessions_tui.py"
  say "Dashboard: $APP_DIR/sessions_tui.py"

  # ---- 2. Standalone command
  {
    printf '#!/usr/bin/env bash\n# %s\n' "$MARK"
    if [ -n "$CUSTOM_DIR" ]; then
      printf '# %s-dir: %s\n' "$MARK" "$CLAUDE_DIR"
      printf '[ -n "${CLAUDE_CONFIG_DIR:-}" ] || export CLAUDE_CONFIG_DIR=%s\n' "$(q_sh "$CLAUDE_DIR")"
    fi
    printf 'exec %s %s "$@"\n' "$(q_sh "$py")" "$(q_sh "$APP_DIR/sessions_tui.py")"
  } > "$BIN"
  chmod 755 "$BIN"
  say "Command: $BIN"

  # ---- 3. /session inside Claude Code (only runs when you type it)
  # First choice: the plugin, which runs at once even while Claude is working.
  # Older Claude Code, or no network: the command file below (waits for the reply to end).
  if [ -z "${CS_NO_PLUGIN:-}" ] && command -v claude >/dev/null 2>&1 \
      && plugin_claude plugin install "$PLUGIN" --marketplace "$MARKETPLACE" -s user -y </dev/null >/dev/null 2>&1; then
    if grep -qF "$MARK" "$COMMAND_FILE" 2>/dev/null; then rm -f "$COMMAND_FILE"; fi  # it would hide the plugin's /session
    say "Slash command: /session (plugin: opens at once, even while Claude is working)"
    slash=1
  elif [ -f "$COMMAND_FILE" ] && ! grep -qF "$MARK" "$COMMAND_FILE"; then
    warn "$COMMAND_FILE already exists and is not ours. Skipped /session."
    slash=""
  elif printf '%s' "$BIN" | grep -q '["$`\\]'; then
    warn "Skipped /session: $BIN has a quote, dollar, backtick or backslash in it."
    slash=""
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
    slash=1
  fi

  # ---- 4. claude --session
  if [ -z "$rc" ]; then
    warn "Unknown shell. Use claude-sessions instead of claude --session."
  elif [ -d "$rc" ]; then
    warn "$rc is a folder, not a file. Use claude-sessions instead of claude --session."
  elif ! writable "$rc" || { [ -n "$login" ] && ! writable "$login"; }; then
    warn "Cannot write to $rc. Use claude-sessions instead of claude --session."
  elif [ -f "$rc" ] && awk -v b="$BEGIN" -v e="$END" '$0==b{s=1} !s{print} $0==e{s=0}' "$rc" \
        | grep -qE '^[[:space:]]*(function[[:space:]]+claude([[:space:]]|\(|$)|claude[[:space:]]*\(\))'; then
    warn "$rc already defines a claude function, so it was left alone. Use claude-sessions instead of claude --session."
  else
    mkdir -p "$(dirname "$rc")"
    backup "$rc"; touch "$rc"; strip_block "$rc" "$BEGIN" "$END"
    if [ -s "$rc" ] && [ -n "$(tail -c1 "$rc")" ]; then echo >> "$rc"; fi
    q_bin="$(q_sh "$BIN")"
    if [ "$(basename "${SHELL:-sh}")" = fish ]; then
      cat >> "$rc" <<RC
$BEGIN
if not functions -q claude
  function claude
    if contains -- "\$argv[1]" --session --sessions
      $(q_fish "$BIN") \$argv[2..-1]
    else
      command claude \$argv
    end
  end
end
$END
RC
    else
      cat >> "$rc" <<RC
$BEGIN
__cs_claude_main() {
  if [ "\${1:-}" = "--session" ] || [ "\${1:-}" = "--sessions" ]; then
    shift
    $q_bin "\$@"
  elif typeset -f __cs_prev_claude >/dev/null 2>&1; then
    __cs_prev_claude "\$@"
  else
    command claude "\$@"
  fi
}
# Wrap claude. A claude function made by something else (for example cmux,
# which loads after this file) keeps working: everything but --session goes to it.
__cs_claude_wrap() {
  if [ -n "\${ZSH_VERSION:-}" ]; then
    [[ -n "\${aliases[claude]-}" ]] && return 0  # your alias stays: use claude-sessions
    if (( \${+functions[claude]} )); then
      [[ "\$functions[claude]" == *__cs_claude_main* ]] && return 0
      functions[__cs_prev_claude]="\$functions[claude]"
    fi
  else
    alias claude >/dev/null 2>&1 && return 0
    if declare -F claude >/dev/null 2>&1; then
      case "\$(declare -f claude)" in *__cs_claude_main*) return 0 ;; esac
      eval "\$(declare -f claude | sed '1s/^claude[[:space:]]*()/__cs_prev_claude ()/')"
    fi
  fi
  eval 'claude() { __cs_claude_main "\$@"; }'
}
__cs_claude_wrap
# Check again at the first prompt, after other shell setup has run
if [ -n "\${ZSH_VERSION:-}" ]; then
  __cs_claude_once() { __cs_claude_wrap; add-zsh-hook -d precmd __cs_claude_once; }
  autoload -Uz add-zsh-hook 2>/dev/null && add-zsh-hook precmd __cs_claude_once
else
  __cs_claude_once() { [ -n "\${__cs_claude_done:-}" ] && return 0; __cs_claude_done=1; __cs_claude_wrap; }
  case ";\${PROMPT_COMMAND:-};" in
    *";__cs_claude_once;"*) ;;
    *) PROMPT_COMMAND="__cs_claude_once\${PROMPT_COMMAND:+;\$PROMPT_COMMAND}" ;;
  esac
fi
$END
RC
    fi
    if [ -f "$rc.claude-sessions.bak" ]; then
      say "Shell function added to $rc (original saved as $rc.claude-sessions.bak)"
    else
      say "Shell function added to $rc"
    fi
    fn_ok=1
    if grep -qE '^[[:space:]]*alias[[:space:]]+([-][a-zA-Z]+[[:space:]]+)*([^=[:space:]]+=[^[:space:]]*[[:space:]]+)*claude=' "$rc"; then
      warn "$rc has an alias named claude. It is kept, so claude --session will not work: use claude-sessions."
      fn_ok=""
    fi
    # bash on macOS runs login shells, which only read .bashrc when a login file asks for it
    if [ -n "$login" ] && ! grep -qE '^[^#]*(\.|source)[[:space:]]+[^#]*bashrc' "$login" 2>/dev/null \
        && [ "$(block_state "$login" "$BEGIN2" "$END2")" = none ]; then
      backup "$login"; touch "$login"
      if [ -s "$login" ] && [ -n "$(tail -c1 "$login")" ]; then echo >> "$login"; fi
      cat >> "$login" <<RC
$BEGIN2
if [ -z "\${__cs_login:-}" ]; then  # your .bashrc may read this file again: do not go in circles
  __cs_login=1
  if [ -f "\$HOME/.bashrc" ]; then . "\$HOME/.bashrc"; fi
  unset __cs_login
fi
$END2
RC
      say "Login shells now read .bashrc too ($login)"
    fi
  fi

  case ":$PATH:" in
    *":$BIN_DIR:"*) ;;
    *) warn "$BIN_DIR is not on your PATH. Add it, or run $BIN directly." ;;
  esac
  printf '\n  Done. Open a new terminal, then run:  '
  if [ -n "$fn_ok" ]; then
    printf 'claude --session\n  (or claude-sessions; if you have your own claude alias, only claude-sessions works)\n'
  else
    printf 'claude-sessions\n'
  fi
  if [ -n "$slash" ]; then printf '  Inside Claude Code (restart it first):  /session\n'; fi
  printf '\n'
}

if [ -n "${CLAUDE_CONFIG_DIR:-}" ]; then
  CLAUDE_DIR="$(resolve_dir "$CLAUDE_CONFIG_DIR")"; CUSTOM_DIR=1
else
  CLAUDE_DIR="$HOME/.claude"
fi

case "$CLAUDE_DIR$HOME" in
  *$'\n'*) die "Folder names with a line break are not supported. Nothing was changed." ;;
esac

case "${1:-}" in
  "")          install ;;
  --uninstall) uninstall ;;
  -h|--help)   sed -n '2,4p' "$0" 2>/dev/null | sed 's/^# \{0,1\}//' ;;
  *)           die "Unknown option: $1 (use --uninstall or nothing)" ;;
esac
