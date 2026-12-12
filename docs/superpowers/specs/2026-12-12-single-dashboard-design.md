# One dashboard at a time: `/session` goes to the open one

Date: 2026-12-12 · Size: small change

## Why

Each `/session` opens a new dashboard window, even when one is already open.
The fix must work in any terminal app, not only cmux.

## Goals

- `/session` finds an open dashboard and brings it forward instead of opening another.
- Works in every terminal. Finding the dashboard and raising its app name no terminal app;
  switching to its tab does, because there is no generic way (see step 3b).
- If anything fails, `/session` opens a new window, as it does today.

## Non-goals

- Changing how new windows are opened. The existing list of terminals
  (cmux, tmux, Ghostty, iTerm, Terminal, WezTerm, kitty, Alacritty, Linux terminals) stays.
  Removing cmux or tmux there would make those users worse off.
- Native Windows.

## Anti-goals

- A false "already open" after the dashboard has closed or crashed.
- Any new permission prompt (Accessibility, Automation).

## Approaches considered

1. **Lock file + ping + raise the owning app (chosen).** Generic, no per-app code, no stale state.
2. Close the old dashboard and open a new one where you are. Always visible,
   but still a new window each time, which is the problem being fixed.
3. Per-terminal focus code (cmux `select-workspace`, tmux `select-window`, AppleScript for iTerm).
   Exact tab, but one code path per app, which is what we want to avoid.

## Design

1. **Detect.** The interactive dashboard holds `fcntl.flock(LOCK_EX)` on
   `<CLAUDE_DIR>/session-dashboard/dashboard.lock` and writes its PID there.
   The OS drops the lock when the process ends, so it is never stale.
   The fd is close-on-exec, so resuming a session "here" (`execvp`) also drops it.
   A dashboard that could not get the lock (a second one) tries again on each
   2-second refresh, so the survivor takes over when the first one closes.
2. **Check.** `--launch` (used by `/session`) tries the lock without blocking.
   - Got it: no dashboard is open. Release it and open a new window as today.
   - Held: read the PID. If that process is stopped (Ctrl+Z, `ps` state `T`),
     open a new window as today.
3. **Ping.** Send `SIGUSR1` to the dashboard. It writes, to its own terminal:
   BEL, plus a desktop notification (OSC 9) saying the dashboard is here.
   Terminals that support these mark the exact tab or workspace, and clicking the
   notification jumps to it. Terminals that do not support them ignore them.
   OSC 777 is left out: terminals that support both (Ghostty, WezTerm) would show two notifications.
   **3b. Switch tab (added 2026-12-12 after real use).** Raising an app does nothing when Claude and
   the dashboard are two tabs of the same app. The dashboard knows its own tab from its environment,
   so when pinged it runs its terminal's own command: tmux, cmux, WezTerm, kitty (remote control on),
   and for Terminal and iTerm a short AppleScript that finds the tab by its tty. An app may script
   itself without a permission, and the dashboard runs inside that app (checked in Terminal).
   Which terminal it is comes from its parent processes, not from variables: an app started from a
   cmux or tmux shell inherits that shell's variables.
   Other terminals keep the bell and the notification.
4. **Raise.** Walk up the dashboard's parent processes (`ps -o ppid=,comm=`).
   - macOS: the first ancestor whose path contains `.app/Contents/MacOS/` is the
     owning app. Activate that exact process by PID (`NSRunningApplication`), because `open -a`
     may pick another running copy; `open -a <that .app>` is the fallback. No permission needed.
   - Linux: if `xdotool` is installed and the session is X11, activate the window
     of the first ancestor that has one. Otherwise skip this step.
   - No app found (inside tmux or screen, over SSH): skip this step. The bell
     from step 3 still marks the window in tmux.
5. **Report.** `/session` prints one line, for example
   "Session dashboard is already open in cmux. Brought it to the front."
   or, when no app was raised, "Session dashboard is already open. Its tab is marked."

`claude --session` typed in a terminal still opens the dashboard right there,
because the user asked for it in that terminal.

## Verification (added on request)

- **End-to-end eval** (`evals/single_dashboard.py`): real dashboards in pseudo-terminals,
  real locks and signals, a temporary config folder, and logging stand-ins on `PATH`
  for `open`, `xdotool` and terminal apps, so nothing real opens. Runs in CI.
- **Independent QA agent** (`.claude/agents/dashboard-qa.md`): has not seen how the change
  was made, reads only the spec and the diff, runs the tests and the eval, tries to break
  the change, never edits files, and gives a SHIP or DO NOT SHIP verdict with reproductions.

## Left to the builder

- Exact notification text and footer note shown in the dashboard when pinged.
- Tests: lock held by a child process, stale lock after the child exits,
  stopped process, parent walk with mocked `ps`, fallback to a new window.
  No test may open a real window or send a real notification.
