#!/usr/bin/env python3
"""End-to-end eval: one dashboard at a time.

Runs real dashboards in pseudo-terminals with real locks and signals. Everything happens in a
temporary HOME and config folder. Logging stand-ins for `open`, `xdotool`, `osascript`, terminal
apps and `claude` come first on PATH, so no real window opens, no app is raised, no notification
reaches the desktop, and real sessions are never read.

Run: python3 evals/single_dashboard.py      (exit code 1 if any scenario fails)
"""
import json
import os
import pty
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "sessions_tui.py"
PING = b"\x07\x1b]9;Claude Sessions: the session dashboard is here\x07"
ALREADY = "Session dashboard is already open"
SID = "11111111-2222-3333-4444-555555555555"
SHIMS = ["open", "xdotool", "osascript", "ghostty", "xterm", "tmux", "cmux", "claude"]


class World:
    """A temporary HOME with one fake session and logging stand-ins on PATH."""

    def __init__(self):
        self.root = Path(tempfile.mkdtemp(prefix="cs-eval-"))
        self.home = self.root / "home"
        self.cfg = self.home / ".claude"
        self.shims = self.root / "shims"
        self.log = self.shims / "log"
        self.work = self.root / "work"
        for d in (self.home, self.shims, self.work, self.root / "tmp"):
            d.mkdir(parents=True)
        for name in SHIMS:
            tail = 'if [ "$1" = "--resume" ]; then exec sleep 30; fi\n' if name == "claude" else ""
            f = self.shims / name
            f.write_text(f'#!/bin/sh\necho "{name} $*" >> "{self.log}"\n{tail}exit 0\n')
            f.chmod(0o755)
        proj = self.cfg / "projects" / "-work"
        proj.mkdir(parents=True)
        (proj / f"{SID}.jsonl").write_text(json.dumps(
            {"type": "user", "message": {"content": "eval session"}, "cwd": str(self.work),
             "timestamp": "2026-01-01T10:00:00Z"}) + "\n")
        self.procs = []

    def env(self, config=True):
        e = {"HOME": str(self.home), "TMPDIR": str(self.root / "tmp"), "SHELL": "/bin/sh",
             "PATH": os.pathsep.join([str(self.shims), str(Path(sys.executable).parent),
                                      "/usr/bin", "/bin", "/usr/sbin", "/sbin"]),
             "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8", "TERM": "xterm-256color",
             "SESSIONS_THEME": "dark", "LINES": "30", "COLUMNS": "120"}
        if config:
            e["CLAUDE_CONFIG_DIR"] = str(self.cfg)
        if sys.platform != "darwin":
            e.update(DISPLAY=":99", SESSIONS_TERMINAL="xterm")
        return e

    def lines(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def clear_log(self):
        self.log.unlink(missing_ok=True)

    def new_windows(self):
        """Log lines that open a new window (a raise is `open -a <app>` with nothing to run)."""
        return [l for l in self.lines() if ".command" in l or " -na " in l
                or l.split(" ", 1)[0] in ("xterm", "ghostty")
                or l.startswith(("tmux new-window", "cmux new-workspace"))]

    def launch(self, cmd=None):
        argv = cmd or [sys.executable, str(SCRIPT)]
        r = subprocess.run(argv + ["--launch"], env=self.env(cmd is None), cwd=self.work,
                           capture_output=True, text=True, timeout=20)
        return r

    def close(self):
        for d in self.procs:
            d.kill()
        mode_fix = self.cfg / "session-dashboard"
        if mode_fix.exists():
            mode_fix.chmod(0o755)
        shutil.rmtree(self.root, ignore_errors=True)


class Dash:
    """A real dashboard in a pseudo-terminal."""

    def __init__(self, world, argv=None, config=True, extra=None, exe=None):
        argv = argv or [sys.executable, str(SCRIPT)]
        env = {**world.env(config), **(extra or {})}
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            os.chdir(world.work)
            os.execve(exe or argv[0], argv, env)
        self.out = b""
        self.status = None
        self._stop = False
        threading.Thread(target=self._pump, daemon=True).start()
        world.procs.append(self)

    def _pump(self):
        while not self._stop:
            try:
                if select.select([self.fd], [], [], 0.05)[0]:
                    self.out += os.read(self.fd, 65536)
            except OSError:
                return

    def ready(self, timeout=6):
        end = time.time() + timeout
        while time.time() < end:
            if b"eval session" in self.out:
                time.sleep(0.3)
                return True
            time.sleep(0.05)
        return False

    def alive(self):
        if self.status is not None:
            return False
        done, status = os.waitpid(self.pid, os.WNOHANG)
        if done:
            self.status = status
            return False
        return True

    def send(self, data):
        os.write(self.fd, data)

    def wait_exit(self, timeout=5):
        end = time.time() + timeout
        while time.time() < end:
            if not self.alive():
                return self.status
            time.sleep(0.05)
        return None

    def got(self, needle, timeout=3):
        end = time.time() + timeout
        while time.time() < end:
            if needle in self.out:
                return True
            time.sleep(0.05)
        return False

    def kill(self):
        self._stop = True
        if self.alive():
            try:
                os.kill(self.pid, signal.SIGCONT)
                os.kill(self.pid, signal.SIGKILL)
            except OSError:
                pass
            os.waitpid(self.pid, 0)
            self.status = -9
        try:
            os.close(self.fd)
        except OSError:
            pass


class Fail(Exception):
    pass


def check(cond, msg):
    if not cond:
        raise Fail(msg)


def opens_new(w, r):
    check(r.returncode == 0, f"--launch exit {r.returncode}: {r.stderr[-300:]}")
    check(ALREADY not in r.stdout, f"said already open: {r.stdout.strip()}")
    check(w.new_windows(), f"no new window in log: {w.lines()}")


def goes_to_open(w, d, r):
    check(r.returncode == 0, f"--launch exit {r.returncode}: {r.stderr[-300:]}")
    check(r.stdout.startswith(ALREADY), f"stdout: {r.stdout.strip()!r}")
    check(d.got(PING), "dashboard output has no PING")
    check(d.alive(), "dashboard died after the ping")
    check(not w.new_windows(), f"a new window was opened: {w.new_windows()}")


def closes_cleanly(d):
    d.send(b"\x1b")
    status = d.wait_exit()
    check(status is not None, "dashboard did not exit on Esc")
    check(os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0, f"exit status {status}")


# ---------------------------------------------------------------- scenarios
def e1_no_dashboard(w):
    opens_new(w, w.launch())
    return "new window opened"


def e2_one_dashboard(w):
    d = Dash(w)
    check(d.ready(), "dashboard did not start")
    w.clear_log()
    r = w.launch()
    goes_to_open(w, d, r)
    closes_cleanly(d)
    return r.stdout.strip()


def e3_killed(w):
    d = Dash(w)
    check(d.ready(), "dashboard did not start")
    d.kill()
    w.clear_log()
    opens_new(w, w.launch())
    return "lock released by SIGKILL"


def e4_stopped(w):
    d = Dash(w)
    check(d.ready(), "dashboard did not start")
    os.kill(d.pid, signal.SIGSTOP)
    w.clear_log()
    start = time.time()
    r = w.launch()
    took = time.time() - start
    opens_new(w, r)
    check(d.alive(), "stopped dashboard was killed")
    os.kill(d.pid, signal.SIGCONT)
    time.sleep(0.5)
    closes_cleanly(d)
    return f"new window in {took:.1f}s, stopped one kept"


def e5_two_dashboards(w):
    d1 = Dash(w)
    check(d1.ready(), "first dashboard did not start")
    d2 = Dash(w)
    check(d2.ready(), "second dashboard did not start")
    closes_cleanly(d1)
    time.sleep(3)
    w.clear_log()
    goes_to_open(w, d2, w.launch())
    closes_cleanly(d2)
    return "second took over the lock"


def e6_open_chat(w):
    """A chat takes over the dashboard's own tab, so no dashboard stays open behind it."""
    for key, args in ((b"\r", f"claude --resume {SID}"), (b"f", f"claude --resume {SID} --fork-session")):
        d = Dash(w)
        check(d.ready(), "dashboard did not start")
        w.clear_log()
        d.send(key)
        end = time.time() + 5
        while time.time() < end and not w.lines():
            time.sleep(0.05)
        time.sleep(0.3)
        check(w.lines() == [args], f"{key!r}: expected only {args!r}, got {w.lines()}")
        check(d.alive(), "process ended instead of becoming claude")
        w.clear_log()
        opens_new(w, w.launch())
        d.kill()
    return "chat replaced the dashboard, /session opens a fresh one"


def e7_startup_race(w):
    d = Dash(w)
    launches = []
    for _ in range(10):
        launches.append(subprocess.Popen([sys.executable, str(SCRIPT), "--launch"], env=w.env(), cwd=w.work,
                                         stdout=subprocess.PIPE, stderr=subprocess.PIPE))
        time.sleep(0.15)
    for p in launches:
        p.communicate(timeout=20)
        check(p.returncode == 0, f"--launch exit {p.returncode}")
    check(d.ready(), "dashboard did not start")
    check(d.alive(), "dashboard died during startup pings")
    closes_cleanly(d)
    return "survived 10 launches during startup"


def e8_unwritable(w):
    if os.geteuid() == 0:
        return "SKIP (root ignores file modes)"
    app = w.cfg / "session-dashboard"
    app.mkdir(parents=True)
    app.chmod(0o500)
    d = Dash(w)
    check(d.ready(), "dashboard did not start")
    w.clear_log()
    opens_new(w, w.launch())
    closes_cleanly(d)
    return "no lock possible, new window"


def e9_foreign_holder(w):
    lock = w.cfg / "session-dashboard" / "dashboard.lock"
    lock.parent.mkdir(parents=True)
    holder = subprocess.Popen([sys.executable, "-c",
                               "import fcntl, os, sys, time; fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT); "
                               "fcntl.flock(fd, fcntl.LOCK_EX); print('ready', flush=True); time.sleep(30)", str(lock)],
                              stdout=subprocess.PIPE)
    try:
        check(holder.stdout.readline().strip() == b"ready", "holder did not start")
        w.clear_log()
        opens_new(w, w.launch())
        check(holder.poll() is None, "holder was touched")
    finally:
        holder.kill()
        holder.wait()
    return "empty lock file, new window"


def e10_installed(w):
    r = subprocess.run(["bash", str(ROOT / "setup.sh")], env=w.env(config=False), capture_output=True,
                       text=True, timeout=120)
    check(r.returncode == 0, f"setup.sh failed: {r.stdout[-300:]} {r.stderr[-300:]}")
    bin_ = w.home / ".local" / "bin" / "claude-sessions"
    check(bin_.exists(), "claude-sessions not installed")
    d = Dash(w, [str(bin_)], config=False)
    check(d.ready(), "installed dashboard did not start")
    w.clear_log()
    goes_to_open(w, d, w.launch([str(bin_)]))
    closes_cleanly(d)
    return "installed copy goes to the open one"


def inside(w, app):
    """Arguments for a dashboard that is the child of a process `ps` calls `app`."""
    path = w.root / "apps" / app
    path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy("/bin/bash", path)
    return {"argv": [str(path), "-c", f'"{sys.executable}" "{SCRIPT}"; exit $?'],
            # macOS goes by argv[0] and kills copies of system programs; Linux goes by the file name
            "exe": "/bin/bash" if sys.platform == "darwin" else str(path)}


def e11_other_tab(w):
    """Both in one app: raising it changes nothing, so the dashboard must switch to its own tab.
    Every case also has the variables of another terminal, as when an app is started from cmux."""
    leaked = {"CMUX_WORKSPACE_ID": "ws-1", "CMUX_SURFACE_ID": "sf-1", "TMUX": "/tmp/none,1,0", "TMUX_PANE": "%9"}
    cases = [("cmux", "cmux select-workspace --workspace ws-1"), ("tmux", "tmux select-window -t %9")]
    if sys.platform == "darwin":
        cases.append(("Terminal.app/Contents/MacOS/Terminal", "end run /dev/ttys"))
    for app, want in cases:
        d = Dash(w, extra=leaked, **inside(w, app))
        check(d.ready(), f"dashboard did not start in {app}")
        w.clear_log()
        goes_to_open(w, d, w.launch())
        end = time.time() + 3
        while time.time() < end and not any(l.startswith(want) for l in w.lines()):
            time.sleep(0.05)
        check(any(l.startswith(want) for l in w.lines()), f"{app}: tab not switched: {w.lines()}")
        others = [c for c in ("cmux", "tmux") if c != app and any(l.startswith(c + " ") for l in w.lines())]
        check(not others, f"{app}: also asked {others}")
        closes_cleanly(d)
    return "switched tab in " + ", ".join(Path(a).name for a, _ in cases)


SCENARIOS = [e1_no_dashboard, e2_one_dashboard, e3_killed, e4_stopped, e5_two_dashboards, e6_open_chat,
             e7_startup_race, e8_unwritable, e9_foreign_holder, e10_installed, e11_other_tab]


def main():
    fails = 0
    start = time.time()
    for i, fn in enumerate(SCENARIOS, 1):
        w = World()
        t0 = time.time()
        try:
            detail, ok = fn(w), True
        except Fail as e:
            detail, ok = str(e), False
        except Exception:
            detail, ok = traceback.format_exc(limit=3).strip().replace("\n", " | "), False
        finally:
            w.close()
        fails += not ok
        name = fn.__name__.split("_", 1)[1].replace("_", " ")
        print(f"{'PASS' if ok else 'FAIL'}  E{i:<2} {name:<16} {time.time() - t0:5.1f}s  {detail}", flush=True)
    print(f"\n{len(SCENARIOS) - fails}/{len(SCENARIOS)} passed in {time.time() - start:.0f}s")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
