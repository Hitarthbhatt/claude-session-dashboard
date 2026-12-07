#!/usr/bin/env python3
"""Claude Code session dashboard - terminal UI.

Usage:
  claude --session            open the dashboard (shell function added by setup.sh)
  claude-sessions             same thing, without the shell function
  claude-sessions --launch    open the dashboard in a new terminal (used by /session)
  claude-sessions --list      print sessions as plain text
  claude-sessions --version

Environment:
  SESSIONS_THEME=light|dark   skip background colour detection
  SESSIONS_TERMINAL=<name>    force a terminal: tmux, cmux, ghostty, iterm, terminal,
                              wezterm, kitty, alacritty, gnome-terminal, konsole, xterm, here
  CLAUDE_CONFIG_DIR           respected, defaults to ~/.claude

Unofficial project, not affiliated with Anthropic.
"""
import curses
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unicodedata
from datetime import datetime
from pathlib import Path

VERSION = "1.0.0"
HOME = Path.home()
CLAUDE_DIR = Path(os.environ.get("CLAUDE_CONFIG_DIR") or HOME / ".claude").expanduser()
PROJECTS = CLAUDE_DIR / "projects"
APP = CLAUDE_DIR / "session-dashboard"
CACHE = APP / "cache.json"
STATE = APP / "state.json"
CACHE_VER = 3
REFRESH_MS = 2000  # auto-refresh interval
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
SORTS = ["recent", "created", "prompts", "size", "title"]
LIGHT = False  # set in main() from the terminal's real background colour


def detect_light():
    """Ask the terminal for its background colour (OSC 11). Override: SESSIONS_THEME=light|dark."""
    forced = os.environ.get("SESSIONS_THEME", "").lower()
    if forced in ("light", "dark"):
        return forced == "light"
    try:
        import select, termios, tty
        fd = sys.stdin.fileno()
        old = termios.tcgetattr(fd)
        try:
            tty.setraw(fd)
            os.write(sys.stdout.fileno(), b"\x1b]11;?\x1b\\")
            buf, end = b"", time.time() + 0.25
            while time.time() < end and not (buf.endswith(b"\x07") or buf.endswith(b"\x1b\\")):
                r, _, _ = select.select([fd], [], [], 0.05)
                if r:
                    buf += os.read(fd, 64)
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)
        m = re.search(rb"rgb:([0-9a-fA-F]+)/([0-9a-fA-F]+)/([0-9a-fA-F]+)", buf)
        if not m:
            return False
        r, g, b = (int(v, 16) / (16 ** len(v) - 1) for v in m.groups())
        return 0.2126 * r + 0.7152 * g + 0.0722 * b > 0.5
    except Exception:
        return False


HELP = """
  Navigation      ↑/↓ j/k   PgUp/PgDn   g/G top/bottom
  Open            Enter     resume in a new terminal (cmux, tmux, Ghostty, iTerm, ...)
                  o         resume here, in this terminal (closes dashboard)
                  f         fork session into a new terminal
                  n         new Claude session in this session's folder
  Manage          r         rename
                  d         delete selected (or all marked)
                  space     mark / unmark      a  mark all shown
                  u         unmark all         E  mark empty sessions
                  *         pin / unpin (pinned stay on top)
  View            v         read transcript (less)
                  x         export transcript to ~/Downloads as Markdown
                  c         copy resume command to clipboard
  Filter          /         search (live)      Esc  clear search
                  p         cycle project      s    cycle sort
                  R         full re-read from disk (list auto-refreshes every 2s)
                  Esc / q   quit (Esc clears search first)
"""


# ---------------------------------------------------------------- text utils
def cw(c):
    if unicodedata.combining(c):
        return 0
    return 2 if unicodedata.east_asian_width(c) in "WF" else 1


def clean(s):
    s = re.sub(r"[\r\n\t]+", " ", str(s or ""))
    return "".join(c for c in s if c.isprintable())


def trunc(s, n, pad=False):
    if n <= 0:
        return ""
    s = clean(s)
    out, w = [], 0
    for c in s:
        x = cw(c)
        if w + x > n:
            while out and w + 1 > n:
                w -= cw(out.pop())
            out.append("…")
            w += 1
            break
        out.append(c)
        w += x
    r = "".join(out)
    return r + " " * (n - w) if pad else r


def fmt_size(b):
    for unit in ("B", "K", "M", "G"):
        if b < 1024 or unit == "G":
            return f"{b:.0f}{unit}" if unit == "B" else f"{b:.1f}{unit}"
        b /= 1024


def fmt_age(ts):
    if not ts:
        return "-"
    d = time.time() - ts
    if d < 60:
        return "now"
    if d < 3600:
        return f"{int(d // 60)}m"
    if d < 86400:
        return f"{int(d // 3600)}h"
    if d < 86400 * 30:
        return f"{int(d // 86400)}d"
    return datetime.fromtimestamp(ts).strftime("%b%d")


def fmt_dt(ts):
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else "-"


def iso_ts(s):
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def short_path(p):
    if not p:
        return "?"
    h = str(HOME)
    return "~" + p[len(h):] if p.startswith(h) else p


# ---------------------------------------------------------------- parsing
def text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for b in content:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_result":
                return ""
            if b.get("type") == "text":
                parts.append(b.get("text", ""))
        return "\n".join(parts)
    return ""


def is_real_prompt(t):
    s = t.strip()
    return bool(s) and not s.startswith("<") and not s.startswith("[Request interrupted")


