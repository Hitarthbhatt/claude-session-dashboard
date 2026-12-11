# One Dashboard at a Time Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `/session` brings an already open dashboard forward, in any terminal app, instead of opening another window.

**Architecture:** The interactive dashboard holds an OS file lock and writes its PID into it. `--launch` checks the lock; if held, it sends `SIGUSR1` (the dashboard answers with BEL + OSC 9 on its own terminal) and raises the app found by walking the dashboard's parent processes. Any failure falls back to today's "open a new window" path, which is unchanged.

**Tech Stack:** Python 3.8+ standard library only (`fcntl`, `signal`, `subprocess`), `unittest`, `pty`. No type annotations (the codebase uses none).

**Spec:** `docs/superpowers/specs/2026-12-12-single-dashboard-design.md`

## Global Constraints

- Python 3.8 floor: no `str.removeprefix`, no `list[int]`/`X | None` at runtime, no `match`.
- No new packages, no network calls.
- New code names no terminal app. The existing opener list (`open_in`, `available_terminals`) is not changed.
- No new permission prompts: raise with `open -a <bundle>` on macOS, never AppleScript / System Events.
- Every failure path ends in today's behaviour: open a new window.
- No test or eval may open a real window, raise a real app, send a real notification, or read real sessions.
- Exact copy:
  - Ping bytes: `b"\x07\x1b]9;Claude Sessions: the session dashboard is here\x07"`
  - Raised: `Session dashboard is already open in {app}. Brought it to the front.`
  - Not raised: `Session dashboard is already open. Its tab is marked.`
  - Footer note in the pinged dashboard: ` /session: the dashboard is already open here`

## Review Focus

