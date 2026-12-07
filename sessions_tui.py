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
import copy
import curses
import json
import os
import re
import select
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unicodedata
import zlib
from datetime import datetime
from pathlib import Path

VERSION = "1.0.0"
HOME = Path.home()
CLAUDE_DIR = Path(os.path.abspath(os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR") or str(HOME / ".claude"))))
PROJECTS = CLAUDE_DIR / "projects"
APP = CLAUDE_DIR / "session-dashboard"
CACHE = APP / "cache.json"
STATE = APP / "state.json"
CACHE_VER = 4
REFRESH_MS = 2000  # auto-refresh interval
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
SORTS = ["recent", "created", "prompts", "size", "title"]
LIGHT = False  # set in main() from the terminal's real background colour
RESUMED = False  # set when the process continues after Ctrl+Z


def enable_paste():
    """Ask the terminal to wrap pasted text in markers, so a paste is never read as key presses."""
    try:
        os.write(sys.stdout.fileno(), b"\x1b[?2004h")
    except (OSError, ValueError):
        pass


def disable_paste():
    try:
        os.write(sys.stdout.fileno(), b"\x1b[?2004l")
    except (OSError, ValueError):
        pass


def detect_light():
    """Ask the terminal for its background colour (OSC 11). Override: SESSIONS_THEME=light|dark."""
    forced = os.environ.get("SESSIONS_THEME", "").lower()
    if forced in ("light", "dark"):
        return forced == "light"
    if os.environ.get("TERM", "") in ("", "dumb", "vt100", "linux"):
        return False
    try:
        import termios, tty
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
            termios.tcsetattr(fd, termios.TCSADRAIN, old)  # a late reply is swallowed by App.read_key
        m = re.search(rb"rgb:([0-9a-fA-F]+)/([0-9a-fA-F]+)/([0-9a-fA-F]+)", buf)
        if not m:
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
                  n         new Claude session in this folder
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
                  R         full re-read (auto-refreshes every 2s)
                  Esc / q   quit (Esc clears search first)
"""


# ---------------------------------------------------------------- text utils
def cw(c):
    if unicodedata.combining(c) or unicodedata.category(c) in ("Mn", "Me", "Cf"):
        return 0
    return 2 if unicodedata.east_asian_width(c) in "WF" else 1


def clean(s):
    """One printable line: control characters (including escape sequences) are removed."""
    s = re.sub(r"[\r\n\t]+", " ", s if isinstance(s, str) else ("" if s is None else str(s)))
    return "".join(c for c in s if c.isprintable())


def scrub(s):
    """Multi-line text made safe to show in a pager or write to a file: no control characters."""
    s = s if isinstance(s, str) else ""
    return "".join(c for c in s if c in "\n\t" or (c.isprintable() or unicodedata.category(c) in ("Zs", "Cf")))


def sstr(x):
    return x if isinstance(x, str) else None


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
    try:
        return datetime.fromtimestamp(ts).strftime("%b%d")
    except (ValueError, OverflowError, OSError):
        return "-"


def fmt_dt(ts):
    try:
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else "-"
    except (ValueError, OverflowError, OSError):
        return "-"


def iso_ts(s):
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except (ValueError, OverflowError, OSError, AttributeError):
        return None


def short_path(p):
    if not p:
        return "?"
    h = str(HOME).rstrip("/")
    if h and (p == h or p.startswith(h + "/")):
        return "~" + p[len(h):]
    return p


# ---------------------------------------------------------------- parsing
def text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for b in content:
            if isinstance(b, str):
                parts.append(b)
            elif isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str):
                parts.append(b["text"])
        return "\n".join(parts)
    return ""


def is_real_prompt(t):
    s = t.strip()
    return bool(s) and not s.startswith("<") and not s.startswith("[Request interrupted")


TYPE_RE = re.compile(r'"type"\s*:\s*"(user|assistant|custom-title|ai-title)"')
EMPTY_MAX = 1 << 20  # a "maybe empty" session is never bigger than this


def new_info(p):
    return dict(id=p.stem, path=str(p), folder=p.parent.name, cwd=None, branch=None, ai_title=None,
                custom_title=None, first=None, recent=[], prompts=0, created=None, version=None,
                has_msg=False, unsure=False)


def apply_line(info, line):
    """Fold one transcript line into info. Never raises on odd data."""
    if not line.strip():
        return
    m = TYPE_RE.search(line)
    if not m:
        if not line.lstrip().startswith("{"):
            info["unsure"] = True  # not JSON at all: we do not know what this is
        return
    kind = m.group(1)
    if kind == "assistant":
        info["has_msg"] = True
        return
    try:
        d = json.loads(line)
    except ValueError:
        info["unsure"] = True
        return
    if not isinstance(d, dict):
        info["unsure"] = True
        return
    ty = d.get("type")
    if ty == "custom-title":
        info["custom_title"] = sstr(d.get("customTitle")) or info["custom_title"]
        return
    if ty == "ai-title":
        info["ai_title"] = sstr(d.get("aiTitle")) or info["ai_title"]
        return
    if ty == "assistant":
        info["has_msg"] = True
        return
    if ty != "user":
        return
    info["has_msg"] = True
    if d.get("isSidechain") or d.get("isMeta"):
        return
    if not info["cwd"] and sstr(d.get("cwd")):
        info["cwd"] = d["cwd"]
    if sstr(d.get("gitBranch")):
        info["branch"] = d["gitBranch"]
    if sstr(d.get("version")):
        info["version"] = d["version"]
    if not info["created"] and sstr(d.get("timestamp")):
        info["created"] = iso_ts(d["timestamp"])
    msg = d.get("message")
    t = text_of(msg.get("content")) if isinstance(msg, dict) else ""
    if not is_real_prompt(t):
        return
    info["prompts"] += 1
    t = t.strip()[:400]
    if not info["first"]:
        info["first"] = t
    info["recent"] = (info["recent"] + [t])[-3:]


def parse_file(p, info=None, offset=0):
    """Parse from byte offset, continuing a previous info.

    Returns (committed_info, new_offset, shown_info). A last line without a newline is not
    committed (it may still be half written) but is shown if it is complete JSON."""
    info = copy.deepcopy(info) if info else new_info(p)
    tail = None
    with open(p, "rb") as f:
        f.seek(offset)
        for raw in f:
            line = raw.decode("utf-8", "replace")
            if not raw.endswith(b"\n"):
                tail = line
                break
            offset += len(raw)
            apply_line(info, line)
    shown = info
    if tail is not None and tail.strip():
        try:
            ok = isinstance(json.loads(tail), dict)
        except ValueError:
            ok = False
        shown = copy.deepcopy(info)
        if ok:
            apply_line(shown, tail)
        else:
            shown["unsure"] = True
    return info, offset, shown


def transcript(path):
    out = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            m = TYPE_RE.search(line)
            if not m or m.group(1) not in ("user", "assistant"):
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if not isinstance(d, dict) or d.get("isSidechain") or d.get("isMeta"):
                continue
            ty = d.get("type")
            msg = d.get("message")
            msg = msg if isinstance(msg, dict) else {}
            if ty == "user":
                t = text_of(msg.get("content"))
                if is_real_prompt(t):
                    stamp = (sstr(d.get("timestamp")) or "")[:16].replace("T", " ")
                    out.append(f"\n## You{f'  ({stamp})' if stamp else ''}\n\n{t.strip()}\n")
            elif ty == "assistant":
                content = msg.get("content")
                if isinstance(content, str):
                    content = [{"type": "text", "text": content}]
                for b in content if isinstance(content, list) else []:
                    if not isinstance(b, dict):
                        continue
                    if b.get("type") == "text" and isinstance(b.get("text"), str) and b["text"].strip():
                        out.append(f"\n## Claude\n\n{b['text'].strip()}\n")
                    elif b.get("type") == "tool_use":
                        out.append(f"\n  · tool: {clean(b.get('name'))}\n")
    return scrub("".join(out))


def load_json(p, default):
    try:
        return json.loads(Path(p).read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return default


def save_json(p, data):
    """Best effort, private (0600) and atomic. Returns False when it could not be saved."""
    tmp = f"{p}.{os.getpid()}.tmp"
    try:
        os.makedirs(os.path.dirname(str(p)), mode=0o700, exist_ok=True)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(data))
        os.replace(tmp, str(p))
        return True
    except (OSError, ValueError):
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False


def load_state():
    st = load_json(STATE, None)
    pins = st.get("pinned") if isinstance(st, dict) else None
    return {"pinned": sorted({x for x in pins if isinstance(x, str)}) if isinstance(pins, list) else []}


def crc_at(f, start, n):
    f.seek(max(0, start))
    return zlib.crc32(f.read(n))


def info_ok(i):
    return (all(i.get(k) is None or isinstance(i.get(k), str)
                for k in ("cwd", "branch", "ai_title", "custom_title", "first", "version", "id", "path", "folder"))
            and all(isinstance(x, str) for x in i["recent"]) and (i.get("created") is None or isinstance(i["created"], (int, float))))


def cache_entry_ok(c):
    return (isinstance(c, dict) and isinstance(c.get("mtime"), (int, float)) and isinstance(c.get("size"), int)
            and isinstance(c.get("off"), int) and isinstance(c.get("info"), dict)
            and isinstance(c.get("shown"), dict) and isinstance(c.get("head"), int)
            and isinstance(c.get("tail"), int) and isinstance(c.get("ino"), int)
            and 0 <= c["off"] <= c["size"] and isinstance(c["info"].get("recent"), list)
            and isinstance(c["info"].get("prompts"), int) and "has_msg" in c["info"]
            and isinstance(c["shown"].get("recent"), list) and isinstance(c["shown"].get("prompts"), int)
            and info_ok(c["info"]) and info_ok(c["shown"]))


def session_files():
    """UUID-named .jsonl files directly inside each project folder. Unreadable folders are skipped."""
    found = []
    try:
        projects = sorted(e.path for e in os.scandir(PROJECTS) if e.is_dir(follow_symlinks=False))
    except OSError:
        return found
    for d in projects:
        try:
            names = sorted(os.listdir(d))
        except OSError:
            continue
        for n in names:
            if n.endswith(".jsonl") and UUID_RE.match(n[:-6]):
                found.append(Path(d) / n)
    return found


def scan(progress=None, force=False):
    cache = load_json(CACHE, {})
    if force or not isinstance(cache, dict) or cache.get("v") != CACHE_VER or not isinstance(cache.get("files"), dict):
        cache = {"v": CACHE_VER, "files": {}}
    files = session_files()
    new_files, sessions = {}, []
    for i, p in enumerate(files):
        try:
            st = os.stat(p)
            if not os.path.isfile(p):
                continue
            key = str(p)
            c = cache["files"].get(key)
            if not cache_entry_ok(c):
                c = None
            if c and c["mtime"] == st.st_mtime and c["size"] == st.st_size and c["ino"] == st.st_ino:
                ent = c
            else:
                if progress:
                    progress(i + 1, len(files))
                with open(p, "rb") as f:
                    same = (c is not None and st.st_size >= c["off"] and c["ino"] == st.st_ino
                            and crc_at(f, 0, 256) == c["head"] and crc_at(f, c["off"] - 256, min(256, c["off"])) == c["tail"])
                    if same:
                        info, off, shown = parse_file(p, c["info"], c["off"])  # only new lines
                    else:
                        info, off, shown = parse_file(p)
                    head = crc_at(f, 0, 256)
                    tail = crc_at(f, off - 256, min(256, off))
                ent = {"mtime": st.st_mtime, "size": st.st_size, "off": off, "info": info, "shown": shown,
                       "head": head, "tail": tail, "ino": st.st_ino}
            new_files[key] = ent
            s = dict(ent["shown"])
            s["size"] = st.st_size
            s["updated"] = st.st_mtime
            s["title"] = (s["custom_title"] or s["ai_title"] or s["first"]
                          or ("(no text prompts)" if s.get("has_msg") else "(empty session)"))
            s["project"] = short_path(s["cwd"]) if s["cwd"] else s["folder"]
            sessions.append(s)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue  # one bad file must never take the dashboard down
    if new_files != cache["files"]:
        save_json(CACHE, {"v": CACHE_VER, "files": new_files})
    return sessions


def is_empty(s):
    """True only when we are sure: no messages at all, nothing odd in the file, small, not live."""
    return (s["prompts"] == 0 and not s.get("has_msg") and not s.get("unsure") and s["size"] <= EMPTY_MAX
            and not s.get("custom_title") and time.time() - s["updated"] >= 120)


# ---------------------------------------------------------------- actions
def rename_session(s, title):
    p = Path(s["path"])
    title = clean(title).strip()
    if not title:
        raise ValueError("empty title")
    st = os.stat(p)
    with open(p, "rb") as f:
        f.seek(0, 2)
        needs_nl = False
        if f.tell():
            f.seek(-1, 2)
            needs_nl = f.read(1) != b"\n"
    if needs_nl and time.time() - st.st_mtime < 3:
        raise RuntimeError("the session is being written right now, try again in a moment")
    with open(p, "a", encoding="utf-8") as f:
        if needs_nl:
            f.write("\n")
        f.write(json.dumps({"type": "custom-title", "customTitle": title,
                            "sessionId": s["id"]}, ensure_ascii=False, separators=(",", ":")) + "\n")
    try:  # a rename is not activity: keep the old modification time so it does not look live
        os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))
    except OSError:
        pass


def delete_session(s):
    p = Path(s["path"])
    if p.parent.parent != PROJECTS or p.suffix != ".jsonl" or not UUID_RE.match(p.stem):
        raise RuntimeError("refusing: path outside the Claude projects folder")
    p.unlink()
    side = p.with_suffix("")  # per-session folder (subagents, tool results)
    if UUID_RE.match(side.name):
        if side.is_symlink():
            side.unlink()
        elif side.is_dir():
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
    if not current and os.environ.get("KITTY_WINDOW_ID"):
        current = "kitty"
    if not current and (os.environ.get("ALACRITTY_SOCKET") or os.environ.get("ALACRITTY_LOG")
                        or os.environ.get("TERM") == "alacritty"):
        current = "alacritty"
    gui.sort(key=lambda n: n != current)  # stable: current terminal first
    found += gui
    if forced:
        found.sort(key=lambda n: n != forced)
    return found


def forced_problem():
    """A message when SESSIONS_TERMINAL names something we cannot use, else ''."""
    forced = os.environ.get("SESSIONS_TERMINAL", "").lower()
    if forced and forced != "here" and forced not in available_terminals():
        return f"SESSIONS_TERMINAL={forced} is not available. "
    return ""


def write_launcher(cmd, cwd):
    """One-shot script that runs cmd in the user's own shell, then leaves a shell open."""
    fd, path = tempfile.mkstemp(prefix="claude-session-", suffix=".command")
    shell = os.environ.get("SHELL") or "/bin/sh"
    if not os.path.isabs(shell) or not os.access(shell, os.X_OK):
        shell = "/bin/sh"
    kind = os.path.basename(shell)
    if kind in ("bash", "zsh", "fish", "ksh"):
        run = f"exec {shlex.quote(shell)} -l -i -c {shlex.quote(f'{cmd}; exec {shlex.quote(shell)} -l')}\n"
    else:  # sh, dash, tcsh, csh, anything else: run through sh, then leave the user's shell open
        run = f"/bin/sh -c {shlex.quote(cmd)}\nexec {shlex.quote(shell)}\n"
    with os.fdopen(fd, "w") as f:
        f.write("#!/bin/sh\n"
                'rm -f -- "$0"\n'
                "unset CLAUDECODE CLAUDE_CODE_ENTRYPOINT\n"
                f"cd {shlex.quote(cwd)} || exit 1\n" + run)
    os.chmod(path, 0o700)
    return path


def tmux_text(s):
    return s.replace("#", "##")  # tmux expands #(...) and #{...} in names and folders


def open_in(name, cmd, cwd, title):
    """Run cmd in a new window of the named terminal. Raises on failure."""
    if name == "cmux":
        subprocess.run([cmux_bin(), "new-workspace", "--name", title, "--cwd", cwd,
                        "--command", cmd, "--focus", "true"],
                       check=True, capture_output=True, timeout=1.5, stdin=subprocess.DEVNULL)
        return
    script = write_launcher(cmd, cwd)
    try:
        if name == "tmux":
            argv = ["tmux", "new-window", "-n", tmux_text(title[:30]), "-c", tmux_text(cwd), shlex.quote(script)]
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
        subprocess.run(argv, check=True, capture_output=True, timeout=10, stdin=subprocess.DEVNULL)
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
MAX_EDIT = 2000


class LineEdit:
    """Editable text with a cursor. Zero-width characters stay attached to the character before."""

    def __init__(self, text=""):
        self.buf = list(clean(text))[:MAX_EDIT]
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

    def prev(self, i):
        i = max(0, i - 1)
        while i > 0 and cw(self.buf[i]) == 0:
            i -= 1
        return i

    def next(self, i):
        n = len(self.buf)
        i = min(n, i + 1)
        while i < n and cw(self.buf[i]) == 0:
            i += 1
        return i

    def insert(self, ch):
        self.insert_text(ch)

    def insert_text(self, text):
        add = list(clean(text))[:max(0, MAX_EDIT - len(self.buf))]
        self.buf[self.pos:self.pos] = add
        self.pos += len(add)

    def do(self, action):
        n = len(self.buf)
        if action == "left":
            self.pos = self.prev(self.pos)
        elif action == "right":
            self.pos = self.next(self.pos)
        elif action == "home":
            self.pos = 0
        elif action == "end":
            self.pos = n
        elif action == "word_left":
            self.pos = self.word_left()
        elif action == "word_right":
            self.pos = self.word_right()
        elif action == "backspace" and self.pos:
            i = self.prev(self.pos)
            del self.buf[i:self.pos]
            self.pos = i
        elif action == "delete" and self.pos < n:
            del self.buf[self.pos:self.next(self.pos)]
        elif action == "kill_word":
            i = self.word_left()
            del self.buf[i:self.pos]
            self.pos = i
        elif action == "kill_word_fwd":
            del self.buf[self.pos:self.word_right()]
        elif action == "kill_start":
            del self.buf[:self.pos]
            self.pos = 0
        elif action == "kill_end":
            del self.buf[self.pos:]

    def window(self, room):
        """Visible slice and cursor column when only `room` columns fit."""
        room = max(2, room)
        start, used = self.pos, 0
        while start > 0:  # walk back from the cursor while the text still fits
            w = cw(self.buf[start - 1])
            if used + w > room - 1:
                break
            used += w
            start -= 1
        while start > 0 and start < len(self.buf) and cw(self.buf[start]) == 0:
            start -= 1  # never begin on a combining mark
        out, total = [], 0
        for c in self.buf[start:]:
            if total + cw(c) > room:
                break
            out.append(c)
            total += cw(c)
        return "".join(out), sum(map(cw, self.buf[start:self.pos]))


EDIT_KEYS = {
    curses.KEY_LEFT: "left", curses.KEY_RIGHT: "right", curses.KEY_HOME: "home", curses.KEY_END: "end",
    curses.KEY_BACKSPACE: "backspace", curses.KEY_DC: "delete", curses.KEY_SLEFT: "word_left",
    curses.KEY_SRIGHT: "word_right", "\x7f": "backspace", "\b": "backspace", "\x01": "home",
    "\x05": "end", "\x02": "left", "\x06": "right", "\x04": "delete", "\x17": "kill_word",
    "\x15": "kill_start", "\x0b": "kill_end",
}
# What follows Esc for Option/Alt/Ctrl + arrow keys in common terminals
ESC_KEYS = {"b": "word_left", "f": "word_right", "d": "kill_word_fwd", "\x7f": "kill_word",
            "[D": "left", "[C": "right", "[H": "home", "[F": "end", "OD": "left", "OC": "right",
            "OH": "home", "OF": "end", "[1~": "home", "[4~": "end", "[7~": "home", "[8~": "end",
            "[1;3D": "word_left", "[1;3C": "word_right", "[1;5D": "word_left", "[1;5C": "word_right",
            "[1;9D": "word_left", "[1;9C": "word_right", "[1;2D": "word_left", "[1;2C": "word_right",
            "[3~": "delete", "[3;3~": "kill_word_fwd", "[3;5~": "kill_word_fwd"}
NAMED_KEYS = {b"kLFT3": "word_left", b"kRIT3": "word_right", b"kLFT5": "word_left", b"kRIT5": "word_right"}
# Escape sequences that mean a list key when the list (not an editor) is showing
LIST_ESC = {"[A": curses.KEY_UP, "[B": curses.KEY_DOWN, "OA": curses.KEY_UP, "OB": curses.KEY_DOWN,
            "[5~": curses.KEY_PPAGE, "[6~": curses.KEY_NPAGE, "[H": curses.KEY_HOME, "[F": curses.KEY_END,
            "OH": curses.KEY_HOME, "OF": curses.KEY_END, "[1~": curses.KEY_HOME, "[4~": curses.KEY_END}


class Paste:
    """Text that arrived inside a bracketed paste. Never a command."""

    def __init__(self, text):
        self.text = text


class EscSeq:
    """An escape sequence nobody asked for: swallowed, never a key press."""

    def __init__(self, seq):
        self.seq = seq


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
        self.state = load_state()
        self.status = ""
        self.status_bad = False
        self.exec_after = None
        self.last_key = 0.0   # when the previous key arrived
        self.fast = False     # the current key came right after another one (typed-ahead or pasted)
        self.unsaved = None   # pins that could not be written to disk
        enc = (getattr(scr, "encoding", None) or "ascii").lower().replace("_", "-")
        self.enc = None if enc in ("utf-8", "utf8") else enc  # None: the terminal takes any text

    # -- drawing helpers
    def put(self, y, x, s, attr=0):
        h, w = self.scr.getmaxyx()
        if y < 0 or y >= h or x >= w:
            return 0
        t = trunc(s, w - x - (1 if y == h - 1 else 0))
        if self.enc:  # e.g. LC_ALL=C: draw what the terminal can show
            t = t.encode(self.enc, "replace").decode(self.enc, "replace")
        try:
            self.scr.addstr(y, x, t, attr)
        except (curses.error, UnicodeError):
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
            try:
                self.scr.erase()
                msg = f"◆  Indexing sessions…  {i}/{n}"
                self.put(h // 2, max(0, (w - len(msg)) // 2), msg, self.C["accent"] | curses.A_BOLD)
                self.scr.refresh()
            except curses.error:
                pass

        cur = self.cur()
        try:
            self.sessions = scan(None if quiet else progress, force)
        except Exception as e:  # keep showing the last list
            self.say(f"Refresh failed: {clean(e) or type(e).__name__}", True)
        self.state = self.unsaved or load_state()
        self.marked &= {s["path"] for s in self.sessions}
        self.refilter(keep=cur["path"] if cur else None)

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
                if s["path"] == keep:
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
        left = ("   " + count + " · " + fmt_size(total) + " · auto-refresh", C["muted"])
        right = []
        if self.query:
            right += [("search ", C["muted"]), (self.query, C["accent"] | curses.A_BOLD), ("   ", 0)]
        right += [("sort ", C["muted"]), (SORTS[self.sort], C["text"] | curses.A_BOLD), ("   ", 0),
                  ("project ", C["muted"]), (self.project or "all", C["text"] | curses.A_BOLD)]
        rw = sum(len(t) for t, _ in right)
        lw0 = 2 + len("Claude Sessions")
        if lw0 + len(left[0]) + 2 + rw + 2 > w:  # not enough room: drop the "auto-refresh" note first
            left = (left[0].replace(" · auto-refresh", ""), left[1])
        self.puts(0, 1, [("◆ ", C["accent"] | curses.A_BOLD), ("Claude Sessions", C["text"] | curses.A_BOLD), left])
        if 1 + lw0 + len(left[0]) + 2 + rw + 2 <= w:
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
        self.top = max(0, min(self.top, len(self.view) - rows))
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
            elif self.project:
                self.puts(top_y + 1, 5, [("No sessions in this project  ·  p to switch", C["muted"])])
            else:
                self.puts(top_y + 1, 5, [("No sessions yet. Start one with ", C["muted"]),
                                         ("claude", C["accent"]), (f" and it will show up here.", C["muted"])])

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
            bad = self.status_bad
            self.put(y, 1, f" {'✗' if bad else '✓'}  {msg} ", C["err"] if bad else C["ok"])
        elif self.cur():
            s = self.cur()
            self.puts(y, 1, [(" ", 0), (short_path(s["cwd"]) if s["cwd"] else s["folder"], C["proj"]),
                             (f"  ·  {s['branch']}" if s.get("branch") and s["branch"] != "HEAD" else "", C["muted"]),
                             (" ", 0)])
        pos = [(" ", 0)]
        if self.marked:
            shown = sum(1 for x in self.view if x["path"] in self.marked)
            hidden = len(self.marked) - shown
            pos += [(f"{shown} marked" + (f" (+{hidden} hidden)" if hidden else ""), C["ok"]), ("  ·  ", C["faint"])]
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
    def pending(self, wait=0.0):
        """True when more input is already waiting (typed ahead, or part of a paste)."""
        try:
            return bool(select.select([sys.stdin], [], [], wait)[0])
        except (OSError, ValueError):
            return False

    def getch(self, timeout=-1):
        """One key. Ctrl+C is returned as '\\x03'. Raises curses.error when the timeout passes."""
        self.scr.timeout(timeout)
        try:
            return self.scr.get_wch()
        except KeyboardInterrupt:
            return "\x03"
        finally:
            self.scr.timeout(-1)

    def read_key(self, timeout=-1):
        """A character, a curses key code, a Paste, an EscSeq, or '\\x1b' for a plain Esc press."""
        ch = self.getch(timeout)
        if ch != "\x1b":
            return ch
        seq = self.rest_of_escape()
        if not seq:
            return "\x1b"
        if seq == "[200~":
            return Paste(self.read_paste())
        return EscSeq(seq)

    def rest_of_escape(self):
        """Characters that arrived together with Esc; empty for a plain Esc press."""
        seq = ""
        try:
            while len(seq) < 64:
                ch = self.getch(50)
                if not isinstance(ch, str) or ch == "\x03":
                    break
                seq += ch
                if len(seq) == 1:
                    if ch not in "[O]":
                        break  # Alt + a key
                elif seq[0] == "[":
                    if "@" <= ch <= "~":
                        break  # end of a CSI sequence
                elif seq[0] == "O":
                    break
                elif ch == "\x07" or seq.endswith("\x1b\\"):
                    break  # end of a terminal reply such as the colour query answer
        except curses.error:
            pass
        return seq

    def read_paste(self):
        end, buf = "\x1b[201~", []
        try:
            while len(buf) < 200000:
                ch = self.getch(1000)
                if isinstance(ch, str):
                    buf.append(ch)
                    if ch == "~" and "".join(buf[-6:]) == end:
                        del buf[-6:]
                        break
        except curses.error:
            pass
        return "".join(buf)

    def ask(self, label, init="", on_change=None):
        """Single-line editor on the bottom row. Returns str, or None on Esc."""
        ed = LineEdit(init)
        try:
            curses.curs_set(1)
        except curses.error:
            pass
        try:
            while True:
                self.draw_editor(label, ed)
                ch = self.read_key()
                before = ed.text
                if isinstance(ch, Paste):
                    ed.insert_text(ch.text)  # one line, never submits
                elif isinstance(ch, EscSeq):
                    ed.do(ESC_KEYS.get(ch.seq))
                elif ch in ("\n", "\r", curses.KEY_ENTER):
                    if self.pending(0.02):  # a newline inside pasted text, not a keypress
                        ed.insert_text(" ")
                    else:
                        return ed.text
                elif ch in ("\x1b", "\x03"):
                    return None
                elif ch in EDIT_KEYS:
                    ed.do(EDIT_KEYS[ch])
                elif isinstance(ch, str):
                    if ch.isprintable():
                        ed.insert(ch)
                elif ch == curses.KEY_RESIZE:
                    self.safe_draw()
                else:
                    ed.do(NAMED_KEYS.get(curses.keyname(ch)))
                if on_change and ed.text != before:
                    on_change(ed.text)
                    self.safe_draw()
        finally:
            try:
                curses.curs_set(0)
            except curses.error:
                pass

    def draw_editor(self, label, ed):
        h, w = self.scr.getmaxyx()
        try:
            self.scr.move(h - 1, 0)
            self.scr.clrtoeol()
        except curses.error:
            pass
        x = self.puts(h - 1, 1, [(f" {label} ", self.C["chip"]), ("  ", 0)])
        shown, col = ed.window(max(5, w - x - 2))
        self.put(h - 1, x, shown, self.C["text"] | curses.A_BOLD)
        if not ed.buf:
            self.put(h - 1, x + 1, "⏎ done · esc cancel", self.C["faint"])
        try:
            self.scr.move(h - 1, max(0, min(w - 1, x + col)))
        except curses.error:
            pass
        self.scr.refresh()

    def confirm(self, make_msg):
        """Enter = yes, Esc = no. Other keys, and Enter that comes too soon or with a paste, are ignored."""
        try:
            curses.flushinp()  # anything typed or pasted before the question must not answer it
        except curses.error:
            pass
        shown = time.time()
        while True:
            h, w = self.scr.getmaxyx()
            try:
                y = h - 2
                self.scr.move(y, 0)
                self.scr.clrtoeol()
                self.hline(y, 0, w, self.C["line"])
                self.put(y, 1, f" ⚠  {make_msg(w).strip()} ", self.C["err"])
                self.scr.move(h - 1, 0)
                self.scr.clrtoeol()
                self.chips(h - 1, w, [("⏎", "yes"), ("esc", "cancel")])
                self.scr.refresh()
            except curses.error:
                pass
            ch = self.read_key()
            now = time.time()
            quick = now - self.last_key < 0.1
            self.last_key = now
            if ch in ("\n", "\r", curses.KEY_ENTER):
                if now - shown < 0.15 or quick or self.pending(0.02):
                    continue
                return True
            if ch in ("\x1b", "\x03"):
                return False
            if ch == curses.KEY_RESIZE or isinstance(ch, EscSeq):
                continue
            return False  # any other key, or a paste, cancels: stray text must never be able to confirm

    def pager(self, text):
        # private temp file, removed as soon as the pager closes
        with tempfile.NamedTemporaryFile("w", suffix=".md", encoding="utf-8", errors="replace") as f:
            f.write(text)
            f.flush()
            curses.endwin()
            old = signal.signal(signal.SIGINT, signal.SIG_IGN)  # Ctrl+C belongs to the pager here
            try:
                if shutil.which("less"):
                    subprocess.call(["less", "-R", "+G", f.name])
                else:
                    print(text)
                    try:
                        input("\nPress Enter to go back ")
                    except EOFError:
                        pass
            finally:
                signal.signal(signal.SIGINT, old)
        self.scr.keypad(True)
        enable_paste()
        self.scr.clear()
        self.scr.refresh()

    def help(self):
        C = self.C
        while True:
            self.scr.erase()
            h, w = self.scr.getmaxyx()
            self.puts(0, 1, [("◆ ", C["accent"] | curses.A_BOLD), ("Keyboard shortcuts", C["text"] | curses.A_BOLD)])
            self.hline(1, 0, w, C["line"])
            lines = HELP.strip("\n").splitlines()
            gaps = 3 + len(lines) + sum(1 for ln in lines[1:] if ln[:18].strip()) <= h - 3
            y = 3
            for line in lines:
                section, key, desc = line[:18].strip(), line[18:28].strip(), line[28:].strip()
                if section:
                    if y > 3 and gaps:
                        y += 1
                    self.put(y, 3, section.upper(), C["muted"] | curses.A_BOLD)
                self.puts(y, 20, [(f"{key:<10}", C["accent"] | curses.A_BOLD), (desc, C["text"])])
                y += 1
            self.hline(h - 2, 0, w, C["line"])
            self.puts(h - 1, 1, [(" any key ", C["chip"]), ("  back to sessions", C["muted"])])
            self.scr.refresh()
            ch = self.read_key()
            if ch != curses.KEY_RESIZE and not isinstance(ch, (Paste, EscSeq)):
                return

    # -- actions
    def say(self, msg, bad=False):
        self.status, self.status_bad = " " + msg, bad

    def safe_draw(self):
        try:
            self.draw()
        except curses.error:
            pass

    def open_session(self, cwd, argv, title, here=False):
        """Run argv in a new terminal, or in this one. True means the dashboard should close."""
        if not cwd:
            self.say("This session has no known folder. Can't open it.", True)
            return False
        if not os.path.isabs(cwd) or not os.path.isdir(cwd):
            self.say(f"Folder missing: {cwd}. Can't open a session there.", True)
            return False
        if not shutil.which("claude"):
            self.say("claude command missing from PATH. Is Claude Code installed?", True)
            return False
        note = ""
        title = clean(title)
        if not here:
            note = forced_problem()
            used = open_new_terminal(resume_cmd(argv), cwd, title)
            if used:
                self.say(f"{note}Opened '{title}' in {MAC_APPS.get(used, used)}", bool(note))
                return False
        self.exec_after = (cwd, argv)  # no other terminal available: use this one
        return True

    def targets(self):
        """What d acts on: the marked sessions that are shown, else the selected one."""
        if self.marked:
            return [s for s in self.view if s["path"] in self.marked]
        c = self.cur()
        return [c] if c else []

    def toggle_pin(self, sid):
        state = load_state()  # another dashboard may have changed it
        pins = set(state["pinned"]) ^ {sid}
        state["pinned"] = sorted(pins)
        self.state = state
        if save_json(STATE, state):
            self.unsaved = None
        else:
            self.unsaved = state
            self.say("Couldn't save pins (is the Claude folder read-only?). Pin kept until you quit.", True)

    def run(self):
        global RESUMED
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        self.setup_colors()
        self.scr.keypad(True)
        enable_paste()
        self.reload()
        idle = 0
        while True:
            if RESUMED:  # back from Ctrl+Z
                RESUMED = False
                enable_paste()
                self.scr.clear()
            self.safe_draw()
            try:
                ch = self.read_key(REFRESH_MS)
            except curses.error:  # no key pressed: auto-refresh
                idle += 1
                if idle >= 2:
                    self.status = ""
                self.reload(quiet=True)
                continue
            idle = 0
            now = time.time()
            self.fast = now - self.last_key < 0.08
            self.last_key = now
            self.status, self.status_bad = "", False
            if isinstance(ch, Paste):
                self.say("Ignored pasted text. Paste into search or rename instead.")
                continue
            if isinstance(ch, EscSeq):
                ch = LIST_ESC.get(ch.seq)
                if ch is None:
                    continue
            try:
                if self.handle(ch):
                    return
            except Exception as e:  # a failed action must never close the dashboard
                self.say(f"Failed: {clean(e) or type(e).__name__}", True)

    def handle(self, ch):
        """One key press in the list. True means close the dashboard."""
        s = self.cur()
        n = len(self.view)
        h, _ = self.scr.getmaxyx()
        page = max(1, h - 5)
        if ch in ("q", "Q", "\x03"):
            return True
        elif ch in (curses.KEY_DOWN, "j"):
            self.sel = max(0, min(n - 1, self.sel + 1))
        elif ch in (curses.KEY_UP, "k"):
            self.sel = max(0, self.sel - 1)
        elif ch == curses.KEY_NPAGE:
            self.sel = max(0, min(n - 1, self.sel + page))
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
            self.say("Reloaded")
        elif ch == "/":
            old, old_path = self.query, s["path"] if s else None

            def live(q):
                self.query = q
                self.sel = 0
                self.refilter()
            res = self.ask("search", self.query, on_change=live)
            if res is None:
                self.query = old
                self.refilter(keep=old_path)
        elif ch == "\x1b":  # Esc: clear search first, otherwise close dashboard
            if self.query:
                self.query = ""
                self.refilter(keep=s["path"] if s else None)
            else:
                return True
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
            self.sel = max(0, min(n - 1, self.sel + 1))
        elif ch == "a":
            self.marked |= {x["path"] for x in self.view}
        elif ch == "u":
            self.marked.clear()
        elif ch == "E":
            empties = {x["path"] for x in self.view if is_empty(x)}
            self.marked |= empties
            if empties:
                self.say(f"Marked {len(empties)} empty session(s). Press d to delete the marked ones.")
            else:
                self.say("No empty sessions found.")
        elif ch == "*" and s:
            self.toggle_pin(s["id"])
            self.refilter(keep=s["path"])
        elif ch == "r" and s:
            init = s["custom_title"] or s["ai_title"] or s["first"] or ""
            t = self.ask("rename", init)
            if t and t.strip():
                try:
                    rename_session(s, t)
                except Exception as e:
                    self.say(f"Rename failed: {clean(e) or type(e).__name__}", True)
                else:
                    self.reload()
                    self.say(f"Renamed to '{clean(t).strip()}'")
        elif ch == "d":
            if self.fast or self.pending():  # keys arrive in a stream: pasted text, not a decision
                curses.flushinp()
                self.say("Ignored pasted text.")
                return False
            tg = self.targets()
            if self.marked and not tg:
                self.say("The marked sessions are hidden by search or project. Press u to unmark.", True)
                return False
            if not tg:
                return False
            live = [x for x in tg if time.time() - x["updated"] < 120]

            def msg(w):
                room = w - 6
                if len(tg) != 1:
                    what = f"{len(tg)} marked sessions"
                    for warn in (("  (one looks LIVE right now!)", " (LIVE!)") if live else ("",)):
                        m = f"Delete {what} permanently?{warn}"
                        if len(m) <= room:
                            return m
                    return "Delete? (LIVE!)" if live else "Delete?"
                for warn in (("  (one looks LIVE right now!)", " (LIVE!)") if live else ("",)):
                    fixed = len(f"Delete '' permanently?{warn}")
                    tl = min(50, room - fixed)
                    if tl >= 6:
                        return f"Delete '{trunc(tg[0]['title'], tl)}' permanently?{warn}"
                return "Delete? (LIVE!)" if live else "Delete?"
            if self.confirm(msg):
                errs, gone = 0, []
                for x in tg:
                    try:
                        delete_session(x)
                        gone.append(x)
                    except FileNotFoundError:
                        gone.append(x)
                    except Exception:
                        errs += 1
                self.marked -= {x["path"] for x in gone}
                self.reload()
                left = {x["id"] for x in self.sessions}
                state = load_state()
                state["pinned"] = [i for i in state["pinned"] if i in left or i not in {x["id"] for x in gone}]
                self.state = state
                save_json(STATE, state)
                self.say(f"Deleted {len(gone)} session(s)" + (f", {errs} failed" if errs else ""), bool(errs))
        elif ch in ("\n", "\r", curses.KEY_ENTER, "o", "f") and s:
            argv = ["claude", "--resume", s["id"]] + (["--fork-session"] if ch == "f" else [])
            title = ("fork: " if ch == "f" else "") + trunc(s["title"], 40)
            if self.open_session(s["cwd"], argv, title, here=ch == "o"):
                return True
        elif ch == "n" and s:
            if self.open_session(s["cwd"], ["claude"], "new: " + os.path.basename(s["cwd"] or "")):
                return True
        elif ch == "c" and s:
            cmd = f"cd {shlex.quote(s['cwd'] or '.')} && {resume_cmd(['claude', '--resume', s['id']])}"
            if copy_text(cmd):
                self.say("Copied: " + cmd)
            else:
                self.say("Clipboard tool missing. Run: " + cmd, True)
        elif ch == "v" and s:
            self.say("Reading transcript…")
            self.safe_draw()
            self.pager(f"# {clean(s['title'])}\n" + transcript(s["path"]))
        elif ch == "x" and s:
            self.say("Exporting…")
            self.safe_draw()
            self.export(s)
        return False

    def export(self, s):
        safe = re.sub(r"[^\w\- ]+", "", clean(s["title"]))[:60].strip().replace(" ", "-") or "session"
        folder = HOME / "Downloads"
        base = folder if folder.is_dir() else HOME
        text = (f"# {clean(s['title'])}\n\nSession `{s['id']}` · {clean(short_path(s['cwd']))}\n"
                + transcript(s["path"]))
        for i in range(1, 1000):  # never overwrite an earlier export
            out = base / f"claude-session-{safe}-{s['id'][:8]}{'' if i == 1 else '-' + str(i)}.md"
            try:
                with open(out, "x", encoding="utf-8", errors="replace") as f:
                    f.write(text)
                break
            except FileExistsError:
                continue
        else:
            raise RuntimeError("too many exports with this name")
        self.say(f"Exported to {short_path(str(out))}")


def resume_cmd(argv):
    """argv as a shell command that keeps a custom Claude config folder."""
    pre = ["env", f"CLAUDE_CONFIG_DIR={CLAUDE_DIR}"] if os.environ.get("CLAUDE_CONFIG_DIR") else []
    return shlex.join(pre + list(argv))


def print_list():
    try:
        sys.stdout.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass
    try:
        for s in sorted(scan(), key=lambda s: -s["updated"]):
            print(f"{s['id']}  {fmt_age(s['updated']):>5}  {s['prompts']:>4}  {clean(s['project']):<28}  "
                  f"{clean(s['title'])[:70]}")
        sys.stdout.flush()
    except OSError as e:  # for example: --list | head, or a full disk
        try:
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        except OSError:
            pass
        if not isinstance(e, BrokenPipeError):
            sys.exit(f"Could not write the list: {clean(e)}")


def launch():
    cmd = shlex.join([sys.executable, os.path.abspath(__file__)])
    if os.environ.get("CLAUDE_CONFIG_DIR"):
        cmd = shlex.join(["env", f"CLAUDE_CONFIG_DIR={CLAUDE_DIR}"]) + " " + cmd
    used = open_new_terminal(cmd, os.getcwd(), "Claude Sessions")
    print(f"Session dashboard opened in {MAC_APPS.get(used, used)}." if used else
          "No terminal could be opened from here. Run `claude --session` in a terminal instead.")


def _stop(signum, frame):
    sys.exit(128 + signum)  # unwinds through curses.wrapper, so the terminal is restored


def _resumed(signum, frame):
    global RESUMED
    RESUMED = True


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
    if os.environ.get("TERM", "") in ("", "dumb", "unknown"):
        sys.exit(f"The dashboard needs a real terminal (TERM={os.environ.get('TERM', '')}). "
                 "Use `claude-sessions --list` here.")
    signal.signal(signal.SIGHUP, _stop)  # closing the tab ends the process and cleans up
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGCONT, _resumed)
    os.environ.setdefault("ESCDELAY", "25")
    global LIGHT
    LIGHT = detect_light()
    holder = {}

    def wrapped(scr):
        app = App(scr)
        app.run()
        holder["exec"] = app.exec_after

    try:
        curses.wrapper(wrapped)
    except curses.error as e:
        sys.exit(f"The dashboard can't run in this terminal ({e}). Use `claude-sessions --list` instead.")
    except KeyboardInterrupt:
        pass
    finally:
        disable_paste()
    if holder.get("exec"):
        cwd, argv = holder["exec"]
        try:
            os.chdir(cwd)
            print(f"→ {' '.join(argv)}  (in {clean(short_path(cwd))})")
            sys.stdout.flush()
            os.execvp(argv[0], argv)
        except OSError as e:
            sys.exit(f"Could not start {argv[0]}: {clean(e)}")


if __name__ == "__main__":
    main()