def parse_file(p, info=None, offset=0):
    """Parse from byte offset, continuing a previous info. Returns (info, new_offset)."""
    info = dict(info) if info else dict(id=p.stem, path=str(p), folder=p.parent.name, cwd=None, branch=None,
                ai_title=None, custom_title=None, first=None, recent=[], prompts=0,
                created=None, version=None)
    with open(p, "rb") as f:
        f.seek(offset)
        for raw in f:
            if not raw.endswith(b"\n"):
                break  # half-written line: pick it up on the next refresh
            offset += len(raw)
            line = raw.decode("utf-8", "replace")
            if line.startswith('{"type":"custom-title"'):
                try:
                    info["custom_title"] = json.loads(line).get("customTitle") or info["custom_title"]
                except Exception:
                    pass
                continue
            if line.startswith('{"type":"ai-title"'):
                try:
                    info["ai_title"] = json.loads(line).get("aiTitle") or info["ai_title"]
                except Exception:
                    pass
                continue
            if '"type":"user"' not in line:
                continue
            try:
                d = json.loads(line)
            except Exception:
                continue
            if d.get("type") != "user" or d.get("isSidechain") or d.get("isMeta"):
                continue
            if not info["cwd"] and d.get("cwd"):
                info["cwd"] = d["cwd"]
            if d.get("gitBranch"):
                info["branch"] = d["gitBranch"]
            if d.get("version"):
                info["version"] = d["version"]
            if not info["created"] and d.get("timestamp"):
                info["created"] = iso_ts(d["timestamp"])
            t = text_of((d.get("message") or {}).get("content"))
            if not is_real_prompt(t):
                continue
            info["prompts"] += 1
            t = t.strip()[:400]
            if not info["first"]:
                info["first"] = t
            info["recent"] = (info["recent"] + [t])[-3:]
    return info, offset


def transcript(path):
    out = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if '"type":"user"' not in line and '"type":"assistant"' not in line:
                continue
            try:
                d = json.loads(line)
            except Exception:
                continue
            if d.get("isSidechain") or d.get("isMeta"):
                continue
            ty = d.get("type")
            msg = d.get("message") or {}
            if ty == "user":
                t = text_of(msg.get("content"))
                if is_real_prompt(t):
                    out.append(f"\n## You  ({d.get('timestamp', '')[:16].replace('T', ' ')})\n\n{t.strip()}\n")
            elif ty == "assistant":
                for b in msg.get("content") or []:
                    if isinstance(b, dict) and b.get("type") == "text" and b.get("text", "").strip():
                        out.append(f"\n## Claude\n\n{b['text'].strip()}\n")
                    elif isinstance(b, dict) and b.get("type") == "tool_use":
                        out.append(f"\n  · tool: {b.get('name')}\n")
    return "".join(out)


def load_json(p, default):
    try:
        return json.loads(Path(p).read_text())
    except Exception:
        return default


