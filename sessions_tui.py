#!/usr/bin/env python3
"""Claude Code session dashboard - terminal UI.

Usage:
  claude --session            open the dashboard (shell function added by setup.sh)
  claude-sessions             same thing, without the shell function
  claude-sessions --launch    open the dashboard in a new terminal, or bring the open one forward (used by /session)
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
import fcntl
import json
import locale
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unicodedata
from datetime import datetime
from pathlib import Path

VERSION = "1.0.1"
HOME = Path.home()
CLAUDE_DIR = Path(os.path.abspath(Path(os.environ.get("CLAUDE_CONFIG_DIR") or HOME / ".claude").expanduser()))
PROJECTS = CLAUDE_DIR / "projects"
APP = CLAUDE_DIR / "session-dashboard"
CACHE = APP / "cache.json"
STATE = APP / "state.json"
CACHE_VER = 5
REFRESH_MS = 2000  # auto-refresh interval
# Sent to its own terminal when /session finds this dashboard open: a bell, and a desktop
# notification (OSC 9) that marks this tab. Terminals without OSC 9 ignore it.
PING = b"\x07\x1b]9;Claude Sessions: the session dashboard is here\x07"
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
SORTS = ["recent", "created", "prompts", "size", "title"]
LIGHT = False  # set in main() from the terminal's real background colour


def detect_light():
    """Ask the terminal for its background colour (OSC 11). Override: SESSIONS_THEME=light|dark."""
    forced = os.environ.get("SESSIONS_THEME", "").lower()
    if forced in ("light", "dark"):
        return forced == "light"
    if os.environ.get("TERM", "dumb") in ("dumb", "unknown", ""):
        return False
    try:
        import select, termios, tty
        fd = sys.stdin.fileno()
        old = termios.tcgetattr(fd)
        try:
            tty.setraw(fd)
            os.write(sys.stdout.fileno(), b"\x1b]11;?\x1b\\")
            buf, end = b"", time.time() + 0.5
            while time.time() < end and not (buf.endswith(b"\x07") or buf.endswith(b"\x1b\\")):
                r, _, _ = select.select([fd], [], [], 0.05)
                if r:
                    buf += os.read(fd, 64)
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)
        m = re.search(rb"rgb:([0-9a-fA-F]+)/([0-9a-fA-F]+)/([0-9a-fA-F]+)", buf)
        if not m:
            global LATE_REPLY
            LATE_REPLY = True
            return False
        r, g, b = (int(v, 16) / (16 ** len(v) - 1) for v in m.groups())
        return 0.2126 * r + 0.7152 * g + 0.0722 * b > 0.5
    except Exception:
        return False


HELP = """
  Navigation      ↑/↓ j/k   PgUp/PgDn   g/G top/bottom
  Open            Enter     resume in a new terminal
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
                  R         full re-read from disk (auto: 2s)
                  Esc / q   quit (Esc clears search first)