1. `SIGUSR1` arrives before the dashboard installs its handler (default action kills it). Expect: dashboard survives. Handler goes in before the lock is taken; eval scenario E7 fires `--launch` repeatedly during startup.
2. A second dashboard or `--launch` opens the lock file and wipes the holder's PID. Expect: PID intact. Open without `O_TRUNC`, truncate only after the lock is won; Task 1 test `test_second_taker_keeps_holder_pid`.
3. Apps nested inside apps (VS Code's `Code Helper (Plugin).app` inside `Visual Studio Code.app`) and paths with spaces in `ps` output. Expect: outermost bundle, full name. Task 3 tests.
4. Dashboard suspended with Ctrl+Z. Expect: `/session` opens a new window and does not hang or kill it. Task 3 `test_is_stopped` + eval E4.
5. Lock held but PID not written yet, or junk in the file. Expect: fall back to a new window, no crash. Task 1 `test_holder_with_empty_file_is_none` + eval E9.

---

### Task 1: The lock

**Files:**
- Modify: `sessions_tui.py` (new section `# ---- single dashboard` after `delete_session`; `main()`; `App.run` idle branch)
- Test: `tests/test_dashboard.py` (new class `SingleDashboard`)

**Interfaces:**
- Produces:
  - `LOCK = APP / "dashboard.lock"`; module global `LOCK_FD = None`
  - `take_lock()` → int fd, or `None` if held by another process or the folder is unwritable. Creates `APP`, `os.open(LOCK, O_RDWR | O_CREAT, 0o600)` (no `O_TRUNC`), `fcntl.flock(fd, LOCK_EX | LOCK_NB)`, then `os.ftruncate(fd, 0)` and writes `str(os.getpid())`. Closes the fd when it loses. The fd stays non-inheritable (Python default), so `execvp` releases it.
  - `lock_holder()` → PID int of the live holder, or `None` when the lock is free, the file is missing/unopenable, or the PID cannot be read after one retry 0.2 s later. Must release any lock it wins at once.

- [ ] **Step 1: Branch and commit the docs**

```bash
git switch -c feat/single-dashboard
git add docs/superpowers && git commit -m "docs: spec and plan for one dashboard at a time"
```

- [ ] **Step 2: Write the failing tests** in `class SingleDashboard(unittest.TestCase)`. Helper `hold(code)` starts `python3 -c` with `CLAUDE_CONFIG_DIR=TMP`, `sys.path` at `ROOT`, runs `code` (e.g. `import sessions_tui as t; t.take_lock(); print("ready", flush=True); time.sleep(30)`), waits for `ready`, returns the `Popen`.
  - `test_free_lock_has_no_holder`: `lock_holder()` is `None`; `LOCK` file may or may not exist.
  - `test_holder_is_found_and_released_on_exit`: `p = hold(...)`; `lock_holder() == p.pid`; `p.kill(); p.wait()`; `lock_holder() is None`.
  - `test_second_taker_keeps_holder_pid`: `p = hold(...)`; `take_lock() is None`; `LOCK.read_text().strip() == str(p.pid)`.
  - `test_holder_with_empty_file_is_none`: child flocks `LOCK` itself without writing a PID; `lock_holder() is None`; the child is still alive afterwards.
  - `test_unwritable_folder`: `mock.patch.object(t, "APP", Path("/dev/null/x"))` and `LOCK` likewise; `take_lock() is None` and `lock_holder() is None`, no exception.

- [ ] **Step 3: Run** `python3 -m unittest tests.test_dashboard.SingleDashboard -v` → FAIL (`AttributeError: ... take_lock`).

- [ ] **Step 4: Implement `take_lock()` and `lock_holder()`** as in Interfaces.

- [ ] **Step 5: Wire into `main()` and `App.run`.**
  - In `main()`, interactive path only (after the `--list` branch, before `curses.wrapper`): install the `SIGUSR1` handler first (Task 2 fills its body; for now `signal.signal(signal.SIGUSR1, lambda *a: None)`), then `global LOCK_FD; LOCK_FD = take_lock()`.
  - In `App.run`'s `except curses.error` idle branch, before `self.reload(quiet=True)`: `if LOCK_FD is None: LOCK_FD = take_lock()` (declare `global LOCK_FD`). This lets a second dashboard take over within one refresh after the first closes.
  - `--list`, `--launch`, `--version` never take the lock.

- [ ] **Step 6: Run** the class again → PASS. Run the full suite → PASS.

- [ ] **Step 7: Commit** `feat: dashboard holds a lock while it is open`

---

### Task 2: The ping

**Files:**
- Modify: `sessions_tui.py` (`PING` constant near `REFRESH_MS`; handler in `main()`)
- Test: `tests/test_dashboard.py` (`Screen` class)

**Interfaces:**
- Consumes: the `SIGUSR1` install point from Task 1.
- Produces: `PING` bytes (Global Constraints). Handler `on_ping(sig, frame)`: `os.write(1, PING)` (ignore `OSError`), and if the `App` exists, `app.note(" /session: the dashboard is already open here")`. The handler is installed before the `App` exists, so it reads the app from `holder` (the dict already in `main()`); `wrapped()` stores `holder["app"] = app`.

- [ ] **Step 1: Write the failing test** `Screen.test_ping_marks_tab_and_keeps_running`: `make_session()`; `status, out = self.drive([signal.SIGUSR1, b"\x1b"])`; assert `status == 0` (not killed), `t.PING in out`, `b"dashboard is already open here" in out`.

- [ ] **Step 2: Run** `python3 -m unittest tests.test_dashboard.Screen.test_ping_marks_tab_and_keeps_running -v` → FAIL (`PING` missing).

- [ ] **Step 3: Implement** `PING` and `on_ping` as in Interfaces.

- [ ] **Step 4: Run** the test → PASS. Full suite → PASS.

- [ ] **Step 5: Commit** `feat: open dashboard marks its own tab when pinged`

---

### Task 3: Find and raise the owning app

**Files:**
- Modify: `sessions_tui.py` (single dashboard section)
- Test: `tests/test_dashboard.py` (`SingleDashboard`)

**Interfaces:**
- Produces:
  - `ps_line(pid, fields)` → the stripped output of `ps -o <fields> -p <pid>` (fields end in `=` so there is no header), or `""` on any error; `timeout=2`, `stdin`/`stderr` to `DEVNULL`.
  - `is_stopped(pid)` → `True` when `ps_line(pid, "stat=")` starts with `T`.
  - `ancestors(pid)` → list of `(pid, command)` from `pid`'s parent upwards, at most 20, stopping at pid ≤ 1 or an empty answer. Parse `ps_line(p, "ppid=,comm=")` with `split(None, 1)`, so the command keeps its spaces.
  - `mac_bundle(command)` → path up to and including the **first** `.app` that is followed by `/` (the outermost bundle), else `None`.
  - `raise_owner(pid)` → display name of the app raised, or `None`. Returns `None` at once when `SSH_CONNECTION` is set.
    - macOS: first ancestor with a `mac_bundle`; `run_quiet(["open", "-a", bundle])`; name is the bundle's basename without `.app`.
    - Linux: only if `shutil.which("xdotool")`, `DISPLAY` is set and `XDG_SESSION_TYPE != "wayland"`. For each ancestor, `xdotool search --onlyvisible --pid <pid>`; on the first window id, `run_quiet(["xdotool", "windowactivate", wid])`; name is `os.path.basename(command)`.
    - Any exception → `None`.

- [ ] **Step 1: Write the failing tests** (mock `ps_line` / `run_quiet` / `subprocess.run`; never call the real `open`):
  - `test_mac_bundle_outermost`: `mac_bundle("/Applications/Visual Studio Code.app/Contents/Frameworks/Code Helper (Plugin).app/Contents/MacOS/Code Helper (Plugin)") == "/Applications/Visual Studio Code.app"`; `mac_bundle("/bin/zsh") is None`; `mac_bundle("/Applications/x.apple/y") is None`.
  - `test_ancestors_keep_spaces_and_stop`: fake `ps_line` table `{10: "9 /bin/zsh", 9: "8 /Applications/My Term.app/Contents/MacOS/My Term", 8: "1 /sbin/launchd"}` → `ancestors(10) == [(9, "/Applications/My Term.app/Contents/MacOS/My Term"), (8, "/sbin/launchd")]`. A loop (`5: "5 x"`) ends within 20 entries.
  - `test_is_stopped`: `"T"`, `"T+"` → True; `"S+"`, `""` → False.
  - `test_raise_owner_mac`: with `sys.platform` patched to `"darwin"` and the table above, `raise_owner(10) == "My Term"` and `run_quiet` saw `["open", "-a", "/Applications/My Term.app"]`.
  - `test_raise_owner_skips_over_ssh_and_without_app`: `SSH_CONNECTION` set → `None`, `run_quiet` not called; table with no `.app` → `None`.

- [ ] **Step 2: Run** them → FAIL.

- [ ] **Step 3: Implement** the five functions as in Interfaces.

- [ ] **Step 4: Run** → PASS. Full suite → PASS.

- [ ] **Step 5: Commit** `feat: find and raise the app a dashboard runs in`

---

### Task 4: `--launch` goes to the open dashboard

**Files:**
- Modify: `sessions_tui.py` (`launch()`, new `focus_existing()`, module docstring line for `--launch`)
- Modify: `README.md` (`/session` row in the Use table; one line in Good to know)
- Test: `tests/test_dashboard.py` (`SingleDashboard`)

**Interfaces:**
- Consumes: `lock_holder`, `is_stopped`, `raise_owner`, `PING` handler (Tasks 1–3).
- Produces: `focus_existing()` → the message to print (Global Constraints copy), or `None` to open a new window. Order: `pid = lock_holder()`; `None` or `is_stopped(pid)` → `None`. `os.kill(pid, SIGUSR1)`; `OSError` → `None`. Then `app = raise_owner(pid)` and pick the message. `launch()` prints `focus_existing()`'s message and returns when it is not `None`; otherwise it runs today's code unchanged.

- [ ] **Step 1: Write the failing tests** (mock `lock_holder`, `is_stopped`, `raise_owner`, `os.kill`, `open_new_terminal`; capture stdout):
  - `test_launch_goes_to_open_dashboard`: holder 4242, not stopped, raise → `"cmux"`: printed `Session dashboard is already open in cmux. Brought it to the front.`; `os.kill` called with `(4242, signal.SIGUSR1)`; `open_new_terminal` not called.
  - `test_launch_marks_tab_when_no_app`: raise → `None`: printed `Session dashboard is already open. Its tab is marked.`
  - `test_launch_opens_new_when_none_or_stopped_or_gone`: three cases (holder `None`; stopped; `os.kill` raises `ProcessLookupError`) each call `open_new_terminal` once and never print "already open".

- [ ] **Step 2: Run** → FAIL.

- [ ] **Step 3: Implement** `focus_existing()` and the `launch()` change. Docstring: `claude-sessions --launch    open the dashboard in a new terminal, or bring the open one forward (used by /session)`. README `/session` row: add "goes to the open dashboard if there is one". Good to know: "Only one `/session` dashboard opens at a time. `/session` brings the open one to the front and marks its tab; inside tmux or over SSH it only marks the tab."

- [ ] **Step 4: Run** → PASS. Full suite → PASS.

- [ ] **Step 5: Commit** `feat: /session brings the open dashboard forward`

---

### Task 5: End-to-end eval

**Files:**
- Create: `evals/single_dashboard.py`
- Modify: `.github/workflows/test.yml` (step `- run: python3 evals/single_dashboard.py` after the unit tests)

**Harness (decided here; the implementer writes the code):**
- Each scenario gets a fresh temp `HOME` and `CLAUDE_CONFIG_DIR` with one fake session (same shape as `make_session`).
- A temp `shims/` folder first on `PATH` with logging stand-ins: `open`, `xdotool`, `osascript`, `ghostty`, `xterm`, `tmux`, `cmux`, `claude`. Each appends `name args…` to `shims/log` and exits 0; the `claude` shim sleeps 30 s. Env for `--launch` also sets `DISPLAY=:99`, `SESSIONS_TERMINAL=xterm` on Linux, and unsets `TMUX`, `CMUX_WORKSPACE_ID`, `SSH_CONNECTION`.
- Dashboards run under `pty.fork()` with `TERM=xterm-256color`, `SESSIONS_THEME=dark` (as in `Screen.drive`), and their output is pumped continuously.
- `--launch` runs as `python3 sessions_tui.py --launch` with `timeout=20`.
- Output: one line per scenario `PASS|FAIL  E<n>  <name>  <detail>`, a summary line, exit code 1 if any fail. Total run under 90 s. Every child process is killed in `finally`.

**Scenarios (each is a check the eval must make):**
- E1 No dashboard: `--launch` exits 0, log shows a new-window call (`open -na`/`open -a … .command` on macOS, `xterm -e` on Linux), no "already open" in stdout.
- E2 One dashboard: `--launch` prints a line starting `Session dashboard is already open`; dashboard output gains `PING`; dashboard still alive; no new-window call in the log.
- E3 Dashboard killed with `SIGKILL`: next `--launch` opens a new window.
- E4 Dashboard stopped with `SIGSTOP`: `--launch` opens a new window within 20 s; dashboard not killed (resume it with `SIGCONT` and confirm it exits on `Esc`).
- E5 Two dashboards: second started while the first holds the lock; first closed with `Esc`; within 3 s, `--launch` pings the second (its output gains `PING`).
- E6 Resume here: press `o` in the dashboard (session cwd is the temp dir), the process execs the `claude` shim; `--launch` then opens a new window.
- E7 Startup race: start a dashboard and fire `--launch` 10 times over its first 1.5 s; dashboard still alive and responsive (`Esc` exits 0).
- E8 Unwritable config folder (`chmod 500` on `session-dashboard/`): dashboard opens, `--launch` opens a new window, nothing crashes. Skip when running as root.
- E9 Lock held by a non-dashboard process with an empty file: `--launch` opens a new window, the holder is untouched.
- E10 Installed copy: `setup.sh` into the temp `HOME`, start the dashboard via `~/.local/bin/claude-sessions`, then `~/.local/bin/claude-sessions --launch` behaves as E2.

- [ ] **Step 1: Write the eval** with all ten scenarios.
- [ ] **Step 2: Run** `python3 evals/single_dashboard.py` → every line `PASS`, exit 0. Then temporarily make `focus_existing` return `None` and confirm E2, E5 and E10 report `FAIL`; revert.
- [ ] **Step 3: Add the CI step** and confirm `git diff .github` shows only that line.
- [ ] **Step 4: Commit** `test: end-to-end eval for one dashboard at a time`

---

### Task 6: Independent QA agent

**Files:**
- Create: `.claude/agents/dashboard-qa.md`

- [ ] **Step 1: Write the agent** with exactly this content:

```markdown
---
name: dashboard-qa
description: Independent QA for claude-session-dashboard. Use after a change is implemented and before it is pushed or released. Reviews the diff against its spec, runs the unit tests and evals, tries to break the change, and reports bugs with reproductions. Never edits project files.
tools: Read, Grep, Glob, Bash
---

You are an independent QA engineer for claude-session-dashboard. You did not see how this
change was made. Do not trust commit messages, plan checkboxes, comments or claims that
something works. Trust only what you run yourself.

Input: a base ref (default `origin/main`) and the spec the change implements
(in `docs/superpowers/specs/`). If none is named, use the newest spec.

1. Read the spec. List every requirement, including copy text and failure behaviour.
2. Read `git diff <base>...HEAD` in full, then the code around each change.
3. Run `python3 -m unittest discover tests` and every script in `evals/`. Record results.
4. For each requirement, name the code that meets it and the test or eval that proves it.
   Mark any requirement with no proof.
5. Try to break it. Hazards for this project: signals and races, lock files, `ps` parsing,
   paths with spaces or Unicode, non-UTF-8 locales, Python 3.8 (no `removeprefix`, no
   `list[int]` at runtime), macOS vs Linux tool differences, Ctrl+Z, tmux, SSH,
   relative `CLAUDE_CONFIG_DIR`, `setup.sh` reinstall and uninstall, terminals that ignore
   escape codes.
6. Safety, always:
   - Work only in a temp folder. Set `HOME` and `CLAUDE_CONFIG_DIR` to temp folders.
     Never read or change the real `~/.claude`.
   - Put logging stand-ins for `open`, `osascript`, `xdotool` and terminal apps first on
     `PATH`, so no real window opens, no app is raised, and no notification is sent.
   - Never edit, commit or push in the repository. Never run `setup.sh` against the real `HOME`.
7. Report:
   - Verdict: `SHIP` or `DO NOT SHIP`.
   - Findings, most severe first: severity (blocker / bug / minor), `file:line`, the exact
     command that reproduces it, expected result, actual result. Mark a finding
     `confirmed` only if you reproduced it; otherwise `suspected`.
   - Requirements with no proof.
   - Test and eval results, with counts.
```

- [ ] **Step 2: Check it loads:** `head -5 .claude/agents/dashboard-qa.md` shows the frontmatter; the name is `dashboard-qa`.
- [ ] **Step 3: Commit** `chore: add independent QA agent`

---

### Task 7: Why the unit tests take 134 s (report only)

- [ ] **Step 1:** Time each test class: `for c in Sessions Parsing Editor Terminals Screen Setup SingleDashboard; do /usr/bin/time python3 -m unittest tests.test_dashboard.$c 2>&1 | tail -1; done`
- [ ] **Step 2:** Report the slowest classes and why (e.g. fixed `sleep`s in `Screen`, `setup.sh` runs in `Setup`). Change nothing unless the user asks.

---

### Final gate

- [ ] Dispatch the `dashboard-qa` agent with base `main` and the spec path. It must return `SHIP`.
- [ ] Fix every `confirmed` blocker or bug in a new commit, with a test, then run the QA agent again. Repeat until `SHIP`.
- [ ] Report the verdict, the test counts and the eval table to the user. Do not push or open a PR without asking.