def save_json(p, data):
    APP.mkdir(parents=True, exist_ok=True)
    tmp = Path(f"{p}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data))
    tmp.replace(p)


def scan(progress=None, force=False):
    cache = load_json(CACHE, {})
    if force or cache.get("v") != CACHE_VER:
        cache = {"v": CACHE_VER, "files": {}}
    files = sorted(PROJECTS.glob("*/*.jsonl"))
    new_files, sessions = {}, []
    for i, p in enumerate(files):
        try:
            st = p.stat()
        except FileNotFoundError:
            continue
        key = str(p)
        c = cache["files"].get(key)
        if c and c["mtime"] == st.st_mtime and c["size"] == st.st_size:
            info, off = c["info"], c["off"]
        else:
            if progress:
                progress(i + 1, len(files))
            try:
                if c and st.st_size >= c["off"]:
                    info, off = parse_file(p, c["info"], c["off"])  # only new lines
                else:
                    info, off = parse_file(p)
            except FileNotFoundError:
                continue
        new_files[key] = {"mtime": st.st_mtime, "size": st.st_size, "off": off, "info": info}
        s = dict(info)
        s["size"] = st.st_size
        s["updated"] = st.st_mtime
        s["title"] = s["custom_title"] or s["ai_title"] or s["first"] or "(empty session)"
        s["project"] = short_path(s["cwd"]) if s["cwd"] else s["folder"]
        sessions.append(s)
    if new_files != cache["files"]:
        save_json(CACHE, {"v": CACHE_VER, "files": new_files})
    return sessions


# ---------------------------------------------------------------- actions
def rename_session(s, title):
    p = Path(s["path"])
    with open(p, "rb") as f:
        f.seek(0, 2)
        needs_nl = False
        if f.tell():
            f.seek(-1, 2)
            needs_nl = f.read(1) != b"\n"
    with open(p, "a", encoding="utf-8") as f:
        if needs_nl:
            f.write("\n")
        f.write(json.dumps({"type": "custom-title", "customTitle": title,
                            "sessionId": s["id"]}, ensure_ascii=False, separators=(",", ":")) + "\n")


def delete_session(s):
    p = Path(s["path"])
    if p.parent.parent != PROJECTS or p.suffix != ".jsonl":
        raise RuntimeError("refusing: path outside ~/.claude/projects")
    p.unlink(missing_ok=True)
    side = p.with_suffix("")  # per-session folder (subagents, tool results)
    if UUID_RE.match(side.name) and side.is_dir():
        shutil.rmtree(side)


# ---------------------------------------------------------------- terminals
MAC_APPS = {"ghostty": "Ghostty", "iterm": "iTerm", "wezterm": "WezTerm", "kitty": "kitty",
            "alacritty": "Alacritty", "terminal": "Terminal"}
# How each terminal takes a program to run. {} is the launcher script.
MAC_ARGS = {"ghostty": ["-e", "{}"], "wezterm": ["start", "--", "{}"], "kitty": ["{}"],
            "alacritty": ["-e", "{}"]}
LINUX_ARGS = {"ghostty": ["-e", "{}"], "wezterm": ["start", "--", "{}"], "kitty": ["{}"],
              "alacritty": ["-e", "{}"], "gnome-terminal": ["--", "{}"], "konsole": ["-e", "{}"],
              "xfce4-terminal": ["-x", "{}"], "foot": ["{}"], "x-terminal-emulator": ["-e", "{}"],
              "xterm": ["-e", "{}"]}
TERM_PROGRAMS = {"ghostty": "ghostty", "iTerm.app": "iterm", "Apple_Terminal": "terminal",
                 "WezTerm": "wezterm", "kitty": "kitty", "alacritty": "alacritty"}


def cmux_bin():
    if not os.environ.get("CMUX_WORKSPACE_ID"):
        return None
    return shutil.which("cmux") or shutil.which(os.environ.get("CMUX_BUNDLED_CLI_PATH") or "cmux")


def mac_app(name):
    app = MAC_APPS.get(name)
    for base in ("/Applications", str(HOME / "Applications"), "/System/Applications/Utilities"):
        if app and os.path.isdir(f"{base}/{app}.app"):
            return f"{base}/{app}.app"
    return None


def available_terminals():
    """Usable terminals, best first: the one we are in, then anything else installed."""
    forced = os.environ.get("SESSIONS_TERMINAL", "").lower()
    if forced == "here":
        return []
    found = []
    if os.environ.get("TMUX") and shutil.which("tmux"):
        found.append("tmux")
    if cmux_bin():
        found.append("cmux")
    if sys.platform == "darwin":
        gui = [n for n in MAC_APPS if mac_app(n)]
    elif os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
        gui = [n for n in LINUX_ARGS if shutil.which(n)]
    else:
        gui = []
    if os.environ.get("SSH_CONNECTION"):
        gui = []  # a window would open on the remote machine's screen
    current = TERM_PROGRAMS.get(os.environ.get("TERM_PROGRAM", ""))
    gui.sort(key=lambda n: n != current)  # stable: current terminal first
    found += gui
    if forced:
        found.sort(key=lambda n: n != forced)
    return found


def write_launcher(cmd, cwd):
    """One-shot script that runs cmd in the user's own shell, then leaves a shell open."""
    fd, path = tempfile.mkstemp(prefix="claude-session-", suffix=".command")
    shell = os.environ.get("SHELL") or "/bin/sh"
    inner = f"{cmd}; exec {shlex.quote(shell)} -l"
    with os.fdopen(fd, "w") as f:
        f.write("#!/bin/sh\n"
                'rm -f -- "$0"\n'
                "unset CLAUDECODE CLAUDE_CODE_ENTRYPOINT\n"
                f"cd {shlex.quote(cwd)} || exit 1\n"
                f"exec {shlex.quote(shell)} -l -i -c {shlex.quote(inner)}\n")
    os.chmod(path, 0o700)
    return path


def open_in(name, cmd, cwd, title):
    """Run cmd in a new window of the named terminal. Raises on failure."""
    if name == "cmux":
        subprocess.run([cmux_bin(), "new-workspace", "--name", title, "--cwd", cwd,
                        "--command", cmd, "--focus", "true"],
                       check=True, capture_output=True, timeout=10)
        return
    script = write_launcher(cmd, cwd)
    try:
        if name == "tmux":
            argv = ["tmux", "new-window", "-n", title[:30], "-c", cwd, shlex.quote(script)]
        elif sys.platform == "darwin":
            app = mac_app(name)
            if name in MAC_ARGS:
                argv = ["open", "-na", app, "--args"] + [a.format(script) for a in MAC_ARGS[name]]
            else:  # Terminal and iTerm open .command files directly
                argv = ["open", "-a", app, script]
        else:
            p = subprocess.Popen([name] + [a.format(script) for a in LINUX_ARGS[name]],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, start_new_session=True)
            try:
                if p.wait(timeout=0.7):
                    raise RuntimeError(f"{name} exited with {p.returncode}")
            except subprocess.TimeoutExpired:
                pass  # still running: the window is open
            return
        subprocess.run(argv, check=True, capture_output=True, timeout=10)
    except Exception:
        Path(script).unlink(missing_ok=True)
        raise


def open_new_terminal(cmd, cwd, title):
    """Try every available terminal in turn. Returns the one that worked, or None."""
    for name in available_terminals():
        try:
            open_in(name, cmd, cwd, title)
            return name
        except Exception:
            continue
    return None


def copy_text(text):
    for argv in (["pbcopy"], ["wl-copy"], ["xclip", "-selection", "clipboard"], ["xsel", "-ib"]):
        if shutil.which(argv[0]):
            try:
                subprocess.run(argv, input=text.encode(), check=True, timeout=3,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return True
            except Exception:
                continue
    return False


# ---------------------------------------------------------------- line editor
class LineEdit:
    """Editable text with a cursor."""

    def __init__(self, text=""):
        self.buf = list(clean(text))
        self.pos = len(self.buf)

    @property
    def text(self):
        return "".join(self.buf)

    def word_left(self):
        i = self.pos
        while i > 0 and self.buf[i - 1].isspace():
            i -= 1
        while i > 0 and not self.buf[i - 1].isspace():
            i -= 1
        return i

    def word_right(self):
        i, n = self.pos, len(self.buf)
        while i < n and self.buf[i].isspace():
            i += 1
        while i < n and not self.buf[i].isspace():
            i += 1
        return i

    def insert(self, ch):
        self.buf.insert(self.pos, ch)
        self.pos += 1

    def do(self, action):
        n = len(self.buf)
        if action == "left":
            self.pos = max(0, self.pos - 1)
        elif action == "right":
            self.pos = min(n, self.pos + 1)
        elif action == "home":
            self.pos = 0
        elif action == "end":
            self.pos = n
        elif action == "word_left":
            self.pos = self.word_left()
        elif action == "word_right":
            self.pos = self.word_right()
        elif action == "backspace" and self.pos:
            self.pos -= 1
            del self.buf[self.pos]
        elif action == "delete":
            del self.buf[self.pos:self.pos + 1]
        elif action == "kill_word":
            i = self.word_left()
            del self.buf[i:self.pos]
            self.pos = i
        elif action == "kill_start":
            del self.buf[:self.pos]
            self.pos = 0
        elif action == "kill_end":
            del self.buf[self.pos:]

    def window(self, room):
        """Visible slice and cursor column when only `room` columns fit."""
        start = 0
        while sum(map(cw, self.buf[start:self.pos])) > room - 1:
            start += 1
        out, used = [], 0
        for c in self.buf[start:]:
            if used + cw(c) > room:
                break
            out.append(c)
            used += cw(c)
        return "".join(out), sum(map(cw, self.buf[start:self.pos]))


EDIT_KEYS = {
    curses.KEY_LEFT: "left", curses.KEY_RIGHT: "right", curses.KEY_HOME: "home", curses.KEY_END: "end",
    curses.KEY_BACKSPACE: "backspace", curses.KEY_DC: "delete", curses.KEY_SLEFT: "word_left",
    curses.KEY_SRIGHT: "word_right", "\x7f": "backspace", "\b": "backspace", "\x01": "home",
    "\x05": "end", "\x02": "left", "\x06": "right", "\x04": "delete", "\x17": "kill_word",
    "\x15": "kill_start", "\x0b": "kill_end",
}
# What follows Esc for Option/Alt/Ctrl + arrow keys in common terminals
ESC_KEYS = {"b": "word_left", "f": "word_right", "\x7f": "kill_word", "[D": "left", "[C": "right",
            "[H": "home", "[F": "end", "[1;3D": "word_left", "[1;3C": "word_right",
            "[1;5D": "word_left", "[1;5C": "word_right", "[1;9D": "word_left", "[1;9C": "word_right",
            "[3~": "delete"}
NAMED_KEYS = {b"kLFT3": "word_left", b"kRIT3": "word_right", b"kLFT5": "word_left", b"kRIT5": "word_right"}


# ---------------------------------------------------------------- UI
class App:
    def __init__(self, scr):
        self.scr = scr
        self.sessions = []
        self.view = []
        self.sel = 0
        self.top = 0
        self.query = ""
        self.sort = 0
        self.project = None
        self.marked = set()
        self.state = load_json(STATE, {"pinned": []})
        self.status = ""
        self.exec_after = None

    # -- drawing helpers
    def put(self, y, x, s, attr=0):
        h, w = self.scr.getmaxyx()
        if y < 0 or y >= h or x >= w:
            return 0
        t = trunc(s, w - x - (1 if y == h - 1 else 0))
        try:
            self.scr.addstr(y, x, t, attr)
        except curses.error:
            pass
        return sum(cw(c) for c in t)

    def puts(self, y, x, segs):
        """Draw [(text, attr), ...] left to right; returns end x."""
        for text, attr in segs:
            x += self.put(y, x, text, attr)
        return x

    def hline(self, y, x, n, attr):
        try:
            self.scr.hline(y, x, curses.ACS_HLINE | attr, max(0, n))
        except curses.error:
            pass

    def vline(self, y, x, n, attr):
        try:
            self.scr.vline(y, x, curses.ACS_VLINE | attr, max(0, n))
        except curses.error:
            pass

    def setup_colors(self):
        B = curses.A_BOLD
        names = ["accent", "muted", "faint", "text", "proj", "live", "pin", "ok", "err",
                 "line", "chip", "chip_danger", "sel", "sel_edge", "sel_proj", "sel_muted",
                 "sel_live", "sel_pin"]
        self.C = {n: 0 for n in names}
        self.C.update(muted=curses.A_DIM, faint=curses.A_DIM, sel=curses.A_REVERSE,
                      sel_edge=curses.A_REVERSE, sel_proj=curses.A_REVERSE,
                      sel_muted=curses.A_REVERSE, sel_live=curses.A_REVERSE,
                      sel_pin=curses.A_REVERSE, chip=curses.A_REVERSE, chip_danger=curses.A_REVERSE)
        if not curses.has_colors():
            return
        curses.start_color()
        try:
            curses.use_default_colors()
            D = -1
        except curses.error:
            D = curses.COLOR_BLACK
        if curses.COLORS >= 256:
            if LIGHT:
                P = dict(accent=166, muted=243, faint=249, proj=61, live=28, pin=172, ok=28,
                         err=160, line=250, chip_bg=254, danger_bg=224, sel_bg=223)
            else:
                P = dict(accent=209, muted=245, faint=240, proj=110, live=114, pin=221, ok=114,
                         err=203, line=238, chip_bg=236, danger_bg=52, sel_bg=237)
        else:
            K = curses
            P = dict(accent=K.COLOR_RED, muted=D, faint=D, proj=K.COLOR_BLUE, live=K.COLOR_GREEN,
                     pin=K.COLOR_YELLOW, ok=K.COLOR_GREEN, err=K.COLOR_RED, line=D,
                     chip_bg=K.COLOR_WHITE if LIGHT else K.COLOR_BLACK, danger_bg=K.COLOR_RED,
                     sel_bg=K.COLOR_YELLOW if LIGHT else K.COLOR_BLUE)
        pairs = {}

        def mk(fg, bg=D):
            if (fg, bg) not in pairs:
                n = len(pairs) + 1
                curses.init_pair(n, fg, bg)
                pairs[(fg, bg)] = curses.color_pair(n)
            return pairs[(fg, bg)]

        dim = curses.A_DIM if curses.COLORS < 256 else 0
        sb = P["sel_bg"]
        self.C.update(
            accent=mk(P["accent"]), muted=mk(P["muted"]) | dim, faint=mk(P["faint"]) | dim,
            text=mk(D), proj=mk(P["proj"]), live=mk(P["live"]) | B, pin=mk(P["pin"]),
            ok=mk(P["ok"]) | B, err=mk(P["err"]) | B, line=mk(P["line"]) | dim,
            chip=mk(P["accent"], P["chip_bg"]) | B, chip_danger=mk(P["err"], P["danger_bg"]) | B,
            sel=mk(D, sb) | B, sel_edge=mk(P["accent"], sb) | B, sel_proj=mk(P["proj"], sb),
            sel_muted=mk(P["muted"], sb), sel_live=mk(P["live"], sb) | B, sel_pin=mk(P["pin"], sb),
        )

    def reload(self, quiet=False, force=False):
        h, w = self.scr.getmaxyx()

        def progress(i, n):
            self.scr.erase()
            msg = f"◆  Indexing sessions…  {i}/{n}"
            self.put(h // 2, max(0, (w - len(msg)) // 2), msg, self.C["accent"] | curses.A_BOLD)
            self.scr.refresh()

        cur = self.cur()
        self.sessions = scan(None if quiet else progress, force)
        ids = {s["id"] for s in self.sessions}
        self.marked &= ids
        self.refilter(keep=cur["id"] if cur else None)

    def projects(self):
        return sorted({s["project"] for s in self.sessions})

    def refilter(self, keep=None):
        q = self.query.lower()
        pins = set(self.state.get("pinned", []))
        v = [s for s in self.sessions
             if (not self.project or s["project"] == self.project)
             and (not q or q in " ".join(filter(None, [s["title"], s["project"], s["id"],
                                                         s["first"] or "", s["branch"] or ""])).lower())]
        key = SORTS[self.sort]
        if key == "recent":
            v.sort(key=lambda s: -s["updated"])
        elif key == "created":
            v.sort(key=lambda s: -(s["created"] or 0))
        elif key == "prompts":
            v.sort(key=lambda s: -s["prompts"])
        elif key == "size":
            v.sort(key=lambda s: -s["size"])
        else:
            v.sort(key=lambda s: s["title"].lower())
        v.sort(key=lambda s: s["id"] not in pins)  # stable: pinned first
        self.view = v
        if keep:
            for i, s in enumerate(v):
                if s["id"] == keep:
                    self.sel = i
                    break
        self.sel = max(0, min(self.sel, len(v) - 1))

    def cur(self):
        return self.view[self.sel] if self.view and 0 <= self.sel < len(self.view) else None

    def draw(self):
        scr, C = self.scr, self.C
        scr.erase()
        h, w = scr.getmaxyx()
        if h < 8 or w < 40:
            self.put(0, 0, "Terminal too small", C["err"])
            scr.refresh()
            return

        # ---- header: brand left, view settings right
        total = sum(s["size"] for s in self.sessions)
        count = (f"{len(self.view)} of {len(self.sessions)}" if len(self.view) != len(self.sessions)
                 else f"{len(self.sessions)} sessions")
        self.puts(0, 1, [("◆ ", C["accent"] | curses.A_BOLD), ("Claude Sessions", C["text"] | curses.A_BOLD),
                         ("   " + count + " · " + fmt_size(total) + " · auto-refresh", C["muted"])])
        right = []
        if self.query:
            right += [("search ", C["muted"]), (self.query, C["accent"] | curses.A_BOLD), ("   ", 0)]
        right += [("sort ", C["muted"]), (SORTS[self.sort], C["text"] | curses.A_BOLD), ("   ", 0),
                  ("project ", C["muted"]), (self.project or "all", C["text"] | curses.A_BOLD)]
        rw = sum(len(t) for t, _ in right)
        if rw < w - 40:
            self.puts(0, w - rw - 2, right)

        # ---- column layout
        preview = w >= 110
        lw = int(w * 0.6) if preview else w - 1
        show_proj = lw >= 70
        pw = 20 if lw >= 100 else 15
        meta_w = 7 + 6 + 8          # age, msgs, size
        tw = max(10, lw - 5 - meta_w - (pw + 2 if show_proj else 0))
        x_proj = 5 + tw + 2
        x_meta = x_proj + (pw if show_proj else -2)
        hdr = [("TITLE", 5)] + ([("PROJECT", x_proj)] if show_proj else [])
        for t, x in hdr:
            self.put(2, x, t, C["faint"] | curses.A_BOLD)
        self.put(2, x_meta, f"{'AGE':>7}{'MSGS':>6}{'SIZE':>8}", C["faint"] | curses.A_BOLD)

        # ---- rows
        top_y, rows = 3, h - 5
        if self.sel < self.top:
            self.top = self.sel
        if self.sel >= self.top + rows:
            self.top = self.sel - rows + 1
        pins = set(self.state.get("pinned", []))
        now = time.time()
        for i in range(rows):
            idx = self.top + i
            if idx >= len(self.view):
                break
            s, y = self.view[idx], top_y + i
            sel = idx == self.sel
            live = now - s["updated"] < 120
            if sel:
                self.put(y, 0, " " * lw, C["sel"])
                self.put(y, 0, "▌", C["sel_edge"])
            if s["id"] in self.marked:
                self.put(y, 1, "✓", (C["sel_live"] if sel else C["ok"]))
            if s["id"] in pins:
                self.put(y, 3, "★", C["sel_pin"] if sel else C["pin"])
            tattr = C["sel"] if sel else (C["faint"] if s["prompts"] == 0 else C["text"])
            self.put(y, 5, trunc(s["title"], tw), tattr)
            if show_proj:
                self.put(y, x_proj, trunc(s["project"], pw), C["sel_proj"] if sel else C["proj"])
            age = "● live" if live else fmt_age(s["updated"])
            self.put(y, x_meta, f"{age:>7}", (C["sel_live"] if sel else C["live"]) if live
                     else (C["sel_muted"] if sel else C["muted"]))
            self.put(y, x_meta + 7, f"{s['prompts']:>6}{fmt_size(s['size']):>8}",
                     C["sel_muted"] if sel else C["muted"])
        if not self.view:
            self.puts(top_y + 1, 5, [("No sessions match ", C["muted"]),
                                     (f"'{self.query}'" if self.query else "", C["accent"]),
                                     ("  ·  esc to clear" if self.query else "", C["faint"])])

        if preview:
            self.vline(1, lw + 1, h - 3, C["line"])
            self.draw_preview(lw + 3, w - lw - 4, h)

        self.draw_footer(h, w)
        scr.refresh()

    def draw_footer(self, h, w):
        C = self.C
        y = h - 2
        self.hline(y, 0, w, C["line"])
        if self.status:
            msg = self.status.strip()
            bad = any(k in msg.lower() for k in ("fail", "missing", "needs", "error", "can't"))
            self.put(y, 1, f" {'✗' if bad else '✓'}  {msg} ", C["err"] if bad else C["ok"])
        elif self.cur():
            s = self.cur()
            self.puts(y, 1, [(" ", 0), (short_path(s["cwd"]) if s["cwd"] else s["folder"], C["proj"]),
                             (f"  ·  {s['branch']}" if s.get("branch") and s["branch"] != "HEAD" else "", C["muted"]),
                             (" ", 0)])
        pos = [(" ", 0)]
        if self.marked:
            pos += [(f"{len(self.marked)} marked", C["ok"]), ("  ·  ", C["faint"])]
        pos += [(str(self.sel + 1 if self.view else 0), C["text"] | curses.A_BOLD),
                (f" / {len(self.view)} ", C["muted"])]
        self.puts(y, w - 2 - sum(len(t) for t, _ in pos), pos)

        # key chips, lowest priority dropped first when narrow
        keys = [("⏎", "open"), ("o", "here"), ("f", "fork"), ("n", "new"), ("r", "rename"),
                ("d", "delete"), ("␣", "mark"), ("/", "search"), ("*", "pin"), ("v", "read"),
                ("p", "project"), ("s", "sort")]
        self.chips(h - 1, w, keys, [("?", "help"), ("esc", "quit")])

    def chips(self, y, w, keys, tail=()):
        C = self.C
        kw = lambda k: sum(cw(c) for c in k)
        chip_w = lambda k, l: kw(k) + 2 + 1 + len(l) + 3
        budget = w - 2 - sum(chip_w(k, l) for k, l in tail)
        shown = []
        for k, l in keys:
            if chip_w(k, l) > budget:
                break
            shown.append((k, l))
            budget -= chip_w(k, l)
        x = 1
        for k, l in list(shown) + list(tail):
            danger = l in ("delete", "yes")
            primary = l in ("open", "resume", "yes")
            x += self.put(y, x, f" {k} ", C["chip_danger"] if danger else C["chip"])
            x += self.put(y, x, " " + l, (C["text"] | curses.A_BOLD) if primary else C["muted"])
            x += 3

    def draw_preview(self, x, pw, h):
        C = self.C
        s = self.cur()
        if not s:
            return
        lines = []
        for t in self.wrap(s["title"], pw, 2):
            lines.append([(t, C["accent"] | curses.A_BOLD)])
        if s["custom_title"] and s["ai_title"] and s["ai_title"] != s["custom_title"]:
            lines.append([("was: " + s["ai_title"], C["faint"])])
        lines.append([])

        def row(label, value, attr=None):
            lines.append([(f"{label:<9}", C["muted"]), (value, attr if attr is not None else C["text"])])

        row("folder", short_path(s["cwd"]) if s["cwd"] else "(unknown)", C["proj"])
        if s.get("branch"):
            row("branch", s["branch"])
        row("prompts", f"{s['prompts']}", C["text"] | curses.A_BOLD)
        lines[-1] += [("   ·   ", C["faint"]), (fmt_size(s["size"]), C["text"])]
        row("created", fmt_dt(s["created"]))
        live = time.time() - s["updated"] < 120
        row("updated", fmt_dt(s["updated"]) + ("   ● live" if live else ""), C["live"] if live else None)
        row("id", s["id"], C["faint"])
        lines.append([])

        def section(title):
            lines.append([("▍", C["accent"]), (title, C["muted"] | curses.A_BOLD)])

        section("FIRST PROMPT")
        for t in self.wrap(s["first"] or "(none)", pw - 2, 6):
            lines.append([("  " + t, C["text"])])
        rec = [r for r in s["recent"] if r != s["first"]]
        if rec:
            lines.append([])
            section("LATEST")
            for r in rec[::-1]:
                for j, t in enumerate(self.wrap(r, pw - 4, 3)):
                    lines.append([("  › " if j == 0 else "    ", C["accent"]), (t, C["text"])])
        y = 1
        for segs in lines:
            if y >= h - 2:
                break
            self.puts(y, x, [(trunc(t, pw), a) for t, a in segs])
            y += 1

    @staticmethod
    def wrap(text, width, max_lines):
        out = textwrap.wrap(" ".join(clean(text).split()), max(10, width)) or [""]
        if len(out) > max_lines:
            out = out[:max_lines]
            out[-1] = trunc(out[-1] + " …", width)
        return out

    # -- input helpers
    def ask(self, label, init="", on_change=None):
        """Single-line editor on the bottom row. Returns str, or None on Esc."""
        ed = LineEdit(init)
        try:
            curses.curs_set(1)
        except curses.error:
            pass
        try:
            while True:
                h, w = self.scr.getmaxyx()
                self.scr.move(h - 1, 0)
                self.scr.clrtoeol()
                x = self.puts(h - 1, 1, [(f" {label} ", self.C["chip"]), ("  ", 0)])
                shown, col = ed.window(max(5, w - x - 2))
                self.put(h - 1, x, shown, self.C["text"] | curses.A_BOLD)
                if not ed.buf:
                    self.put(h - 1, x + 1, "⏎ done · esc cancel", self.C["faint"])
                try:
                    self.scr.move(h - 1, min(w - 1, x + col))
                except curses.error:
                    pass
                self.scr.refresh()
                ch = self.scr.get_wch()
                before = ed.text
                if ch in ("\n", "\r", curses.KEY_ENTER):
                    return ed.text
                if ch == "\x1b":
                    seq = self.rest_of_escape()
                    if not seq:
                        return None
                    ed.do(ESC_KEYS.get(seq))
                elif ch in EDIT_KEYS:
                    ed.do(EDIT_KEYS[ch])
                elif isinstance(ch, str):
                    if ch.isprintable():
                        ed.insert(ch)
                elif ch == curses.KEY_RESIZE:
                    self.draw()
                else:
                    ed.do(NAMED_KEYS.get(curses.keyname(ch)))
                if on_change and ed.text != before:
                    on_change(ed.text)
                    self.draw()
        finally:
            try:
                curses.curs_set(0)
            except curses.error:
                pass

    def rest_of_escape(self):
        """Characters that arrived together with Esc; empty for a plain Esc press."""
        seq = ""
        self.scr.timeout(25)
        try:
            while len(seq) < 8:
                ch = self.scr.get_wch()
                if not isinstance(ch, str):
                    break
                seq += ch
                if seq[0] not in "[O" or (len(seq) > 1 and (ch.isalpha() or ch == "~")):
                    break
        except curses.error:
            pass
        finally:
            self.scr.timeout(-1)
        return seq

    def confirm(self, msg):
        """Enter = yes, Esc = no. Other keys are ignored."""
        h, w = self.scr.getmaxyx()
        y = h - 2
        self.scr.move(y, 0)
        self.scr.clrtoeol()
        self.hline(y, 0, w, self.C["line"])
        self.put(y, 1, f" ⚠  {msg.strip()} ", self.C["err"])
        self.scr.move(h - 1, 0)
        self.scr.clrtoeol()
        self.chips(h - 1, w, [("⏎", "yes"), ("esc", "cancel")])
        self.scr.refresh()
        while True:
            ch = self.scr.get_wch()
            if ch in ("\n", "\r", curses.KEY_ENTER):
                return True
            if ch == "\x1b":
                return False

    def pager(self, text):
        # private temp file, removed as soon as the pager closes
        with tempfile.NamedTemporaryFile("w", suffix=".md", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            curses.endwin()
            if shutil.which("less"):
                subprocess.call(["less", "-R", "+G", f.name])
            else:
                print(text)
                input("\nPress Enter to go back ")
        self.scr.refresh()

    def help(self):
        C = self.C
        self.scr.erase()
        h, w = self.scr.getmaxyx()
        self.puts(0, 1, [("◆ ", C["accent"] | curses.A_BOLD), ("Keyboard shortcuts", C["text"] | curses.A_BOLD)])
        self.hline(1, 0, w, C["line"])
        y = 3
        for line in HELP.strip("\n").splitlines():
            section, key, desc = line[:18].strip(), line[18:28].strip(), line[28:].strip()
            if section:
                if y > 3:
                    y += 1
                self.put(y, 3, section.upper(), C["muted"] | curses.A_BOLD)
            self.puts(y, 20, [(f"{key:<10}", C["accent"] | curses.A_BOLD), (desc, C["text"])])
            y += 1
        self.hline(h - 2, 0, w, C["line"])
        self.puts(h - 1, 1, [(" any key ", C["chip"]), ("  back to sessions", C["muted"])])
        self.scr.refresh()
        self.scr.get_wch()

    # -- actions
    def open_session(self, cwd, argv, title, here=False):
        """Run argv in a new terminal, or in this one. True means the dashboard should close."""
        if not cwd or not os.path.isdir(cwd):
            self.status = f" Folder missing: {cwd}. Can't open a session there."
            return False
        if not shutil.which("claude"):
            self.status = " claude command missing from PATH. Is Claude Code installed?"
            return False
        if not here:
            used = open_new_terminal(shlex.join(argv), cwd, title)
            if used:
                self.status = f" Opened '{title}' in {MAC_APPS.get(used, used)}"
                return False
        self.exec_after = (cwd, argv)  # no other terminal available: use this one
        return True

    def targets(self):
        if self.marked:
            return [s for s in self.sessions if s["id"] in self.marked]
        c = self.cur()
        return [c] if c else []

    def run(self):
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        self.setup_colors()
        self.scr.keypad(True)
        self.reload()
        idle = 0
        while True:
            self.draw()
            self.scr.timeout(REFRESH_MS)
            try:
                ch = self.scr.get_wch()
            except KeyboardInterrupt:
                return
            except curses.error:  # no key pressed: auto-refresh
                idle += 1
                if idle >= 2:
                    self.status = ""
                self.reload(quiet=True)
                continue
            finally:
                self.scr.timeout(-1)  # prompts, confirms and help wait for a key
            idle = 0
            self.status = ""
            s = self.cur()
            n = len(self.view)
            h, _ = self.scr.getmaxyx()
            page = max(1, h - 5)
            if ch in ("q", "Q"):
                return
            elif ch in (curses.KEY_DOWN, "j"):
                self.sel = min(n - 1, self.sel + 1)
            elif ch in (curses.KEY_UP, "k"):
                self.sel = max(0, self.sel - 1)
            elif ch == curses.KEY_NPAGE:
                self.sel = min(n - 1, self.sel + page)
            elif ch == curses.KEY_PPAGE:
                self.sel = max(0, self.sel - page)
            elif ch in ("g", curses.KEY_HOME):
                self.sel = 0
            elif ch in ("G", curses.KEY_END):
                self.sel = max(0, n - 1)
            elif ch == "?":
                self.help()
            elif ch == "R":
                self.reload(force=True)
                self.status = " Reloaded"
            elif ch == "/":
                old = self.query

                def live(q):
                    self.query = q
                    self.sel = 0
                    self.refilter()
                res = self.ask("search", self.query, on_change=live)
                if res is None:
                    self.query = old
                    self.refilter()
            elif ch == "\x1b":  # Esc: clear search first, otherwise close dashboard
                if self.query:
                    self.query = ""
                    self.refilter(keep=s["id"] if s else None)
                else:
                    return
            elif ch == "s":
                self.sort = (self.sort + 1) % len(SORTS)
                self.refilter(keep=s["id"] if s else None)
            elif ch == "p":
                ps = [None] + self.projects()
                self.project = ps[(ps.index(self.project) + 1) % len(ps)] if self.project in ps else None
                self.sel = 0
                self.refilter()
            elif ch == " " and s:
                self.marked ^= {s["id"]}
                self.sel = min(n - 1, self.sel + 1)
            elif ch == "a":
                self.marked |= {x["id"] for x in self.view}
            elif ch == "u":
                self.marked.clear()
            elif ch == "E":
                empties = {x["id"] for x in self.view if x["prompts"] == 0}
                self.marked |= empties
                self.status = f" Marked {len(empties)} empty sessions. Press d to delete them."
            elif ch == "*" and s:
                pins = set(self.state.get("pinned", []))
                pins ^= {s["id"]}
                self.state["pinned"] = sorted(pins)
                save_json(STATE, self.state)
                self.refilter(keep=s["id"])
            elif ch == "r" and s:
                t = self.ask("rename", s["custom_title"] or s["title"] if s["prompts"] else "")
                if t and t.strip():
                    rename_session(s, t.strip())
                    self.reload()
                    self.status = f" Renamed to '{t.strip()}'"
            elif ch == "d":
                tg = self.targets()
                if not tg:
                    continue
                live = [x for x in tg if time.time() - x["updated"] < 120]
                what = f"'{trunc(tg[0]['title'], 50)}'" if len(tg) == 1 else f"{len(tg)} marked sessions"
                warn = "  (one looks LIVE right now!)" if live else ""
                if self.confirm(f" Delete {what} permanently?{warn}"):
                    errs = 0
                    for x in tg:
                        try:
                            delete_session(x)
                        except Exception:
                            errs += 1
                    pins = set(self.state.get("pinned", [])) - {x["id"] for x in tg}
                    self.state["pinned"] = sorted(pins)
                    save_json(STATE, self.state)
                    self.marked.clear()
                    self.reload()
                    self.status = f" Deleted {len(tg) - errs} session(s)" + (f", {errs} failed" if errs else "")
            elif ch in ("\n", "\r", curses.KEY_ENTER, "o", "f") and s:
                argv = ["claude", "--resume", s["id"]] + (["--fork-session"] if ch == "f" else [])
                title = ("fork: " if ch == "f" else "") + trunc(s["title"], 40)
                if self.open_session(s["cwd"], argv, title, here=ch == "o"):
                    return
            elif ch == "n" and s:
                if self.open_session(s["cwd"], ["claude"], "new: " + os.path.basename(s["cwd"] or "")):
                    return
            elif ch == "c" and s:
                cmd = f"cd {shlex.quote(s['cwd'] or '.')} && claude --resume {s['id']}"
                self.status = (" Copied: " if copy_text(cmd) else " Clipboard tool missing. Run: ") + cmd
            elif ch == "v" and s:
                self.pager(f"# {s['title']}\n" + transcript(s["path"]))
            elif ch == "x" and s:
                safe = re.sub(r"[^\w\- ]+", "", s["title"])[:60].strip().replace(" ", "-") or s["id"]
                folder = HOME / "Downloads"
                out = (folder if folder.is_dir() else HOME) / f"claude-session-{safe}.md"
                out.write_text(f"# {s['title']}\n\nSession `{s['id']}` · {short_path(s['cwd'])}\n"
                               + transcript(s["path"]), encoding="utf-8")
                self.status = f" Exported to {short_path(str(out))}"


def print_list():
    for s in sorted(scan(), key=lambda s: -s["updated"]):
        print(f"{s['id']}  {fmt_age(s['updated']):>5}  {s['prompts']:>4}  {s['project']:<28}  {clean(s['title'])[:70]}")


def launch():
    cmd = shlex.join([sys.executable, os.path.abspath(__file__)])
    if os.environ.get("CLAUDE_CONFIG_DIR"):
        cmd = shlex.join(["env", f"CLAUDE_CONFIG_DIR={CLAUDE_DIR}"]) + " " + cmd
    used = open_new_terminal(cmd, os.getcwd(), "Claude Sessions")
    print(f"Session dashboard opened in {MAC_APPS.get(used, used)}." if used else
          "No terminal could be opened from here. Run `claude --session` in a terminal instead.")


def main():
    args = sys.argv[1:]
    unknown = [a for a in args if a not in ("--list", "--launch", "--version", "--help", "-h")]
    if unknown:
        sys.exit(f"Unknown option: {unknown[0]}. Try --help.")
    if "--help" in args or "-h" in args:
        print(__doc__.strip())
        return
    if "--version" in args:
        print(f"claude-session-dashboard {VERSION}")
        return
    if "--launch" in args:
        launch()
        return
    if "--list" in args or not (sys.stdin.isatty() and sys.stdout.isatty()):
        print_list()
        return
    signal.signal(signal.SIGHUP, signal.SIG_DFL)  # closing the tab always ends the process
    os.environ.setdefault("ESCDELAY", "25")
    global LIGHT
    LIGHT = detect_light()
    holder = {}

    def wrapped(scr):
        app = App(scr)
        app.run()
        holder["exec"] = app.exec_after

    curses.wrapper(wrapped)
    if holder.get("exec"):
        cwd, argv = holder["exec"]
        os.chdir(cwd)
        print(f"→ {' '.join(argv)}  (in {short_path(cwd)})")
        os.execvp(argv[0], argv)


if __name__ == "__main__":
    main()