"""


# ---------------------------------------------------------------- text utils
LATE_REPLY = False  # the terminal did not answer the colour query in time
PASTE_ON = False
ASCII_ONLY = False  # set in main() when the terminal's encoding is not UTF-8
ASCII_MAP = str.maketrans({"▌": "|", "✓": "v", "★": "*", "●": "*", "⏎": "Enter", "…": "~", "·": "-",
                           "◆": "*", "⚠": "!", "✗": "x", "›": ">", "▍": "|", "↑": "^", "↓": "v", "→": "->"})


def cw(c):
    if unicodedata.category(c) in ("Mn", "Me", "Mc", "Cf"):  # marks and joiners take no column
        return 0
    return 2 if unicodedata.east_asian_width(c) in "WF" else 1


def clean(s):
    s = re.sub(r"[\r\n\t]+", " ", str(s or ""))
    return "".join(c for c in s if c.isprintable())


def edit_text(s):
    """Text for the line editor: like clean(), but keeps the joiners inside emoji and some scripts,
    and turns every kind of space into a plain one."""
    return "".join(" " if c in "\r\n\t" or unicodedata.category(c) == "Zs" else c
                   for c in s if c.isprintable() or c in "\r\n\t\u200c\u200d" or unicodedata.category(c) == "Zs")


CONTROL_RE = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\ud800-\udfff\u202a-\u202e\u2066-\u2069]")


def safe_text(s):
    """Text for files and the pager: keeps newlines and tabs, drops escape and other control
    characters and lone surrogates, so a transcript cannot drive the terminal."""
    return CONTROL_RE.sub("", s) if isinstance(s, str) else ""


def sstr(v):
    return v if isinstance(v, str) else None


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
    if d >= 86400 * 30:
        try:
            return datetime.fromtimestamp(ts).strftime("%b%d")
        except (ValueError, OverflowError, OSError):
            return "-"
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
    try:
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else "-"
    except (ValueError, OverflowError, OSError):
        return "-"


def iso_ts(s):
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def short_path(p):
    if not p:
        return "?"
    h = str(HOME).rstrip(os.sep)
    if h and (p == h or p.startswith(h + os.sep)):
        return "~" + p[len(h):]
    return p


# ---------------------------------------------------------------- parsing
def text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for b in content:
            if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str):
                parts.append(b["text"])
        return "\n".join(parts)
    return ""


def is_real_prompt(t):
    s = t.strip()
    return bool(s) and not s.startswith("<") and not s.startswith("[Request interrupted")


# Records Claude Code writes before anything has been said. Any other record means "not empty".
BLANK_TYPES = ("file-history-snapshot", "mode", "permission-mode", "session-owner", "cost-state")


def new_info(p):
    return dict(id=p.stem, path=str(p), folder=p.parent.name, cwd=None, branch=None,
                ai_title=None, custom_title=None, first=None, recent=[], prompts=0, msgs=0, other=0,
                created=None, version=None)


def valid_info(i):
    """Cached info that does not look exactly right is thrown away and re-parsed."""
    try:
        base = new_info(Path("/x/y"))
        if not isinstance(i, dict) or set(i) != set(base):
            return False
        for k in ("id", "path", "folder"):
            if not isinstance(i[k], str):
                return False
        for k in ("cwd", "branch", "ai_title", "custom_title", "first", "version"):
            if i[k] is not None and not isinstance(i[k], str):
                return False
        if not isinstance(i["recent"], list) or not all(isinstance(x, str) for x in i["recent"]):
            return False
        if i["created"] is not None and not isinstance(i["created"], (int, float)):
            return False
        return all(type(i[k]) is int for k in ("prompts", "msgs", "other"))
    except Exception:
        return False


def is_empty(s):
    """Certainly empty: no message, no name, and nothing in the file that we could not read."""
    return not (s["msgs"] or s["prompts"] or s["other"] or s["unread"] or s["custom_title"])


def handle_line(info, line):
    try:
        d = json.loads(line)
    except RecursionError:
        info["other"] += 1
        return True  # absurdly nested: skip the line
    except ValueError:
        return False
    ty = d.get("type") if isinstance(d, dict) else None
    if ty not in BLANK_TYPES:
        info["other"] += 1
    if not isinstance(d, dict):
        return True
    if ty == "custom-title":
        info["custom_title"] = sstr(d.get("customTitle")) or info["custom_title"]
        return True
    if ty == "ai-title":
        info["ai_title"] = sstr(d.get("aiTitle")) or info["ai_title"]
        return True
    if ty in ("user", "assistant"):
        info["msgs"] += 1
    if ty != "user" or d.get("isSidechain") or d.get("isMeta"):
        return True
    if not info["cwd"] and sstr(d.get("cwd")):
        info["cwd"] = d["cwd"]
    if sstr(d.get("gitBranch")):
        info["branch"] = d["gitBranch"]
    if sstr(d.get("version")):
        info["version"] = d["version"]
    if not info["created"] and sstr(d.get("timestamp")):
        info["created"] = iso_ts(d["timestamp"])
    msg = d.get("message")
    t = text_of(msg.get("content") if isinstance(msg, dict) else None)
    if not is_real_prompt(t):
        return True
    info["prompts"] += 1
    t = t.strip()[:400]
    if not info["first"]:
        info["first"] = t
    info["recent"] = (info["recent"] + [t])[-3:]
    return True


def head_of(p, n):
    with open(p, "rb") as f:
        return f.read(n).hex()


def tail_of(p, off):
    with open(p, "rb") as f:
        f.seek(max(0, off - 64))
        return f.read(min(off, 64)).hex()


def parse_file(p, info=None, offset=0):
    """Parse from byte offset, continuing a previous info. Returns (info, new_offset)."""
    info = dict(info) if info else new_info(p)
    with open(p, "rb") as f:
        f.seek(offset)
        for raw in f:
            line = raw.decode("utf-8", "replace")
            if not raw.endswith(b"\n"):
                # last line without a newline: take it if it is complete, else wait for the rest
                if not handle_line(info, line):
                    break
            elif not handle_line(info, line) and line.strip():
                info["other"] += 1
            offset += len(raw)
    return info, offset


def transcript(path):
    out = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            if '"user"' not in line and '"assistant"' not in line:
                continue
            try:
                d = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(d, dict) or d.get("isSidechain") or d.get("isMeta"):
                continue
            ty = d.get("type")
            msg = d.get("message")
            msg = msg if isinstance(msg, dict) else {}
            if ty == "user":
                t = text_of(msg.get("content"))
                if is_real_prompt(t):
                    ts = (sstr(d.get("timestamp")) or "")[:16].replace("T", " ")
                    out.append(f"\n## You  ({ts})\n\n{t.strip()}\n")
            elif ty == "assistant":
                blocks = msg.get("content")
                for b in blocks if isinstance(blocks, list) else []:
                    if not isinstance(b, dict):
                        continue
                    if b.get("type") == "text" and isinstance(b.get("text"), str) and b["text"].strip():
                        out.append(f"\n## Claude\n\n{b['text'].strip()}\n")
                    elif b.get("type") == "tool_use":
                        out.append(f"\n  · tool: {clean(b.get('name'))}\n")
    return safe_text("".join(out))


def load_json(p, default):
    try:
        return json.loads(Path(p).read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(p, data):
    """Best effort: a read-only config folder must never stop the dashboard."""
    tmp = Path(f"{p}.{os.getpid()}.tmp")
    try:
        APP.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(data))
        tmp.replace(p)
        return True
    except (OSError, ValueError):
        try:
            tmp.unlink()
        except OSError:
            pass
        return False


def load_state():
    st = load_json(STATE, {})
    pins = st.get("pinned") if isinstance(st, dict) else None
    return {"pinned": sorted({x for x in pins if isinstance(x, str)}) if isinstance(pins, list) else []}


_MEM = {"cache": None}


def session_files():
    """Every <projects>/<folder>/<uuid>.jsonl, skipping anything unreadable."""
    out = []
    try:
        folders = sorted(os.scandir(PROJECTS), key=lambda e: e.name)
    except OSError:
        return out
    for d in folders:
        try:
            if not d.is_dir():
                continue
            with os.scandir(d.path) as it:
                for e in sorted(it, key=lambda e: e.name):
                    name = e.name
                    if name.endswith(".jsonl") and UUID_RE.match(name[:-6]) and e.is_file():
                        out.append(Path(e.path))
        except OSError:
            continue
    return out


def scan(progress=None, force=False):
    cache = _MEM["cache"]
    if force or cache is None:
        cache = load_json(CACHE, {})
    if (force or not isinstance(cache, dict) or cache.get("v") != CACHE_VER
            or not isinstance(cache.get("files"), dict)):
        cache = {"v": CACHE_VER, "files": {}}
    files = session_files()
    new_files, sessions = {}, []
    for i, p in enumerate(files):
        try:
            st = p.stat()
            key = str(p)
            c = cache["files"].get(key)
            ok = (isinstance(c, dict) and valid_info(c.get("info")) and type(c.get("off")) is int
                  and isinstance(c.get("mtime"), (int, float)) and type(c.get("size")) is int
                  and isinstance(c.get("head"), str) and isinstance(c.get("tail"), str))
            if ok and c["mtime"] == st.st_mtime and c["size"] == st.st_size:
                info, off, head, tail = c["info"], c["off"], c["head"], c["tail"]
            else:
                if progress:
                    progress(i + 1, len(files))
                if ok and 0 <= c["off"] <= st.st_size and head_of(p, len(c["head"]) // 2) == c["head"] \
                        and tail_of(p, c["off"]) == c["tail"]:
                    info, off = parse_file(p, c["info"], c["off"])  # only new lines
                else:
                    info, off = parse_file(p)
                head, tail = head_of(p, min(off, 256)), tail_of(p, off)
        except (OSError, ValueError):
            continue
        new_files[key] = {"mtime": st.st_mtime, "size": st.st_size, "off": off, "head": head, "tail": tail,
                             "info": info}
        s = dict(info)
        s["size"] = st.st_size
        s["unread"] = off < st.st_size  # ends in a line that is incomplete or damaged
        s["updated"] = st.st_mtime
        s["title"] = s["custom_title"] or s["ai_title"] or s["first"] or "(empty session)"
        s["project"] = short_path(s["cwd"]) if s["cwd"] else s["folder"]
        sessions.append(s)
    if new_files != cache["files"]:
        save_json(CACHE, {"v": CACHE_VER, "files": new_files})
    _MEM["cache"] = {"v": CACHE_VER, "files": new_files}
    return sessions


# ---------------------------------------------------------------- actions
def rename_session(s, title):
    p = Path(s["path"])
    st = p.stat()
    needs_nl = False
    with open(p, "rb") as f:
        f.seek(0, 2)
        if f.tell():
            f.seek(-1, 2)
            if f.read(1) != b"\n":
                f.seek(0)
                last = f.read().rsplit(b"\n", 1)[-1]
                try:
                    json.loads(last.decode("utf-8"))
                except ValueError:
                    raise RuntimeError("the session is being written right now, try again in a moment")
                needs_nl = True
    with open(p, "a", encoding="utf-8") as f:
        f.write(("\n" if needs_nl else "") + json.dumps(
            {"type": "custom-title", "customTitle": title, "sessionId": s["id"]},
            ensure_ascii=False, separators=(",", ":")) + "\n")
    try:  # a rename is not activity: keep the old modified time so it does not look live
        os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))
    except OSError:
        pass


def delete_session(s):
    p = Path(s["path"])
    if p.parent.parent != PROJECTS or p.suffix != ".jsonl" or not UUID_RE.match(p.stem):
        raise RuntimeError("refusing: path outside ~/.claude/projects")
    side = p.with_suffix("")  # per-session folder (subagents, tool results)
    if UUID_RE.match(side.name) and side.is_dir() and not side.is_symlink():
        shutil.rmtree(side)  # first: if this fails, the conversation itself is still there
    p.unlink(missing_ok=True)


# ---------------------------------------------------------------- single dashboard
# The open dashboard holds an OS lock on LOCK and writes its PID there. The OS drops the lock
# when the process ends or execs, so a held lock always means a live dashboard.
LOCK = APP / "dashboard.lock"
LOCK_FD = None


def take_lock():
    """Lock LOCK for this process and write its PID. Returns the fd, or None if another
    process holds it or the folder cannot be written."""
    try:
        APP.mkdir(parents=True, exist_ok=True)
        fd = os.open(LOCK, os.O_RDWR | os.O_CREAT, 0o600)  # never O_TRUNC: the holder's PID is in it
    except OSError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode())
        return fd
    except OSError:
        os.close(fd)
        return None


def lock_holder():
    """PID of the open dashboard, or None if there is none or its PID cannot be read."""
    try:
        fd = os.open(LOCK, os.O_RDONLY)
    except OSError:
        return None
    try:
        for attempt in range(2):
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                return None  # free: nobody has it
            except OSError:
                pass
            os.lseek(fd, 0, 0)
            text = os.read(fd, 32).decode("ascii", "replace").strip()
            if text.isdigit() and int(text) > 1:
                return int(text)
            if not attempt:
                time.sleep(0.2)  # locked but the PID is not written yet
        return None
    finally:
        os.close(fd)  # also releases a lock we got


def ps_line(pid, fields):
    """`ps -o fields -p pid` without its header, or "" if that fails."""
    try:  # -ww: Linux ps cuts its output at $COLUMNS otherwise
        r = subprocess.run(["ps", "-ww", "-o", fields, "-p", str(pid)], capture_output=True, timeout=2,
                           stdin=subprocess.DEVNULL)
        return r.stdout.decode("utf-8", "replace").strip()
    except Exception:
        return ""


def is_dashboard(pid):
    """The PID in the lock file is this program. False if ps cannot tell: never signal a stranger."""
    return "sessions_tui" in ps_line(pid, "args=")


def is_stopped(pid):
    """Suspended with Ctrl+Z: it would not answer a ping."""
    return ps_line(pid, "stat=").startswith("T")


def ancestors(pid):
    """[(pid, command)] of pid's parent, its parent and so on, at most 20."""
    out = []
    parts = ps_line(pid, "ppid=,comm=").split(None, 1)
    p = int(parts[0]) if parts and parts[0].isdigit() else 0
    while p > 1 and len(out) < 20:
        parts = ps_line(p, "ppid=,comm=").split(None, 1)
        if len(parts) < 2 or not parts[0].isdigit():
            break
        out.append((p, parts[1]))
        p = int(parts[0])
    return out


def mac_bundle(command):
    """The outermost .app a macOS program lives in, or None. An .app inside a .framework
    (such as Homebrew's Python.app) is a helper, not an app the user sees."""
    i = command.find(".app/")
    if i <= 0 or ".framework/" in command[:i]:
        return None
    return command[:i + 4]


# Select the tab that runs on the given tty. The dashboard runs these inside the very app they
# talk to, so macOS does not ask for a permission.
TAB_SCRIPTS = {
    "terminal": """on run argv
tell application id "com.apple.Terminal"
repeat with w in windows
repeat with t in tabs of w
if tty of t is item 1 of argv then
set selected of t to true
set index of w to 1
activate
return
end if
end repeat
end repeat
end tell
end run""",
    "iterm": """on run argv
tell application id "com.googlecode.iterm2"
repeat with w in windows
repeat with t in tabs of w
repeat with s in sessions of t
if tty of s is item 1 of argv then
select w
select t
select s
activate
return
end if
end repeat
end repeat
end repeat
end tell
end run""",
}


def own_terminal():
    """The terminal this process runs in, by its parent processes: "tmux", "cmux", "wezterm", "kitty",
    "terminal", "iterm" or None. Not by variables: an app started from a shell inherits them."""
    for _, cmd in ancestors(os.getpid()):
        name = os.path.basename(mac_bundle(cmd) or cmd).lower()
        for known in ("tmux", "cmux", "wezterm", "kitty", "terminal", "iterm"):  # iTerm: iTermServer-3.x
            if name.startswith(known):
                return known
    return None


def focus_self():
    """Make this dashboard's own tab the selected one. Raising the app does not do that, and only
    the dashboard knows which tab it is in. Terminals with no command for it keep just the bell."""
    env = os.environ
    term = own_terminal()
    pane, wez, kitty = env.get("TMUX_PANE"), env.get("WEZTERM_PANE"), env.get("KITTY_LISTEN_ON")
    space, surface = env.get("CMUX_WORKSPACE_ID"), env.get("CMUX_SURFACE_ID")
    cmds = []
    if term == "tmux" and pane:
        cmds = [["tmux", "select-window", "-t", pane], ["tmux", "select-pane", "-t", pane],
                ["tmux", "switch-client", "-t", pane]]
    elif term == "cmux" and space and cmux_bin():
        cmds = [[cmux_bin(), "select-workspace", "--workspace", space]]
        if surface:
            cmds.append([cmux_bin(), "focus-panel", "--panel", surface, "--workspace", space])
    elif term == "wezterm" and wez:
        cmds = [["wezterm", "cli", "activate-pane", "--pane-id", wez]]
    elif term == "kitty" and kitty and env.get("KITTY_WINDOW_ID"):  # only set if remote control is on
        cmds = [["kitty", "@", "--to", kitty, "focus-window", "--match", "id:" + env["KITTY_WINDOW_ID"]]]
    elif term in TAB_SCRIPTS and sys.platform == "darwin":
        try:
            cmds = [["osascript", "-e", TAB_SCRIPTS[term], os.ttyname(1)]]
        except OSError:
            pass
    for argv in cmds:
        try:
            run_quiet(argv)
        except Exception:
            pass


def activate_pid(pid):
    """Bring this exact process to the front on macOS (no permission needed). True if it worked."""
    js = ("function run(a) { ObjC.import('AppKit');"
          " const p = $.NSRunningApplication.runningApplicationWithProcessIdentifier(Number(a[0]));"
          " return p.isNil() ? false : p.activateWithOptions(2); }")  # 2: even if another app is active
    try:
        r = subprocess.run(["osascript", "-l", "JavaScript", "-e", js, str(pid)], capture_output=True, timeout=4,
                           stdin=subprocess.DEVNULL)
        return r.stdout.strip() == b"true"
    except Exception:
        return False


def raise_owner(pid):
    """Bring the app that pid runs in to the front. Returns its name, or None if none was raised."""
    if os.environ.get("SSH_CONNECTION"):
        return None  # the app would be on the other machine
    try:
        chain = ancestors(pid)
        if sys.platform == "darwin":
            bundle = next((b for b in (mac_bundle(cmd) for _, cmd in chain) if b), None)
            if not bundle:
                return None
            # The app itself is the topmost process from that bundle; the ones below are its helpers.
            # `open -a` is only the fallback: with two copies running it may pick the wrong one.
            if not activate_pid([p for p, cmd in chain if mac_bundle(cmd) == bundle][-1]):
                run_quiet(["open", "-a", bundle])
            return os.path.basename(bundle)[:-4]
        if shutil.which("xdotool") and os.environ.get("DISPLAY") and os.environ.get("XDG_SESSION_TYPE") != "wayland":
            for p, cmd in chain:
                r = subprocess.run(["xdotool", "search", "--onlyvisible", "--pid", str(p)], capture_output=True,
                                   timeout=2, stdin=subprocess.DEVNULL)
                wids = r.stdout.decode("ascii", "replace").split()
                if wids:
                    run_quiet(["xdotool", "windowactivate", wids[0]])
                    return os.path.basename(cmd)
    except Exception:
        pass
    return None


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
TERM_ENVS = {"KITTY_WINDOW_ID": "kitty", "ALACRITTY_WINDOW_ID": "alacritty", "ALACRITTY_SOCKET": "alacritty",
             "WEZTERM_PANE": "wezterm", "GHOSTTY_RESOURCES_DIR": "ghostty", "KONSOLE_VERSION": "konsole",
             "GNOME_TERMINAL_SCREEN": "gnome-terminal", "ITERM_SESSION_ID": "iterm"}
KNOWN_TERMINALS = set(MAC_APPS) | set(LINUX_ARGS) | {"tmux", "cmux", "here"}


def current_terminal():
    cur = TERM_PROGRAMS.get(os.environ.get("TERM_PROGRAM", ""))
    if not cur:
        cur = next((v for k, v in TERM_ENVS.items() if os.environ.get(k)), None)
    if not cur and os.environ.get("TERM") == "alacritty":
        cur = "alacritty"
    return cur


def bad_terminal_setting():
    forced = os.environ.get("SESSIONS_TERMINAL", "").strip().lower()
    if forced and forced not in KNOWN_TERMINALS:
        return f"SESSIONS_TERMINAL='{clean(forced)[:30]}' is not a known terminal, ignored. "
    return ""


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
    forced = os.environ.get("SESSIONS_TERMINAL", "").strip().lower()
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
    current = current_terminal()
    gui.sort(key=lambda n: n != current)  # stable: current terminal first
    found += gui
    if forced:
        found.sort(key=lambda n: n != forced)
    return found


def write_launcher(cmd, cwd):
    """One-shot script that runs cmd in the user's own shell, then leaves a shell open."""
    fd, path = tempfile.mkstemp(prefix="claude-session-", suffix=".command")
    shell = os.environ.get("SHELL") or "/bin/sh"
    if not shutil.which(shell):
        shell = "/bin/sh"
    inner = f"{cmd}; exec {shlex.quote(shell)} -l"
    # csh and tcsh only accept -l when it is the only flag
    flags = "-c" if os.path.basename(shell) in ("csh", "tcsh") else "-l -i -c"
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("#!/bin/sh\n"
                'rm -f -- "$0"\n'
                "unset CLAUDECODE CLAUDE_CODE_ENTRYPOINT\n"
                f"cd -- {shlex.quote(cwd)} || exit 1\n"
                f"exec {shlex.quote(shell)} {flags} {shlex.quote(inner)}\n")
    os.chmod(path, 0o700)
    return path


def run_quiet(argv, wait=4):
    """Run a helper; raises if it fails or takes longer than `wait` seconds."""
    subprocess.run(argv, check=True, timeout=wait, stdin=subprocess.DEVNULL,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def open_in(name, cmd, cwd, title):
    """Run cmd in a new window of the named terminal. Raises on failure."""
    if name == "cmux":
        run_quiet([cmux_bin(), "new-workspace", "--name", title, "--cwd", cwd,
                   "--command", cmd, "--focus", "true"])
        return
    script = write_launcher(cmd, cwd)
    try:
        if name == "tmux":
            # tmux expands #(...) in names and folders; ## is a literal #
            argv = ["tmux", "new-window", "-n", title[:30].replace("#", "##"), "-c",
                    cwd.replace("#", "##"), shlex.quote(script)]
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
        run_quiet(argv)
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
                subprocess.run(argv, input=text.encode("utf-8", "replace"), check=True, timeout=3,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return True
            except Exception:
                continue
    return False


def shell_cmd(argv):
    """argv as shell text that keeps a custom config folder."""
    if os.environ.get("CLAUDE_CONFIG_DIR"):
        argv = ["env", f"CLAUDE_CONFIG_DIR={CLAUDE_DIR}"] + argv
    return shlex.join(argv)


# ---------------------------------------------------------------- line editor
class LineEdit:
    """Editable text with a cursor."""

    def __init__(self, text=""):
        self.buf = list(edit_text(text))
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
        total = sum(map(cw, self.buf[:self.pos]))
        while total > room - 1 and start < self.pos:
            total -= cw(self.buf[start])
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
ESC_KEYS = {"OD": "left", "OC": "right", "OH": "home", "OF": "end", "b": "word_left", "f": "word_right", "\x7f": "kill_word", "[D": "left", "[C": "right",
            "[H": "home", "[F": "end", "[1;3D": "word_left", "[1;3C": "word_right",
            "[1;5D": "word_left", "[1;5C": "word_right", "[1;9D": "word_left", "[1;9C": "word_right",
            "[3~": "delete", "[1~": "home", "[7~": "home", "[4~": "end", "[8~": "end"}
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
        self.auto = set()  # the marks that E made: dropped if the session gets a message
        self.lost_marks = False  # every mark went away by itself: d must not fall back to the cursor
        self.unsaved_pins = set()  # pins toggled while state.json could not be written
        self.state = self.read_state()
        self.status = ""
        self.bad = False
        self.exec_after = None
        self.pasted = ""
        self.started = time.time()
        self.resumed = False  # set after Ctrl+Z and fg
        self.paging = False
        self.partial = b""
        self.opened = (None, 0)  # last key that opened a window, and when
        self.pinged = False  # /session just pinged: keep its note on screen

    def read_state(self):
        return {"pinned": sorted(set(load_state()["pinned"]) ^ self.unsaved_pins)}

    def note(self, msg, bad=False):
        self.status, self.bad = msg, bad

    # -- drawing helpers
    def put(self, y, x, s, attr=0):
        h, w = self.scr.getmaxyx()
        if y < 0 or y >= h or x >= w:
            return 0
        t = trunc(s, w - x - (1 if y == h - 1 else 0))
        if ASCII_ONLY:
            t = t.translate(ASCII_MAP).encode("ascii", "replace").decode()
        try:
            self.scr.addstr(y, x, t, attr)
        except UnicodeError:  # e.g. LC_ALL=C: fall back to plain ASCII
            try:
                self.scr.addstr(y, x, t.encode("ascii", "replace").decode(), attr)
            except (curses.error, UnicodeError):
                pass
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
        try:
            self.sessions = scan(None if quiet else progress, force)
        except Exception as e:  # never let one bad refresh close the dashboard
            self.note(f" Could not read sessions: {clean(e)[:80]}", True)
            return
        self.state = self.read_state()
        had = bool(self.marked)
        self.marked &= {s["path"] for s in self.sessions if s["path"] not in self.auto or is_empty(s)}
        self.auto &= self.marked
        self.lost_marks = not self.marked and (had or self.lost_marks)
        self.refilter(keep=cur["path"] if cur else None)

    def projects(self):
        return sorted({s["project"] for s in self.sessions})

    def refilter(self, keep=None):
        q = self.query.strip().lower()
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
                if s["path"] == keep:
                    self.sel = i
                    break
        self.clamp()

    def clamp(self):
        n = len(self.view)
        self.sel = max(0, min(self.sel, n - 1))
        self.top = max(0, min(self.top, self.sel))

    def marked_view(self):
        """Marked sessions that are visible with the current search and project filter."""
        return [s for s in self.view if s["path"] in self.marked]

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
        left_end = 1 + 2 + len("Claude Sessions") + len("   " + count + " · " + fmt_size(total) + " · auto-refresh")
        if rw < w - 40 and w - rw - 2 >= left_end + 2:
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
        self.clamp()
        if self.sel >= self.top + rows:
            self.top = self.sel - rows + 1
        self.top = max(0, min(self.top, len(self.view) - rows))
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
            if s["path"] in self.marked:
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
            if self.query:
                self.puts(top_y + 1, 5, [("No sessions match ", C["muted"]), (f"'{self.query}'", C["accent"]),
                                         ("  ·  esc to clear", C["faint"])])
            elif self.sessions:
                self.puts(top_y + 1, 5, [("No sessions in this project  ·  p to switch", C["muted"])])
            else:
                self.puts(top_y + 1, 5, [("No Claude sessions found yet. Start one with ", C["muted"]),
                                         ("claude", C["accent"])])

        if preview:
            self.vline(1, lw + 1, h - 3, C["line"])
            self.draw_preview(lw + 3, w - lw - 4, h)

        self.draw_footer(h, w)
        scr.refresh()

    def draw_footer(self, h, w):
        C = self.C
        y = h - 2
        self.hline(y, 0, w, C["line"])
        pos = [(" ", 0)]
        shown = len(self.marked_view())
        if self.marked:
            hidden = len(self.marked) - shown
            pos += [(f"{shown} marked" + (f" (+{hidden} hidden)" if hidden else ""), C["ok"]),
                    ("  ·  ", C["faint"])]
        pos += [(str(self.sel + 1 if self.view else 0), C["text"] | curses.A_BOLD),
                (f" / {len(self.view)} ", C["muted"])]
        room = w - 4 - sum(len(t) for t, _ in pos)  # what is left for the message or folder
        if self.status:
            msg = self.status.strip()
            bad = self.bad
            self.put(y, 1, trunc(f" {'✗' if bad else '✓'}  {msg} ", room), C["err"] if bad else C["ok"])
        elif self.cur():
            s = self.cur()
            branch = f"  ·  {s['branch']}" if s.get("branch") and s["branch"] != "HEAD" else ""
            path = trunc(short_path(s["cwd"]) if s["cwd"] else s["folder"], room - 2)
            used = sum(map(cw, path)) + 2
            self.puts(y, 1, [(" ", 0), (path, C["proj"]), (trunc(branch, room - used), C["muted"]), (" ", 0)])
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
        width = max(10, width)
        out = []
        for line in textwrap.wrap(" ".join(clean(text).split()), width) or [""]:
            cur, w = "", 0
            for c in line:  # wide (CJK) characters take two columns
                if w + cw(c) > width:
                    out.append(cur)
                    cur, w = "", 0
                cur += c
                w += cw(c)
            out.append(cur)
        if len(out) > max_lines:
            out = out[:max_lines]
            out[-1] = trunc(out[-1] + " …", width)
        return out

    # -- input helpers
    def too_small(self):
        h, w = self.scr.getmaxyx()
        return h < 8 or w < 40

    def wait_key(self):
        """Block until a key. Ctrl+Z and other signals interrupt the read, which is not an error."""
        fails = 0
        while True:
            start = time.time()
            try:
                return self.scr.get_wch()
            except curses.error:
                fails = fails + 1 if time.time() - start < 0.05 else 0
                if fails > 50:
                    sys.exit(129)  # the terminal is gone
                if self.resumed:
                    self.resumed = False
                    return curses.KEY_RESIZE  # redraw

    def peek(self, ms):
        """The next key if one arrives within ms, else None."""
        self.scr.timeout(ms)
        try:
            return self.scr.get_wch()
        except curses.error:
            return None
        finally:
            self.scr.timeout(-1)

    @staticmethod
    def unget(ch):
        if isinstance(ch, str):
            curses.unget_wch(ch)
        elif ch is not None:
            curses.ungetch(ch)

    def is_paste(self, ch):
        """True if ch starts a burst of different characters, which only a paste without markers
        does. The whole burst is dropped. A held-down key repeats one character and is not a paste."""
        burst = [ch]
        while len(burst) < 3 or (len(burst) < 40 and len(set(burst)) == 1):
            nxt = self.peek(0)
            if nxt is None:
                break
            burst.append(nxt)
            if not isinstance(nxt, str) or nxt == "\x1b":
                break
        if len([c for c in burst if isinstance(c, str) and c != "\x1b"]) > 2 and len(set(burst)) > 1:
            while self.peek(150) is not None:
                pass
            return True
        for c in reversed(burst[1:]):
            self.unget(c)
        return False

    def mv(self, y, x):
        try:
            self.scr.move(y, x)
        except curses.error:
            pass

    def typed(self, ch):
        """Text for one typed character. Without a UTF-8 locale curses hands over single bytes."""
        if ASCII_ONLY and "\x80" <= ch <= "\xff":
            self.partial += ch.encode("latin-1")
            try:
                ch, self.partial = self.partial.decode("utf-8"), b""
            except UnicodeDecodeError:
                if len(self.partial) >= 4:
                    self.partial = b""
                return ""
        return edit_text(ch)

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
                self.mv(h - 1, 0)
                try:
                    self.scr.clrtoeol()
                except curses.error:
                    pass
                x = self.puts(h - 1, 1, [(f" {label} ", self.C["chip"]), ("  ", 0)])
                shown, col = ed.window(max(5, w - x - 2))
                self.put(h - 1, x, shown, self.C["text"] | curses.A_BOLD)
                if not ed.buf:
                    self.put(h - 1, x + 1, "⏎ done · esc cancel", self.C["faint"])
                self.mv(h - 1, min(w - 1, x + col))
                self.scr.refresh()
                try:
                    ch = self.wait_key()
                except KeyboardInterrupt:
                    return None
                before = ed.text
                if ch in ("\n", "\r", curses.KEY_ENTER):
                    nxt = self.peek(30)
                    if nxt is None:
                        return ed.text
                    self.unget(nxt)  # more text right behind it: a line break inside a paste
                    ed.insert(" ")
                elif ch == "\x1b":
                    seq = self.esc_seq()
                    if not seq:
                        return None
                    if seq == "[200~":  # bracketed paste: one line, never submits
                        for c in self.pasted.strip("\r\n"):
                            for x in self.typed(c):
                                ed.insert(x)
                    else:
                        ed.do(ESC_KEYS.get(seq))
                elif ch in EDIT_KEYS:
                    ed.do(EDIT_KEYS[ch])
                elif isinstance(ch, str):
                    while True:  # take all that is waiting, then redraw once
                        for c in self.typed(ch):
                            ed.insert(c)
                        ch = self.peek(0)
                        if not isinstance(ch, str) or ch in "\r\n\x1b" or ch in EDIT_KEYS:
                            break
                    self.unget(ch)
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

    def esc_seq(self):
        """What arrived together with Esc: '' for a plain Esc press, else the sequence.
        Terminal replies (OSC) and bracketed pastes are read to their end so that none of
        their text is mistaken for key presses; a paste is left in self.pasted."""
        seq = ""
        self.pasted = ""
        # a terminal reply that is still on its way after startup may arrive late: wait longer
        late = LATE_REPLY and time.time() - self.started < 3
        self.scr.timeout(300 if late else 25)
        try:
            while len(seq) < 8:
                ch = self.scr.get_wch()
                if not isinstance(ch, str):
                    if ch == curses.KEY_BACKSPACE and not seq:
                        seq = "\x7f"  # Option+Backspace
                    break
                seq += ch
                self.scr.timeout(150)  # the rest of a split sequence
                if seq[0] in "]P^_X":  # OSC, DCS, ...: runs to BEL or Esc \, however slowly
                    while len(seq) < 256 and not (seq.endswith("\x07") or seq.endswith("\x1b\\")):
                        more = self._next(1000)
                        if not more:
                            break
                        seq += more
                    break
                if seq[0] not in "[O" or (len(seq) > 1 and (ch.isalpha() or ch == "~")):
                    break
            if seq == "[200~":
                self.pasted = self.read_paste()
        except curses.error:
            pass
        finally:
            self.scr.timeout(-1)
        return seq

    def _next(self, ms):
        self.scr.timeout(ms)
        ch = self.scr.get_wch()
        return ch if isinstance(ch, str) else ""

    def read_paste(self):
        """Read up to the end marker. A slow connection can stall for seconds in the middle, and the
        rest must not count as key presses."""
        out, last, end = [], "", "\x1b[201~"
        self.scr.timeout(10000)
        while not last.endswith(end):
            try:
                ch = self.scr.get_wch()
            except curses.error:
                if self.resumed:
                    continue
                break
            if isinstance(ch, str):
                last = (last + ch)[-6:]
                if len(out) < 200000:
                    out.append(ch)
        text = "".join(out)
        return text[:-6] if text.endswith(end) else text

    def confirm(self, msg):
        """Enter = yes, Esc = no. Any other typed text also means no. Enter only counts when it comes
        alone, with no other input just before or after it, so a paste never answers for the user."""
        curses.flushinp()
        last = time.time()
        while True:
            h, w = self.scr.getmaxyx()
            y = h - 2
            self.mv(y, 0)
            try:
                self.scr.clrtoeol()
            except curses.error:
                pass
            self.hline(y, 0, w, self.C["line"])
            self.put(y, 1, f" ⚠  {msg.strip()} ", self.C["err"])
            self.mv(h - 1, 0)
            try:
                self.scr.clrtoeol()
            except curses.error:
                pass
            self.chips(h - 1, w, [("⏎", "yes"), ("esc", "cancel")])
            self.scr.refresh()
            try:
                ch = self.wait_key()
            except KeyboardInterrupt:
                return False
            quiet, last = time.time() - last >= 0.25, time.time()
            if ch == "\x1b":
                if not self.esc_seq():
                    return False
            elif ch == curses.KEY_RESIZE:
                self.scr.erase()
                self.draw()
            elif ch in ("\n", "\r", curses.KEY_ENTER) and quiet and not self.too_small():
                if self.peek(60) is None:
                    return True
                last = time.time()
            elif isinstance(ch, str) and ch not in "\r\n":
                while self.peek(150) is not None:
                    pass
                return False

    def pager(self, text):
        # private temp file, removed as soon as the pager closes
        with tempfile.NamedTemporaryFile("w", suffix=".md", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            if PASTE_ON:
                os.write(1, b"\x1b[?2004l")
            curses.endwin()
            self.paging = True
            old = signal.signal(signal.SIGINT, signal.SIG_IGN)  # Ctrl+C belongs to less
            try:
                if shutil.which("less") and os.environ.get("TERM", "dumb") != "dumb":
                    subprocess.call(["less", "-R", "-+F", "-+E", "-+e", "+G", f.name])
                else:
                    print(text)
                    input("\nPress Enter to go back ")
            except (KeyboardInterrupt, EOFError):
                pass
            finally:  # also when we are being terminated: leave curses in a state it can close
                signal.signal(signal.SIGINT, old)
                self.paging = False
                if PASTE_ON:
                    os.write(1, b"\x1b[?2004h")
                self.scr.clearok(True)
                self.scr.refresh()
        curses.flushinp()

    def help(self):
        C = self.C
        rows = []
        for line in HELP.strip("\n").splitlines():
            section, key, desc = line[:18].strip(), line[18:28].strip(), line[28:].strip()
            rows.append((section, key, desc))
        off = 0
        while True:
            self.scr.erase()
            h, w = self.scr.getmaxyx()
            self.puts(0, 1, [("◆ ", C["accent"] | curses.A_BOLD), ("Keyboard shortcuts", C["text"] | curses.A_BOLD)])
            self.hline(1, 0, w, C["line"])
            room = max(1, h - 5)
            gaps = len(rows) + sum(1 for r in rows[1:] if r[0]) <= room  # blank lines only if they fit
            lines = []
            for section, key, desc in rows:
                if section and lines and gaps:
                    lines.append(None)
                lines.append((section, key, desc))
            off = max(0, min(off, len(lines) - room))
            y = 3
            for item in lines[off:off + room]:
                if item:
                    section, key, desc = item
                    if section:
                        self.put(y, 3, section.upper(), C["muted"] | curses.A_BOLD)
                    self.puts(y, 20, [(f"{key:<10}", C["accent"] | curses.A_BOLD), (desc, C["text"])])
                y += 1
            self.hline(h - 2, 0, w, C["line"])
            more = "  ↑/↓ scroll · any other key goes back" if len(lines) > room else "  back to sessions"
            self.puts(h - 1, 1, [(" any key ", C["chip"]), (more, C["muted"])])
            self.scr.refresh()
            try:
                ch = self.wait_key()
            except KeyboardInterrupt:
                return
            if ch in (curses.KEY_DOWN, "j"):
                off += 1
            elif ch in (curses.KEY_UP, "k"):
                off -= 1
            elif ch == curses.KEY_NPAGE:
                off += room
            elif ch == curses.KEY_PPAGE:
                off -= room
            elif ch == curses.KEY_RESIZE:
                continue
            else:
                if ch == "\x1b":
                    self.esc_seq()
                elif isinstance(ch, str):
                    self.is_paste(ch)
                return

    # -- actions
    def open_session(self, cwd, argv, title, here=False):
        """Run argv in a new terminal, or in this one. True means the dashboard should close."""
        if not cwd:
            self.note(" No folder is recorded for this session. Can't open it.", True)
            return False
        if not os.path.isabs(cwd) or not os.path.isdir(cwd):
            self.note(f" Folder missing: {clean(cwd)}. Can't open a session there.", True)
            return False
        if not shutil.which("claude"):
            self.note(" claude command missing from PATH. Is Claude Code installed?", True)
            return False
        if not here:
            cmd = shell_cmd(argv)
            self.note(" Opening…")
            self.draw()
            used = open_new_terminal(cmd, cwd, title)
            warn = bad_terminal_setting()
            if used:
                self.note(f" {warn}Opened '{title}' in {MAC_APPS.get(used, used)}")
                return False
            if warn:
                self.note(" " + warn.strip(), True)
        self.exec_after = (cwd, argv)  # no other terminal available: use this one
        return True

    def targets(self):
        if self.marked_view():
            return self.marked_view()
        c = self.cur()
        return [c] if c else []

    def toggle_pin(self, sid):
        pins = set(self.read_state()["pinned"]) ^ {sid}  # re-read: another dashboard may have changed it
        self.state = {"pinned": sorted(pins)}
        if save_json(STATE, self.state):
            self.unsaved_pins.clear()
        else:
            self.unsaved_pins ^= {sid}
            self.note(" Pin kept for this window only: could not save it.", True)

    def run(self):
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        self.setup_colors()
        self.scr.keypad(True)
        curses.flushinp()
        self.reload()
        idle = fails = 0
        while True:
            self.draw()
            self.scr.timeout(REFRESH_MS)
            waiting = time.time()
            try:
                ch = self.scr.get_wch()
            except KeyboardInterrupt:
                return
            except curses.error:  # no key pressed: auto-refresh
                fails = fails + 1 if time.time() - waiting < 0.05 else 0
                if fails > 50:
                    sys.exit(129)  # the terminal is gone
                idle += 1
                if self.pinged:
                    self.pinged, idle = False, 0
                if idle >= 2:
                    self.note("")
                global LOCK_FD
                if LOCK_FD is None:  # another dashboard had it: take over once that one closes
                    LOCK_FD = take_lock()
                self.reload(quiet=True)
                continue
            finally:
                self.scr.timeout(-1)  # prompts, confirms and help wait for a key
            idle = fails = 0
            self.note("")
            if isinstance(ch, str) and ch != "\x1b" and self.is_paste(ch):
                self.note(" Ignored pasted text", True)
                continue
            if self.too_small() and ch not in ("q", "Q", "\x1b"):
                continue  # nothing is visible to act on
            if ch in ("\n", "\r", curses.KEY_ENTER, "f", "n") and ch == self.opened[0] \
                    and time.time() - self.opened[1] < 0.8:
                self.opened = (ch, time.time())
                continue  # the key is being held down: one window is enough
            self.opened = (None, 0)
            s = self.cur()
            n = len(self.view)
            h, _ = self.scr.getmaxyx()
            page = max(1, h - 5)
            if ch == "\x1b":
                seq = self.esc_seq()  # arrow keys we do not know, pastes and replies are not Esc
                if seq:
                    continue
                if self.query:  # Esc: clear search first, otherwise close dashboard
                    self.query = ""
                    self.refilter(keep=s["path"] if s else None)
                    continue
                return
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
                if not self.status:
                    self.note(" Reloaded")
            elif ch == "/":
                old, keep = self.query, s["path"] if s else None

                def live(q):
                    self.query = q
                    self.sel = 0
                    self.refilter()
                res = self.ask("search", self.query, on_change=live)
                if res is None:
                    self.query = old
                    self.refilter(keep=keep)
            elif ch == "s":
                self.sort = (self.sort + 1) % len(SORTS)
                self.refilter(keep=s["path"] if s else None)
            elif ch == "p":
                ps = [None] + self.projects()
                self.project = ps[(ps.index(self.project) + 1) % len(ps)] if self.project in ps else None
                self.sel = 0
                self.refilter()
            elif ch == " " and s:
                self.marked ^= {s["path"]}
                self.auto.discard(s["path"])
                self.sel = min(n - 1, self.sel + 1)
            elif ch == "a":
                self.marked |= {x["path"] for x in self.view}
                self.auto -= self.marked
            elif ch == "u":
                self.marked.clear()
                self.lost_marks = False
            elif ch == "E":
                now = time.time()
                empties = {x["path"] for x in self.view if is_empty(x) and now - x["updated"] >= 120}
                self.auto |= empties - self.marked
                self.marked |= empties
                self.note(f" Marked {len(empties)} empty sessions. Press d to delete them." if empties
                          else " No empty sessions found.")
            elif ch == "*" and s:
                self.toggle_pin(s["id"])
                self.refilter(keep=s["path"])
            elif ch == "r" and s:
                init = s["custom_title"] or s["ai_title"] or s["first"] or ""
                t = self.ask("rename", init)
                if t and t.strip() and t.strip() != edit_text(init).strip():
                    try:
                        rename_session(s, t.strip())
                    except Exception as e:
                        self.note(f" Rename failed: {clean(e)[:80]}", True)
                    else:
                        self.reload()
                        self.note(f" Renamed to '{t.strip()}'")
            elif ch == "d":
                if self.lost_marks and not self.marked:
                    self.lost_marks = False
                    self.note(" The marked sessions changed, so nothing is marked now.", True)
                    continue
                tg = self.targets()
                if not tg:
                    continue
                live = [x for x in tg if time.time() - x["updated"] < 120]
                warn = "LIVE now! " if live else ""  # first, so a narrow window cannot cut it off
                if len(tg) == 1:
                    room = max(8, self.scr.getmaxyx()[1] - 30 - len(warn))
                    what = f"'{trunc(tg[0]['title'], min(50, room))}'"
                else:
                    what = f"{len(tg)} marked sessions"
                if self.confirm(f" {warn}Delete {what} permanently?"):
                    self.reload(quiet=True)  # a session may have been used while the question was open
                    size = {x["path"]: x["size"] for x in self.sessions}
                    self.lost_marks = False
                    used = [x for x in tg if x not in live and size.get(x["path"], x["size"]) != x["size"]]
                    tg = [x for x in tg if x not in used]
                    errs = 0
                    gone = []
                    for x in tg:
                        try:
                            delete_session(x)
                            gone.append(x)
                        except Exception:
                            errs += 1
                    self.marked -= {x["path"] for x in gone}
                    self.reload()
                    left = {x["id"] for x in self.sessions}  # a copy under another project keeps its pin
                    for sid in {x["id"] for x in gone} - left:
                        if sid in self.state["pinned"]:
                            self.toggle_pin(sid)
                    self.note(f" Deleted {len(gone)} session(s)" + (f", {errs} failed" if errs else "")
                              + (f", kept {len(used)} that just changed" if used else ""), bool(errs or used))
            elif ch in ("\n", "\r", curses.KEY_ENTER, "o", "f") and s:
                argv = ["claude", "--resume", s["id"]] + (["--fork-session"] if ch == "f" else [])
                title = ("fork: " if ch == "f" else "") + trunc(s["title"], 40)
                if self.open_session(s["cwd"], argv, title, here=ch == "o"):
                    return
                curses.flushinp()
                self.opened = (ch, time.time())
            elif ch == "n" and s:
                if self.open_session(s["cwd"], ["claude"], "new: " + os.path.basename(s["cwd"] or "")):
                    return
                curses.flushinp()
                self.opened = (ch, time.time())
            elif ch == "c" and s:
                if not (s["cwd"] or "").isprintable():  # would act as key presses when pasted
                    self.note(" Not copied: the folder name has control characters.", True)
                    continue
                cmd = f"cd {shlex.quote(s['cwd'] or '.')} && {shell_cmd(['claude', '--resume', s['id']])}"
                ok = copy_text(cmd)
                self.note((" Copied: " if ok else " Clipboard tool missing. Run: ") + clean(cmd), not ok)
            elif ch == "v" and s:
                self.note(" Reading…")
                self.draw()
                self.note("")
                try:
                    text = f"# {clean(s['title'])}\n" + transcript(s["path"])
                except OSError as e:
                    self.note(f" Can't read the transcript: {clean(e)[:80]}", True)
                else:
                    self.pager(text)
            elif ch == "x" and s:
                self.note(" Exporting…")
                self.draw()
                try:
                    self.export(s)
                except Exception as e:
                    self.note(f" Export failed: {clean(e)[:80]}", True)
            self.clamp()

    def export(self, s):
        safe = re.sub(r"[^\w\- ]+", "", s["title"])[:60].strip().replace(" ", "-") or "session"
        folder = HOME / "Downloads"
        base = folder if folder.is_dir() else HOME
        body = (f"# {clean(s['title'])}\n\nSession `{s['id']}` · {clean(short_path(s['cwd']))}\n"
                + transcript(s["path"]))
        for n in range(1, 1000):  # never overwrite an earlier export
            out = base / f"claude-session-{safe}-{s['id'][:8]}{'' if n == 1 else '-' + str(n)}.md"
            try:
                with open(out, "x", encoding="utf-8") as f:
                    f.write(body)
                break
            except FileExistsError:
                continue
        self.note(f" Exported to {clean(short_path(str(out)))}")


def out_line(text):
    """print() that cannot fail on a terminal or pipe that is not UTF-8."""
    if ASCII_ONLY:
        text = text.translate(ASCII_MAP).encode("ascii", "replace").decode()
    try:
        print(text)
    except UnicodeEncodeError:
        enc = getattr(sys.stdout, "encoding", None) or "ascii"
        print(text.encode(enc, "replace").decode(enc))


def print_list():
    for s in sorted(scan(), key=lambda s: -s["updated"]):
        out_line(f"{s['id']}  {fmt_age(s['updated']):>5}  {s['prompts']:>4}  "
              f"{trunc(s['project'], 28, pad=True)}  {clean(s['title'])[:70]}")


def focus_existing():
    """If a dashboard is open, ping it and raise its app. Returns what to print, or None to open a new one."""
    pid = lock_holder()
    if pid is None or not is_dashboard(pid) or is_stopped(pid):
        return None
    try:
        os.kill(pid, signal.SIGUSR1)
    except OSError:
        return None
    app = raise_owner(pid)
    if app:
        return f"Session dashboard is already open in {app}. Brought it to the front."
    return "Session dashboard is already open. Its tab is marked."


def launch():
    msg = focus_existing()
    if msg:
        print(msg)
        return
    cmd = shell_cmd([sys.executable, os.path.abspath(__file__)])
    try:
        cwd = os.getcwd()
    except OSError:  # the folder was deleted
        cwd = str(HOME)
    used = open_new_terminal(cmd, cwd, "Claude Sessions")
    print(f"Session dashboard opened in {MAC_APPS.get(used, used)}." if used else
          "No terminal could be opened from here. Run `claude --session` in a terminal instead.")


def main():
    args = sys.argv[1:]
    unknown = [a for a in args if a not in ("--list", "--launch", "--version", "--help", "-h")]
    if unknown:
        sys.exit(f"Unknown option: {clean(unknown[0])}. Try --help.")
    if "--help" in args or "-h" in args:
        print(__doc__.strip())
        return
    if "--version" in args:
        print(f"claude-session-dashboard {VERSION}")
        return
    if "--launch" in args:
        launch()
        return
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")  # e.g. LC_ALL=C
    global ASCII_ONLY
    try:
        locale.setlocale(locale.LC_ALL, "")
        ASCII_ONLY = locale.nl_langinfo(locale.CODESET).upper().replace("-", "") != "UTF8"
    except (locale.Error, AttributeError, ValueError):
        pass
    if "--list" in args or not (sys.stdin.isatty() and sys.stdout.isatty()):
        try:
            print_list()
            sys.stdout.flush()
        except BrokenPipeError:  # e.g. piped to head
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return
    # SIGUSR1 comes from /session. Its handler goes in before the lock is taken: the default action kills.
    holder = {}

    def on_ping(sig, frame):
        try:
            os.write(1, PING)
        except OSError:
            pass
        if holder.get("app"):
            holder["app"].note(" /session: the dashboard is already open here")
            holder["app"].pinged = True
        threading.Thread(target=focus_self, daemon=True).start()  # not here: it would freeze the screen

    signal.signal(signal.SIGUSR1, on_ping)
    global LOCK_FD
    LOCK_FD = take_lock()
    signal.signal(signal.SIGHUP, lambda *a: sys.exit(129))  # closing the tab ends the process, tidily
    signal.signal(signal.SIGTERM, lambda *a: sys.exit(143))  # let curses restore the terminal
    try:
        curses.setupterm()
        if not curses.tigetstr("cup"):
            raise curses.error("it cannot move the cursor")
    except curses.error as e:
        sys.exit(f"Can't use this terminal (TERM={clean(os.environ.get('TERM'))}): {e}. "
                 "Use `claude-sessions --list` instead.")
    os.environ.setdefault("ESCDELAY", "25")
    global LIGHT
    LIGHT = detect_light()
    paste = os.environ.get("TERM", "dumb") not in ("dumb", "unknown", "")

    def wrapped(scr):
        app = App(scr)
        holder["app"] = app

        def on_stop(sig, frame):  # Ctrl+Z: give the terminal back, then take it again on fg
            if not app.paging:
                if PASTE_ON:
                    os.write(1, b"\x1b[?2004l")
                curses.endwin()
            global LOCK_FD
            if LOCK_FD is not None:  # stopped: let /session find another dashboard
                os.close(LOCK_FD)
                LOCK_FD = None
            signal.signal(signal.SIGTSTP, signal.SIG_DFL)
            os.kill(os.getpid(), signal.SIGTSTP)

        def on_cont(sig, frame):
            global LOCK_FD
            signal.signal(signal.SIGTSTP, on_stop)
            if LOCK_FD is None:
                LOCK_FD = take_lock()
            if app.paging:
                return
            if PASTE_ON:
                os.write(1, b"\x1b[?2004h")
            scr.clearok(True)
            app.resumed = True

        signal.signal(signal.SIGTSTP, on_stop)
        signal.signal(signal.SIGCONT, on_cont)
        if paste:
            global PASTE_ON
            PASTE_ON = True
            os.write(1, b"\x1b[?2004h")  # bracketed paste: pasted text arrives marked as a paste
        try:
            app.run()
        finally:
            if paste:
                os.write(1, b"\x1b[?2004l")
        holder["exec"] = app.exec_after

    try:
        curses.wrapper(wrapped)
    except KeyboardInterrupt:
        pass
    except curses.error as e:
        sys.exit(f"Can't use this terminal (TERM={clean(os.environ.get('TERM'))}): {e}. "
                 "Use `claude-sessions --list` instead.")
    if holder.get("exec"):
        cwd, argv = holder["exec"]
        if os.environ.get("CLAUDE_CONFIG_DIR"):
            os.environ["CLAUDE_CONFIG_DIR"] = str(CLAUDE_DIR)  # a relative one would break after chdir
        try:
            os.chdir(cwd)
        except OSError as e:
            sys.exit(f"Can't open {clean(cwd)}: {e}")
        out_line(f"→ {clean(' '.join(argv))}  (in {clean(short_path(cwd))})")
        os.execvp(argv[0], argv)


if __name__ == "__main__":
    main()
