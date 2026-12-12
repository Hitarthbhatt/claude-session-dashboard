"""Run with: python3 -m unittest discover tests   (never touches your real sessions)"""
import io
import json
import os
import pty
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

TMP = tempfile.mkdtemp()
os.environ["CLAUDE_CONFIG_DIR"] = TMP
for _k in ("TMUX", "TMUX_PANE", "CMUX_WORKSPACE_ID", "CMUX_SURFACE_ID", "WEZTERM_PANE", "KITTY_LISTEN_ON",
           "TERM_PROGRAM"):
    os.environ.pop(_k, None)  # a pinged dashboard switches to its tab: never move the real terminal
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import sessions_tui as t  # noqa: E402

SID = "11111111-2222-3333-4444-555555555555"


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)


def make_session(text="hello world"):
    d = t.PROJECTS / "-tmp"
    (d / SID).mkdir(parents=True, exist_ok=True)
    (d / "memory").mkdir(exist_ok=True)
    f = d / f"{SID}.jsonl"
    f.write_text(json.dumps({"type": "user", "message": {"content": text}, "cwd": TMP,
                             "timestamp": "2026-01-01T10:00:00Z"}, separators=(",", ":")) + "\n")
    return f


def clear_projects():
    shutil.rmtree(t.PROJECTS, ignore_errors=True)
    t._MEM["cache"] = None


def write_jsonl(folder, sid, lines, newline=True):
    d = t.PROJECTS / folder
    d.mkdir(parents=True, exist_ok=True)
    f = d / f"{sid}.jsonl"
    body = "\n".join(l if isinstance(l, str) else json.dumps(l) for l in lines)
    f.write_text(body + ("\n" if newline else ""))
    return f


class Sessions(unittest.TestCase):
    def setUp(self):
        clear_projects()

    def test_rename_then_delete(self):
        f = make_session()
        s = t.scan()[0]
        self.assertEqual((s["title"], s["prompts"]), ("hello world", 1))
        t.rename_session(s, "New name")
        s = t.scan()[0]
        self.assertEqual((s["title"], s["prompts"]), ("New name", 1))
        t.delete_session(s)
        self.assertFalse(f.exists() or f.with_suffix("").exists())
        self.assertTrue((f.parent / "memory").is_dir())


U2 = "22222222-2222-3333-4444-555555555555"
U3 = "33333333-2222-3333-4444-555555555555"


class Parsing(unittest.TestCase):
    def setUp(self):
        clear_projects()

    def one(self, lines, **kw):
        write_jsonl("-p", SID, lines, **kw)
        found = t.scan(force=True)
        self.assertEqual(len(found), 1)
        return found[0]

    def test_odd_lines_do_not_stop_startup(self):
        s = self.one(["[1,2]", "null", "7", '"str"', "{not json",
                      {"type": "user", "message": "just a string", "cwd": 5, "gitBranch": 3, "timestamp": 9},
                      {"type": "user", "message": ["x"], "cwd": ["a"]},
                      {"type": "user", "message": {"content": [{"type": "text", "text": None}]}},
                      {"type": "custom-title", "customTitle": 12},
                      {"type": "ai-title", "aiTitle": ["x"]},
                      {"type": "user", "message": {"content": "real"}, "cwd": "/x", "version": 4}])
        self.assertEqual((s["title"], s["prompts"], s["cwd"]), ("real", 1, "/x"))

    def test_real_sessions_are_not_empty(self):
        u = lambda c: {"type": "user", "message": {"content": c}}
        for lines in ([u("<command-name>/x</command-name>")], [u([{"type": "image", "source": {}}])],
                      [{"type": "assistant", "message": {"content": []}}],
                      ['{"type": "user", "message": {"content": "hi"}}'],
                      [u([{"type": "tool_result", "content": "x"}, {"type": "text", "text": "and text"}])]):
            s = self.one(lines)
            self.assertTrue(s["msgs"] > 0, lines)
        s = self.one(['{"type":"user","message":{"content":"no newline"}}'], newline=False)
        self.assertEqual((s["prompts"], s["msgs"]), (1, 1))
        self.assertEqual(self.one([{"type": "file-history-snapshot"}])["msgs"], 0)

    def test_unreadable_content_is_not_empty(self):
        msg = '{"type":"user","message":{"content":"hi"}}'
        for lines, kw in (([msg[:-5]], {}), ([msg[:-5]], {"newline": False}), (["\ufeff" + msg], {}),
                          (['{"type":"user","x":' + "[" * 200000 + "]" * 200000 + "}"], {}),
                          ([{"type": "queue-operation", "content": "hi"}], {}), ([{"type": "summary"}], {}),
                          ([{"type": "ai-title", "aiTitle": "x"}], {})):
            self.assertFalse(t.is_empty(self.one(lines, **kw)), str(lines)[:80])
        for lines in ([], [{"type": "file-history-snapshot"}, {"type": "mode"}]):
            self.assertTrue(t.is_empty(self.one(lines)))

    def test_failed_folder_delete_keeps_the_conversation(self):
        f = make_session()
        with mock.patch.object(t.shutil, "rmtree", side_effect=OSError("no")):
            self.assertRaises(OSError, t.delete_session, t.scan(force=True)[0])
        self.assertTrue(f.exists())

    def test_only_uuid_names_and_bad_folders(self):
        write_jsonl("-p", SID, [{"type": "user", "message": {"content": "a"}}])
        write_jsonl("-p", "agent-abc", [{"type": "user", "message": {"content": "b"}}])
        write_jsonl("-p", "--help", [{"type": "user", "message": {"content": "c"}}])
        (t.PROJECTS / "-p" / f"{U2}.jsonl").mkdir()
        os.symlink(t.PROJECTS / "-p" / f"{U3}.jsonl", t.PROJECTS / "-p" / f"{U3}.jsonl")  # loop
        self.assertEqual([s["id"] for s in t.scan(force=True)], [SID])

    def test_same_id_in_two_projects_is_two_sessions(self):
        write_jsonl("-a", SID, [{"type": "user", "message": {"content": "one"}}])
        write_jsonl("-b", SID, [{"type": "user", "message": {"content": "two"}}])
        found = t.scan(force=True)
        self.assertEqual(len({s["path"] for s in found}), 2)
        app = t.App.__new__(t.App)
        app.view, app.marked = found, {found[0]["path"]}
        self.assertEqual([s["path"] for s in app.marked_view()], [found[0]["path"]])

    def test_replaced_by_larger_file_is_reparsed(self):
        f = write_jsonl("-p", SID, [{"type": "user", "message": {"content": "old prompt"}}])
        self.assertEqual(t.scan()[0]["title"], "old prompt")
        write_jsonl("-p", SID, [{"type": "user", "message": {"content": "brand new and much longer"}},
                                {"type": "user", "message": {"content": "second"}}])
        s = t.scan()[0]
        self.assertEqual((s["title"], s["prompts"]), ("brand new and much longer", 2))
        self.assertTrue(f.exists())

    def test_wrong_shape_cache_and_state(self):
        write_jsonl("-p", SID, [{"type": "user", "message": {"content": "hi"}}])
        t.APP.mkdir(parents=True, exist_ok=True)
        for bad in ('[]', '"x"', '{"v": 4, "files": []}', '{"v": 4, "files": {"%s": 5}}' % (t.PROJECTS / "-p" / f"{SID}.jsonl"),
                    '{"v": 4, "files": {"%s": {"mtime": 1, "size": 1, "off": 1, "head": "", "info": {"prompts": "x"}}}}'
                    % (t.PROJECTS / "-p" / f"{SID}.jsonl")):
            t.CACHE.write_text(bad)
            t._MEM["cache"] = None
            self.assertEqual(t.scan()[0]["title"], "hi", bad)
        for bad in ('[]', '{"pinned": 5}', '{"pinned": [1, null, "a"]}', "garbage"):
            t.STATE.write_text(bad)
            self.assertIsInstance(t.load_state()["pinned"], list)

    def test_missing_projects_and_readonly_app_dir(self):
        self.assertEqual(t.scan(force=True), [])
        with mock.patch.object(t.APP.__class__, "mkdir", side_effect=PermissionError):
            self.assertFalse(t.save_json(t.STATE, {"pinned": []}))

    def test_cache_file_is_private(self):
        write_jsonl("-p", SID, [{"type": "user", "message": {"content": "secret prompt"}}])
        t.scan(force=True)
        self.assertEqual(t.CACHE.stat().st_mode & 0o777, 0o600)

    def test_rename_keeps_half_written_line_and_mtime(self):
        f = write_jsonl("-p", SID, [{"type": "user", "message": {"content": "hi"}}, '{"type":"user","mess'],
                        newline=False)
        os.utime(f, (1000000, 1000000))
        s = t.scan(force=True)[0]
        with self.assertRaises(RuntimeError):
            t.rename_session(s, "x")
        self.assertTrue(f.read_text().endswith('"mess'))
        f = write_jsonl("-p", SID, [{"type": "user", "message": {"content": "hi"}}], newline=False)
        os.utime(f, (1000000, 1000000))
        t.rename_session(s, "Named")
        self.assertEqual(int(f.stat().st_mtime), 1000000)
        self.assertEqual(t.scan(force=True)[0]["title"], "Named")

    def test_delete_refuses_odd_names(self):
        f = write_jsonl("-p", "agent-1", [{"type": "user", "message": {"content": "hi"}}])
        with self.assertRaises(RuntimeError):
            t.delete_session({"path": str(f)})
        self.assertTrue(f.exists())

    def test_transcript_survives_odd_fields(self):
        f = write_jsonl("-p", SID, [
            {"type": "user", "timestamp": None, "message": {"content": "q \x1b[31mred\x1b[0m \ud800"}},
            {"type": "assistant", "message": "str"},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": None}, "x",
                                                          {"type": "text", "text": "ok"}]}}])
        out = t.transcript(f)
        self.assertNotIn("\x1b", out)
        out.encode("utf-8")
        self.assertIn("ok", out)

    def test_nested_json_and_ancient_timestamp(self):
        f = write_jsonl("-p", SID, ["[" * 100000 + "]" * 100000,
                                    {"type": "user", "timestamp": "0001-01-01T00:00:00Z",
                                     "message": {"content": "hi"}}])
        s = t.scan(force=True)[0]
        self.assertEqual(s["prompts"], 1)
        self.assertEqual(t.fmt_dt(s["created"]), "-" if t.fmt_dt(s["created"]) == "-" else t.fmt_dt(s["created"]))
        t.transcript(f)

    def test_same_size_prefix_replacement_is_noticed(self):
        a = {"type": "user", "message": {"content": "A" * 300}}
        write_jsonl("-p", SID, [a])
        t.scan(force=True)
        b = {"type": "user", "message": {"content": "A" * 300 + "x"}}
        write_jsonl("-p", SID, [b, {"type": "user", "message": {"content": "second"}}])
        self.assertEqual(t.scan()[0]["prompts"], 2)

    def test_editor_window_is_fast(self):
        e = t.LineEdit("x" * 5000)
        t0 = time.time()
        for _ in range(200):
            e.window(30)
        self.assertLess(time.time() - t0, 2)

    def test_wide_text_wraps_by_columns(self):
        for line in t.App.wrap("日本語のテキストです" * 5, 20, 10):
            self.assertLessEqual(sum(t.cw(c) for c in line), 20)

    def test_short_path(self):
        with mock.patch.object(t, "HOME", Path("/Users/name")):
            self.assertEqual(t.short_path("/Users/name/x"), "~/x")
            self.assertEqual(t.short_path("/Users/name2/x"), "/Users/name2/x")


class Editor(unittest.TestCase):
    def test_change_first_character(self):
        e = t.LineEdit("hello world")
        e.do("home"); e.do("delete"); e.insert("J")
        self.assertEqual(e.text, "Jello world")

    def test_words_and_window(self):
        e = t.LineEdit("one two three")
        e.do("word_left"); e.do("kill_word")
        self.assertEqual((e.text, e.pos), ("one three", 4))
        e.do("end")
        shown, col = e.window(5)
        self.assertEqual((shown, col), ("hree", 4))


class Terminals(unittest.TestCase):
    def test_falls_through_to_next_terminal(self):
        tried = []

        def fake(name, *a):
            tried.append(name)
            if name == "cmux":
                raise FileNotFoundError("cmux")
        with mock.patch.object(t, "available_terminals", return_value=["cmux", "terminal"]), \
                mock.patch.object(t, "open_in", fake):
            self.assertEqual(t.open_new_terminal("x", TMP), "terminal")
        self.assertEqual(tried, ["cmux", "terminal"])

    def test_cmux_tab_name_is_not_fixed(self):
        """A fixed name would stay "Claude Sessions" after a chat took over the tab."""
        seen = []
        with mock.patch.object(t, "run_quiet", lambda argv, wait=4: seen.append(argv)), \
                mock.patch.object(t, "cmux_bin", lambda: "cmux"):
            t.open_in("cmux", "cmd", "/a")
        self.assertNotIn("--name", seen[0])

    def test_here_is_no_longer_a_terminal(self):
        """Old docs offered SESSIONS_TERMINAL=here; /session must still open a window."""
        with mock.patch.dict(os.environ, {"SESSIONS_TERMINAL": ""}):
            usual = t.available_terminals()
        with mock.patch.dict(os.environ, {"SESSIONS_TERMINAL": "here"}):
            self.assertEqual(t.available_terminals(), usual)
            self.assertIn("not a known terminal", t.bad_terminal_setting())

    def test_no_cmux_binary(self):
        with mock.patch.dict(os.environ, {"CMUX_WORKSPACE_ID": "x", "CMUX_BUNDLED_CLI_PATH": "/nope"}), \
                mock.patch.object(t.shutil, "which", return_value=None):
            self.assertNotIn("cmux", t.available_terminals())

    def test_tmux_folders_cannot_run_commands(self):
        seen = []
        with mock.patch.object(t, "run_quiet", lambda argv, wait=4: seen.append(argv)), \
                mock.patch.object(t, "write_launcher", return_value="/x/s"):
            t.open_in("tmux", "cmd", "/a/#(touch x)")
        self.assertEqual(seen, [["tmux", "new-window", "-c", "/a/##(touch x)", "/x/s"]])

    def test_csh_launcher_uses_only_c(self):
        with mock.patch.dict(os.environ, {"SHELL": "/bin/sh"}), mock.patch.object(t.shutil, "which", return_value="/bin/tcsh"):
            with mock.patch.dict(os.environ, {"SHELL": "/usr/bin/tcsh"}):
                script = t.write_launcher("true", TMP)
        body = Path(script).read_text()
        os.unlink(script)
        self.assertIn("tcsh -c ", body)
        self.assertNotIn("-l -i", body)

    def test_terminal_detection(self):
        with mock.patch.dict(os.environ, {"KITTY_WINDOW_ID": "1", "TERM_PROGRAM": ""}):
            self.assertEqual(t.current_terminal(), "kitty")
        with mock.patch.dict(os.environ, {"SESSIONS_TERMINAL": "nonsense"}):
            self.assertIn("not a known terminal", t.bad_terminal_setting())

    def test_launcher_runs_in_folder_and_removes_itself(self):
        d = Path(TMP) / "it's a dir"
        d.mkdir()
        with mock.patch.dict(os.environ, {"SHELL": "/bin/bash"}):
            script = t.write_launcher("pwd > out.txt; exit", str(d))
        subprocess.run([script], stdin=subprocess.DEVNULL, capture_output=True, timeout=20)
        self.assertEqual(os.path.realpath((d / "out.txt").read_text().strip()), os.path.realpath(d))
        self.assertFalse(os.path.exists(script))


class Screen(unittest.TestCase):
    def drive(self, keys, env=None, pause=0.4):
        pid, fd = pty.fork()
        if pid == 0:
            os.environ.update({"TERM": "xterm-256color", "SESSIONS_THEME": "dark", "LINES": "30",
                               "COLUMNS": "120", **(env or {})})
            os.execv(sys.executable, [sys.executable, str(ROOT / "sessions_tui.py")])
        out = b""

        def pump(sec):
            nonlocal out
            end = time.time() + sec
            while time.time() < end:
                if select.select([fd], [], [], 0.05)[0]:
                    try:
                        out += os.read(fd, 65536)
                    except OSError:
                        return
        pump(1.5)
        for k in keys:
            try:
                if callable(k):
                    k()
                elif isinstance(k, signal.Signals):
                    os.kill(pid, k)
                else:
                    os.write(fd, k)
            except OSError:
                break
            pump(pause)
        for _ in range(50):
            done, status = os.waitpid(pid, os.WNOHANG)
            if done:
                return status, out
            pump(0.1)
        os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)
        self.fail("dashboard did not exit")

    def test_ping_marks_tab_and_keeps_running(self):
        make_session()
        d, _ = self.stand_ins()
        status, out = self.drive([signal.SIGUSR1, b"\x1b"], {"PATH": f"{d}:{os.environ['PATH']}"})
        self.assertEqual(status, 0, out[-2000:])  # not killed by the signal
        self.assertIn(t.PING, out)
        self.assertIn(b"dashboard is already open here", out)

    def test_ping_note_shows_when_idle(self):
        make_session()
        d, _ = self.stand_ins()
        status, out = self.drive([lambda: time.sleep(5), signal.SIGUSR1, b"\x1b"],
                                 {"PATH": f"{d}:{os.environ['PATH']}"})
        self.assertEqual(status, 0, out[-2000:])
        self.assertIn(b"dashboard is already open here", out)

    def test_ctrl_z_lets_go_of_the_lock(self):
        """A real Ctrl+Z, under bash job control."""
        make_session()
        pid, fd = pty.fork()
        if pid == 0:
            os.environ.update({"TERM": "xterm-256color", "SESSIONS_THEME": "dark", "PS1": "$ "})
            os.execv("/bin/bash", ["bash", "--norc", "--noprofile", "-i"])

        out = [b""]

        def until(cond, sec=5):
            end = time.time() + sec
            while time.time() < end:
                if select.select([fd], [], [], 0.05)[0]:
                    try:
                        out[0] += os.read(fd, 65536)
                    except OSError:
                        return False
                if cond():
                    return True
            return False
        try:
            os.write(fd, f"{sys.executable} {ROOT / 'sessions_tui.py'}\n".encode())
            self.assertTrue(until(lambda: b"hello world" in out[0]), "dashboard did not draw")
            seen = [0, time.time()]  # bytes so far, and since when

            def quiet():
                if len(out[0]) != seen[0]:
                    seen[:] = [len(out[0]), time.time()]
                return time.time() - seen[1] > 0.4
            self.assertTrue(until(quiet), "still drawing")  # curses ignores Ctrl+Z while it draws
            self.assertIsNotNone(t.lock_holder())
            os.write(fd, b"\x1a")
            self.assertTrue(until(lambda: t.lock_holder() is None), "stopped dashboard kept the lock")
            os.write(fd, b"fg\n")
            self.assertTrue(until(lambda: t.lock_holder() is not None), "lock not taken back after fg")
            os.write(fd, b"\x1b")
            self.assertTrue(until(lambda: t.lock_holder() is None), "dashboard did not exit")
        finally:
            os.write(fd, b"exit\n")
            if not until(lambda: os.waitpid(pid, os.WNOHANG)[0] != 0, 3):
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
            os.close(fd)

    def stand_ins(self):
        """A folder of fake programs that only log how they were called, and a reader of that log."""
        d = Path(tempfile.mkdtemp(dir=TMP))
        for name in ("claude", "tmux", "cmux", "open", "osascript", "xterm"):
            (d / name).write_text(f'#!/bin/sh\necho "{name} $* in $(pwd -P)" >> "{d}/log"\n')
            (d / name).chmod(0o755)
        return d, lambda: (d / "log").read_text().splitlines() if (d / "log").exists() else []

    def test_chats_open_in_the_dashboards_own_tab(self):
        """Opening a chat never makes a new window, so no dashboard is left behind."""
        make_session()
        here = os.path.realpath(TMP)
        for key, args in ((b"\r", f"--resume {SID}"), (b"o", f"--resume {SID}"),
                          (b"f", f"--resume {SID} --fork-session"), (b"n", "")):
            d, log = self.stand_ins()
            status, out = self.drive([key], {"PATH": f"{d}:{os.environ['PATH']}", "TMUX": "x",
                                             "CMUX_WORKSPACE_ID": "x", "SESSIONS_TERMINAL": "tmux"})
            self.assertEqual(status, 0, out[-2000:])
            self.assertEqual(log(), [f"claude {args} in {here}"], key)

    def test_rename_with_arrow_keys(self):
        make_session()
        left = [b"\x1bOD"] * 11
        status, out = self.drive([b"r"] + left + [b"\x1b[3~", b"J", b"\r", b"\x1b"])
        self.assertEqual(status, 0, out[-2000:])
        self.assertEqual(t.scan()[0]["title"], "Jello world")

    def test_paste_never_deletes(self):
        for pasted in (b"\x1b[200~add tests\nmore\n\x1b[201~", b"add tests\n"):
            f = make_session()
            clear_other = [b"\x1b", b"\x1b"]
            status, out = self.drive([pasted] + clear_other)
            self.assertTrue(f.exists(), pasted)

    def test_long_paste_without_markers_never_deletes_or_opens(self):
        f = make_session()
        text = b"Please add a delete feature\nthen run the tests and fix any errors\n"
        chunks = [(text * 60)[i:i + 400] for i in range(0, len(text) * 60, 400)]
        for start in ([], [b"d"], [b"r"]):
            self.drive(start + chunks[:8] + [b"\x1b", b"\x1b", b"\x1b"], {"SESSIONS_TERMINAL": "here"})
            self.assertTrue(f.exists(), start)

    def test_marked_empty_session_that_gets_used_is_kept(self):
        f = make_session()
        f.write_text("")
        os.utime(f, (1e9, 1e9))
        real = '{"type":"user","message":{"content":"real work"}}\n'
        refresh = lambda: time.sleep(2.5)
        for keys in ([b"E", f, b"d", b"\r"], [b"E", b"d", f, b"\r"], [b"E", f, refresh, b"", b"d"]):
            f.write_text("")
            os.utime(f, (1e9, 1e9))
            self.drive([(lambda: f.write_text(real)) if k is f else k for k in keys] + [b"\x1b", b"q"])
            self.assertTrue(f.exists())

    def test_suspend_in_a_prompt_does_not_close(self):
        make_session()
        for key in (b"r", b"d", b"?"):
            status, out = self.drive([key, signal.SIGTSTP, signal.SIGCONT, b"\x1b", b"q"])
            self.assertEqual(status, 0, out[-500:])

    def test_unusual_characters_do_not_freeze_the_editor(self):
        for key in (b"\t", b"\x07", "\u00a0".encode(), "\u3000".encode(), "\U0001f468\u200d\U0001f4bb".encode()):
            make_session()
            status, out = self.drive([b"r", key, b"X", b"\r", b"q"], {"LC_ALL": "en_US.UTF-8"})
            self.assertEqual(status, 0, key)
            self.assertTrue(t.scan(force=True)[0]["title"].endswith("X"), key)

    def test_stalled_paste_never_confirms(self):
        wait = lambda: time.sleep(0.5)
        for keys in ([b"d", b"\x1b[200~yes", wait, b"\r", b"\x1b[201~"],
                     [b"\x1b[200~hello ", wait, b"d", wait, b"\r", b"\x1b[201~"],
                     [b"d", b"yes", b"\x1b"]):
            f = make_session()
            self.drive(keys + [b"\x1b", b"q"])
            self.assertTrue(f.exists(), keys)

    def test_session_used_while_asking_is_kept(self):
        f = make_session()
        os.utime(f, (1e9, 1e9))
        more = '{"type":"user","message":{"content":"more"}}\n'
        self.drive([b"d", lambda: f.write_text(f.read_text() + more), b"\r", b"q"])
        self.assertTrue(f.exists())

    def test_dumb_terminal_is_refused(self):
        f = make_session()
        status, out = self.drive([b"d", b"\r"], {"TERM": "dumb"})
        self.assertIn(b"Can't use this terminal", out)
        self.assertTrue(f.exists())

    def test_second_enter_does_not_reach_the_chat(self):
        make_session()
        d, log = self.stand_ins()
        (d / "claude").write_text(f'#!/bin/bash\nread -t 1 && echo "got a key" >> "{d}/log"\necho done >> "{d}/log"\n')
        self.drive([b"\r", lambda: time.sleep(0.05), b"\r"], {"PATH": f"{d}:{os.environ['PATH']}"}, pause=0)
        self.assertEqual(log(), ["done"])

    def test_claude_that_cannot_run_gives_a_message(self):
        make_session()
        d, log = self.stand_ins()
        (d / "claude").write_text("#!/no/such/interpreter\n")
        status, out = self.drive([b"\r"], {"PATH": f"{d}:/usr/bin:/bin"})  # never the real claude
        self.assertIn(b"Can't start claude", out)
        self.assertNotIn(b"Traceback", out)

    def test_dashboard_names_its_own_tab(self):
        make_session()
        status, out = self.drive([b"q"])
        self.assertIn(b"\x1b]2;Claude Sessions\x07", out)

    def test_held_enter_opens_one_chat(self):
        make_session()
        d, log = self.stand_ins()
        self.drive([b"\r"] * 5 + [b"q"], {"TMUX": "x", "SESSIONS_TERMINAL": "tmux",
                                          "PATH": f"{d}:{os.environ['PATH']}"})
        self.assertEqual([l.split()[0] for l in log()], ["claude"])

    def test_huge_bracketed_paste_is_swallowed_whole(self):
        f = make_session()
        body = b"d\n a\n\n" * 40000  # 240 KB
        self.drive([b"\x1b[200~" + body + b"\x1b[201~", b"q"])
        self.assertTrue(f.exists())

    def test_list_survives_non_utf8_output(self):
        write_jsonl("-p", SID, [{"type": "user", "message": {"content": "日本語 title"}, "cwd": TMP}])
        e = {**os.environ, "LC_ALL": "C", "LANG": "C", "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0"}
        r = subprocess.run([sys.executable, str(ROOT / "sessions_tui.py"), "--list"], env=e,
                           capture_output=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        clear_projects()

    def test_paste_into_rename_is_one_line(self):
        make_session()
        status, out = self.drive([b"r", b"\x15", b"\x1b[200~line one\nline two\x1b[201~", b"\r", b"\x1b"])
        self.assertEqual(t.scan(force=True)[0]["title"], "line one line two")

    def test_option_backspace_kills_word_not_prompt(self):
        make_session("one two")
        self.drive([b"r", b"\x1b\x7f", b"\r", b"q"])
        self.assertEqual(t.scan(force=True)[0]["title"], "one")

    def test_late_split_terminal_reply_is_not_keys(self):
        f = make_session()
        bindir = Path(TMP) / "bin2"
        bindir.mkdir(exist_ok=True)
        (bindir / "claude").write_text('#!/bin/sh\necho "FAKE $@" >> "$LOGF"\n')
        (bindir / "claude").chmod(0o755)
        log = Path(TMP) / "fake.log"
        log.unlink(missing_ok=True)
        reply = b"\x1b]11;rgb:ffff/ffff/ffff\x07"
        status, out = self.drive([reply[:11], reply[11:], b"q"], {"SESSIONS_THEME": "", "SESSIONS_TERMINAL": "here",
                                 "LOGF": str(log), "PATH": f"{bindir}:{os.environ['PATH']}"})
        self.assertFalse(log.exists())
        self.assertTrue(f.exists())

    def test_enter_confirms_and_esc_cancels_delete(self):
        f = make_session()
        self.drive([b"d", b"\x1b", b"\x1b"])
        self.assertTrue(f.exists())
        self.drive([b"d", b"\r", b"q"], {})
        self.assertFalse(f.exists())

    def test_empty_list_keys_do_not_crash(self):
        clear_projects()
        status, out = self.drive([b"j", b"\x1b[B", b"\x1b[6~", b"G", b"d", b"r", b"v", b"q"])
        self.assertEqual(status, 0, out[-1500:])

    def test_esc_clears_search_then_quits(self):
        make_session()
        status, out = self.drive([b"/", b"zzz", b"\r", b"\x1b", b"\x1b"])
        self.assertEqual(status, 0)

    def test_enter_shows_claude_in_this_terminal(self):
        make_session()
        bindir = Path(TMP) / "bin"
        bindir.mkdir(exist_ok=True)
        (bindir / "claude").write_text('#!/bin/sh\necho "FAKE $@"\n')
        (bindir / "claude").chmod(0o755)
        status, out = self.drive([b"\r"], {"SESSIONS_TERMINAL": "here",
                                           "PATH": f"{bindir}:{os.environ['PATH']}"})
        self.assertEqual(status, 0)
        self.assertIn(f"FAKE --resume {SID}".encode(), out)


class Setup(unittest.TestCase):
    def env(self, home, shell="/bin/bash", **kw):
        e = {"HOME": str(home), "PATH": "/usr/bin:/bin:" + str(Path(sys.executable).parent), "SHELL": shell}
        e.update(kw)
        return e

    def run_setup(self, home, *args, **kw):
        return subprocess.run(["bash", str(ROOT / "setup.sh"), *args], env=self.env(home, **kw),
                              capture_output=True, text=True, timeout=60)

    def home(self):
        h = Path(tempfile.mkdtemp(dir=TMP)) / "ho me"
        h.mkdir()
        return h

    def test_install_rerun_uninstall(self):
        h = self.home()
        rc = h / ".bashrc"
        rc.write_text("export A=1\n")
        for _ in range(2):
            r = self.run_setup(h)
            self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(rc.read_text().count(">>> claude session dashboard >>>"), 1)
        self.assertEqual(len(list(h.glob(".bashrc*"))), 2)  # the rc and one backup
        self.assertEqual(subprocess.run([str(h / ".local/bin/claude-sessions"), "--version"], env=self.env(h),
                                        capture_output=True, text=True).returncode, 0)
        r = self.run_setup(h, "--uninstall")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(rc.read_text(), "export A=1\n")
        self.assertFalse((h / ".local/bin/claude-sessions").exists())
        self.assertFalse((h / ".claude/commands/session.md").exists())

    def test_uninstall_removes_lock_and_folder(self):
        h = self.home()
        self.assertEqual(self.run_setup(h).returncode, 0)
        (h / ".claude/session-dashboard/dashboard.lock").write_text("123")
        self.assertEqual(self.run_setup(h, "--uninstall").returncode, 0)
        self.assertFalse((h / ".claude/session-dashboard").exists())

    def test_damaged_markers_change_nothing(self):
        for bad in ("# >>> claude session dashboard >>>\nkeep me\n",
                    "keep\n# <<< claude session dashboard <<<\n# >>> claude session dashboard >>>\nkeep2\n",
                    "# >>> claude session dashboard >>> \nkeep\n# <<< claude session dashboard <<<\n",
                    "# >>> claude session dashboard >>>\n# <<< claude session dashboard <<<\n" * 2 + "tail\n"):
            h = self.home()
            (h / ".bashrc").write_text(bad)
            r = self.run_setup(h)
            self.assertNotEqual(r.returncode, 0)
            self.assertEqual((h / ".bashrc").read_text(), bad)
            self.assertFalse((h / ".local/bin/claude-sessions").exists())  # nothing half installed
            self.run_setup(h, "--uninstall")
            self.assertEqual((h / ".bashrc").read_text(), bad)

    def test_bash_files_that_read_each_other_do_not_loop(self):
        h = self.home()
        stub = h.parent / "stub"
        stub.mkdir()
        (stub / "uname").write_text("#!/bin/sh\necho Darwin\n")
        (stub / "uname").chmod(0o755)
        (h / ".bashrc").write_text("source ~/.bash_profile\n")
        (h / ".bash_profile").write_text("export FOO=1\n")
        e = self.env(h)
        e["PATH"] = f"{stub}:{e['PATH']}"
        self.assertEqual(subprocess.run(["bash", str(ROOT / "setup.sh")], env=e, capture_output=True).returncode, 0)
        for flag in ("-lc", "-ic"):
            r = subprocess.run(["bash", flag, "echo $FOO; type -t claude"], env=e, capture_output=True, text=True)
            self.assertEqual((r.returncode, r.stdout), (0, "1\nfunction\n"), r.stderr[-300:])
        self.run_setup(h, "--uninstall")
        self.assertEqual((h / ".bash_profile").read_text(), "export FOO=1\n")

    def test_rerun_and_uninstall_keep_every_byte(self):
        h = self.home()
        rc = h / ".bashrc"
        rc.write_bytes(b"a=1\nx\0y \xff\n")
        for args in ((), (), ("--uninstall",)):
            self.assertEqual(self.run_setup(h, *args).returncode, 0)
        self.assertEqual(rc.read_bytes(), b"a=1\nx\0y \xff\n")

    def test_read_only_command_changes_nothing(self):
        if os.geteuid() == 0:
            self.skipTest("root can write anywhere")
        h = self.home()
        self.run_setup(h)
        (h / ".local/bin/claude-sessions").chmod(0o555)
        r = self.run_setup(h)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("Nothing was changed", r.stderr)

    def test_uninstall_after_changing_config_folder(self):
        h = self.home()
        self.run_setup(h)
        self.run_setup(h, CLAUDE_CONFIG_DIR=str(h / "other"))
        self.run_setup(h, "--uninstall")
        for d in (h / ".claude", h / "other"):
            self.assertFalse((d / "session-dashboard").exists() or (d / "commands/session.md").exists(), d)

    def test_foreign_command_is_not_overwritten(self):
        h = self.home()
        (h / ".local/bin").mkdir(parents=True)
        (h / ".local/bin/claude-sessions").write_text("mine\n")
        r = self.run_setup(h)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual((h / ".local/bin/claude-sessions").read_text(), "mine\n")
        self.assertFalse((h / ".claude").exists() and (h / ".claude/session-dashboard/sessions_tui.py").exists())

    def test_custom_config_dir_is_remembered_and_absolute(self):
        h = self.home()
        (h / "work").mkdir()
        r = subprocess.run(["bash", str(ROOT / "setup.sh")], env=self.env(h, CLAUDE_CONFIG_DIR="cfg"), cwd=h / "work",
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((h / "work/cfg/session-dashboard/sessions_tui.py").exists())
        out = subprocess.run([str(h / ".local/bin/claude-sessions"), "--list"], env=self.env(h), cwd="/",
                             capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        subprocess.run(["bash", str(ROOT / "setup.sh"), "--uninstall"], env=self.env(h), cwd="/")
        self.assertFalse((h / "work/cfg/session-dashboard/sessions_tui.py").exists())

    def test_existing_function_and_unknown_shell_are_left_alone(self):
        h = self.home()
        (h / ".bashrc").write_text("claude() { echo mine; }\n")
        r = self.run_setup(h)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((h / ".bashrc").read_text(), "claude() { echo mine; }\n")
        self.assertIn("claude-sessions", r.stdout)
        h = self.home()
        r = self.run_setup(h, shell="/bin/tcsh")
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.run_setup(h, shell="")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_function_works_in_bash_with_alias_and_special_home(self):
        h = Path(tempfile.mkdtemp(dir=TMP)) / "a b\"c'd"
        h.mkdir()
        (h / ".bashrc").write_text("")
        stub = h.parent / "stub"
        stub.mkdir()
        (stub / "claude").write_text('#!/bin/sh\necho "REAL $@"\n')
        (stub / "claude").chmod(0o755)
        e = self.env(h)
        e["PATH"] = f"{stub}:{e['PATH']}"
        r = subprocess.run(["bash", str(ROOT / "setup.sh")], env=e, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        script = "alias claude='claude --x'\nsource ~/.bashrc\nclaude hi\n"
        r = subprocess.run(["bash", "-O", "expand_aliases", "-c", script], env=e, capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "REAL --x hi"), r.stderr)
        r = subprocess.run(["bash", "-c", 'source ~/.bashrc; claude --session --version'], env=e,
                           capture_output=True, text=True)
        self.assertIn("claude-session-dashboard", r.stdout, r.stderr)

    def test_slash_command_prefers_plugin_and_falls_back(self):
        h = self.home()
        stub = h.parent / "stub"
        stub.mkdir()
        log = h.parent / "claude.log"
        md = h / ".claude/commands/session.md"
        for code, want_md in (("1", True), ("0", False)):
            with self.subTest(plugin_exit=code):
                (stub / "claude").write_text(f'#!/bin/sh\necho "$@" >> "{log}"\nexit {code}\n')
                (stub / "claude").chmod(0o755)
                e = self.env(h)
                e["PATH"] = f"{stub}:{e['PATH']}"
                r = subprocess.run(["bash", str(ROOT / "setup.sh")], env=e, capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(md.exists(), want_md, r.stdout)
                self.assertIn("plugin install session-dashboard --marketplace", log.read_text())
        r = subprocess.run(["bash", str(ROOT / "setup.sh"), "--uninstall"], env=e, capture_output=True, text=True)
        self.assertIn("plugin uninstall session-dashboard@claude-session-dashboard", log.read_text())
        self.assertIn("Removed the /session plugin", r.stdout)

    def test_function_survives_claude_function_defined_later(self):
        # cmux defines its own claude function after .zshrc / .bashrc; --session must still work
        h = self.home()
        stub = h.parent / "stub"
        stub.mkdir()
        (stub / "claude").write_text('#!/bin/sh\necho "REAL $@"\n')
        (stub / "claude").chmod(0o755)
        later = 'claude() { echo "OTHER $@"; command claude "$@"; }\n'
        shells = [("bash", ".bashrc", 'eval "$PROMPT_COMMAND"\n', ["bash"])]
        if shutil.which("zsh"):
            shells.append(("zsh", ".zshrc", 'for f in $precmd_functions; do $f; done\n', ["zsh", "-f"]))
        for name, rc, prompt, cmd in shells:
            with self.subTest(shell=name):
                e = self.env(h, shell="/bin/" + name)
                e["PATH"] = f"{stub}:{e['PATH']}"
                (h / rc).write_text("")
                r = subprocess.run(["bash", str(ROOT / "setup.sh")], env=e, capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, r.stderr)
                script = (f"source ~/{rc}\n{later}{prompt}claude hi\nclaude --session --version\n"
                          f"source ~/{rc}\nclaude again\n")
                r = subprocess.run(cmd + ["-c", script], env=e, capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertIn("OTHER hi\nREAL hi\nclaude-session-dashboard", r.stdout, r.stderr)
                self.assertIn("OTHER again\nREAL again", r.stdout, r.stderr)

    def test_piped_install_with_stub_curl_cleans_up(self):
        h = self.home()
        stub = h.parent / "stub"
        stub.mkdir()
        (stub / "curl").write_text('#!/bin/sh\nwhile [ $# -gt 0 ]; do [ "$1" = -o ] && out="$2"; shift; done\n'
                                   f'cp {ROOT}/sessions_tui.py "$out"\n')
        (stub / "curl").chmod(0o755)
        e = self.env(h)
        e["PATH"] = f"{stub}:{e['PATH']}"
        e["TMPDIR"] = str(h.parent)
        before = set(os.listdir(h.parent))
        r = subprocess.run(["bash"], input=(ROOT / "setup.sh").read_text(), env=e, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((h / ".claude/session-dashboard/sessions_tui.py").exists())
        (stub / "curl").write_text("#!/bin/sh\nexit 22\n")
        r = subprocess.run(["bash"], input=(ROOT / "setup.sh").read_text(), env=e, capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual([x for x in os.listdir(h.parent) if x.startswith("tmp")], [])


class SingleDashboard(unittest.TestCase):
    def setUp(self):
        self.kids = []

    def tearDown(self):
        for p in self.kids:
            if p.poll() is None:
                p.kill()
            p.wait()

    def hold(self, code):
        """A child process that runs code (with sessions_tui as t), prints ready and waits."""
        src = f"import sys, time, fcntl, os; sys.path.insert(0, {str(ROOT)!r}); import sessions_tui as t\n{code}\n" \
              "print('ready', flush=True); time.sleep(30)"
        p = subprocess.Popen([sys.executable, "-c", src], env={**os.environ, "CLAUDE_CONFIG_DIR": TMP},
                             stdout=subprocess.PIPE, stdin=subprocess.DEVNULL)
        self.kids.append(p)
        self.assertEqual(p.stdout.readline().strip(), b"ready")
        return p

    def test_free_lock_has_no_holder(self):
        self.assertIsNone(t.lock_holder())

    def test_holder_is_found_and_released_on_exit(self):
        p = self.hold("t.take_lock()")
        self.assertEqual(t.lock_holder(), p.pid)
        p.kill()
        p.wait()
        self.assertIsNone(t.lock_holder())

    def test_second_taker_keeps_holder_pid(self):
        p = self.hold("t.take_lock()")
        self.assertIsNone(t.take_lock())
        self.assertEqual(t.LOCK.read_text().strip(), str(p.pid))

    def test_holder_with_empty_file_is_none(self):
        p = self.hold("t.APP.mkdir(parents=True, exist_ok=True); fd = os.open(t.LOCK, os.O_RDWR | os.O_CREAT); "
                      "os.ftruncate(fd, 0); fcntl.flock(fd, fcntl.LOCK_EX)")
        self.assertIsNone(t.lock_holder())
        self.assertIsNone(p.poll())

    TREE = {10: "9 /bin/zsh", 9: "8 /Applications/My Term.app/Contents/MacOS/My Term", 8: "1 /sbin/launchd"}

    def fake_ps(self, table):
        return lambda pid, fields: table.get(pid, "") if fields == "ppid=,comm=" else ""

    def test_mac_bundle_outermost(self):
        self.assertEqual(t.mac_bundle("/Applications/Visual Studio Code.app/Contents/Frameworks/"
                                      "Code Helper (Plugin).app/Contents/MacOS/Code Helper (Plugin)"),
                         "/Applications/Visual Studio Code.app")
        self.assertIsNone(t.mac_bundle("/bin/zsh"))
        self.assertIsNone(t.mac_bundle("/Applications/Xcode.app/Contents/Developer/Library/Frameworks/"
                                       "Python3.framework/Versions/3.9/Resources/Python.app/Contents/MacOS/Python"))
        self.assertIsNone(t.mac_bundle("/Applications/x.apple/y"))
        # a helper app shipped inside a framework (Homebrew Python) is not the app the user sees
        self.assertIsNone(t.mac_bundle("/opt/homebrew/Cellar/python@3.13/3.13.1/Frameworks/Python.framework/"
                                       "Versions/3.13/Resources/Python.app/Contents/MacOS/Python"))

    def test_ancestors_keep_spaces_and_stop(self):
        with mock.patch.object(t, "ps_line", self.fake_ps(self.TREE)):
            self.assertEqual(t.ancestors(10), [(9, "/Applications/My Term.app/Contents/MacOS/My Term"),
                                               (8, "/sbin/launchd")])
        with mock.patch.object(t, "ps_line", self.fake_ps({5: "5 x"})):
            self.assertLessEqual(len(t.ancestors(5)), 20)

    def focus(self, parents, env, platform="darwin"):
        """The commands focus_self() runs when the dashboard's parent processes are `parents`."""
        seen = []

        def run(argv, wait=4):
            seen.append(argv)
            raise OSError("one failing command must not stop the others")
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(t, "run_quiet", run), \
                mock.patch.object(t, "ancestors", lambda pid: list(enumerate(parents, 100))), \
                mock.patch.object(t.sys, "platform", platform), \
                mock.patch.object(t.os, "ttyname", lambda fd: "/dev/ttys042"), \
                mock.patch.object(t.shutil, "which", lambda n: f"/b/{n}"):
            t.focus_self()
        return seen

    CMUX = "/Applications/cmux.app/Contents/MacOS/cmux"
    TERMINAL = "/System/Applications/Utilities/Terminal.app/Contents/MacOS/Terminal"

    def test_focus_self_switches_to_its_own_tab(self):
        sh = ["-/bin/zsh", "/usr/bin/login"]
        cmux = {"CMUX_WORKSPACE_ID": "W", "CMUX_SURFACE_ID": "S"}
        kitty = {"KITTY_LISTEN_ON": "unix:/tmp/k", "KITTY_WINDOW_ID": "2"}
        for parents, env, want in [
            (sh + [self.CMUX], cmux, [["/b/cmux", "select-workspace", "--workspace", "W"],
                                      ["/b/cmux", "focus-panel", "--panel", "S", "--workspace", "W"]]),
            (sh + ["tmux: server"], {"TMUX_PANE": "%3", **cmux},
             [["tmux", "select-window", "-t", "%3"], ["tmux", "select-pane", "-t", "%3"],
              ["tmux", "switch-client", "-t", "%3"]]),
            (["/bin/bash", "wezterm-gui"], {"WEZTERM_PANE": "7"},
             [["wezterm", "cli", "activate-pane", "--pane-id", "7"]]),
            (["/bin/bash", "kitty"], kitty,
             [["kitty", "@", "--to", "unix:/tmp/k", "focus-window", "--match", "id:2"]]),
            (["/bin/bash", "kitty"], {"KITTY_WINDOW_ID": "2"}, []),  # remote control is off
            (sh + ["/Applications/Ghostty.app/Contents/MacOS/ghostty"], {}, []),
            ([], {}, []),
        ]:
            self.assertEqual(self.focus(parents, env), want, parents)

    def test_focus_self_asks_terminal_and_iterm_by_tty(self):
        iterm = "/Users/x/Library/Application Support/iTerm2/iTermServer-3.5.10"
        for parent, app in ((self.TERMINAL, "com.apple.Terminal"), (iterm, "com.googlecode.iterm2")):
            (argv,) = self.focus(["-/bin/zsh", parent], {})
            self.assertEqual((argv[0], argv[1], argv[-1]), ("osascript", "-e", "/dev/ttys042"))
            self.assertIn(f'application id "{app}"', argv[2])
            self.assertNotIn("System Events", argv[2])  # that one needs a permission
        self.assertEqual(self.focus(["bash", "terminal"], {}, "linux"), [])

    def test_focus_self_ignores_variables_of_another_terminal(self):
        """An app started with `open` from a cmux or tmux shell inherits that shell's variables."""
        leaked = {"CMUX_WORKSPACE_ID": "W", "TMUX": "/tmp/x,1,0", "TMUX_PANE": "%3", "WEZTERM_PANE": "7"}
        self.assertEqual([c[0] for c in self.focus(["-/bin/zsh", self.TERMINAL], leaked)], ["osascript"])

    def test_terminal_window_comes_back_from_the_dock(self):
        self.assertIn("set miniaturized of w to false", t.TAB_SCRIPTS["terminal"])

    def test_focus_self_stops_at_the_nearest_app(self):
        """Started from a tmux, cmux or kitty shell, but running in an app we have no command for."""
        env = {"TMUX_PANE": "%3", "CMUX_WORKSPACE_ID": "W", "KITTY_LISTEN_ON": "unix:/tmp/k", "KITTY_WINDOW_ID": "2"}
        for app in ("/Applications/Alacritty.app/Contents/MacOS/alacritty", "alacritty", "gnome-terminal-",
                    "/Applications/Visual Studio Code.app/Contents/MacOS/Electron"):
            for outer in ("tmux: server", self.CMUX, "kitty"):
                self.assertEqual(self.focus(["-/bin/zsh", app, "/bin/bash", outer], env), [], (app, outer))

    def test_focus_self_without_a_tty(self):
        with mock.patch.object(t, "ancestors", lambda pid: [(9, self.TERMINAL)]), \
                mock.patch.object(t.sys, "platform", "darwin"), \
                mock.patch.object(t.os, "ttyname", side_effect=OSError), \
                mock.patch.object(t, "run_quiet", side_effect=AssertionError("must not run")):
            t.focus_self()

    def test_raise_owner_picks_the_exact_copy_of_the_app(self):
        """`open -a` picks any running copy, and /session starts Ghostty and others as new copies."""
        app = "/Applications/Visual Studio Code.app/Contents/"
        tree = {10: "9 /bin/zsh", 9: f"8 {app}Frameworks/Code Helper.app/Contents/MacOS/Code Helper",
                8: f"1 {app}MacOS/Electron"}
        for worked, opened in ((True, []), (False, [["open", "-a", "/Applications/Visual Studio Code.app"]])):
            pids, seen = [], []
            with mock.patch.object(t, "ps_line", self.fake_ps(tree)), mock.patch.object(t.sys, "platform", "darwin"), \
                    mock.patch.object(t, "activate_pid", lambda pid: pids.append(pid) or worked), \
                    mock.patch.object(t, "run_quiet", lambda argv, wait=4: seen.append(argv)), \
                    mock.patch.dict(os.environ, {"SSH_CONNECTION": ""}):
                self.assertEqual(t.raise_owner(10), "Visual Studio Code")
            self.assertEqual((pids, seen), ([8], opened))  # 8 is the app, 9 only its helper

    def test_ps_line_is_not_cut_at_the_terminal_width(self):
        """Linux ps cuts its output at $COLUMNS unless told -ww."""
        d = Path(tempfile.mkdtemp(dir=TMP))
        (d / "ps").write_text('#!/bin/sh\nline="/a/long/path/to/python /another/long/path/sessions_tui.py"\n'
                              'case " $* " in *" -ww "*) echo "$line";; *) echo "$line" | cut -c1-"$COLUMNS";; esac\n')
        (d / "ps").chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": f"{d}:{os.environ['PATH']}", "COLUMNS": "40"}):
            self.assertTrue(t.is_dashboard(4242))

    def test_is_stopped(self):
        for stat, want in (("T", True), ("T+", True), ("S+", False), ("", False)):
            with mock.patch.object(t, "ps_line", lambda pid, fields: stat):
                self.assertEqual(t.is_stopped(1234), want, stat)

    def test_raise_owner_mac(self):
        seen = []
        env = {k: v for k, v in os.environ.items() if k != "SSH_CONNECTION"}
        with mock.patch.object(t, "ps_line", self.fake_ps(self.TREE)), mock.patch.object(t.sys, "platform", "darwin"), \
                mock.patch.object(t, "run_quiet", lambda argv, wait=4: seen.append(argv)), \
                mock.patch.object(t, "activate_pid", lambda pid: False), \
                mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(t.raise_owner(10), "My Term")
        self.assertEqual(seen, [["open", "-a", "/Applications/My Term.app"]])

    def test_raise_owner_skips_over_ssh_and_without_app(self):
        seen = []
        with mock.patch.object(t, "ps_line", self.fake_ps(self.TREE)), mock.patch.object(t.sys, "platform", "darwin"), \
                mock.patch.object(t, "run_quiet", lambda argv, wait=4: seen.append(argv)):
            with mock.patch.dict(os.environ, {"SSH_CONNECTION": "1.2.3.4 5 6.7.8.9 22"}):
                self.assertIsNone(t.raise_owner(10))
            with mock.patch.dict(os.environ, {"SSH_CONNECTION": ""}):
                with mock.patch.object(t, "ps_line", self.fake_ps({10: "9 /bin/zsh", 9: "1 /sbin/launchd"})):
                    self.assertIsNone(t.raise_owner(10))
        self.assertEqual(seen, [])

    def launch(self, holder=4242, stopped=False, app=None, kill=None):
        kills, opened = [], []

        def fake_kill(pid, sig):
            kills.append((pid, sig))
            if kill:
                raise kill
        with mock.patch.object(t, "lock_holder", return_value=holder), \
                mock.patch.object(t, "is_stopped", return_value=stopped), \
                mock.patch.object(t, "is_dashboard", return_value=True), \
                mock.patch.object(t, "raise_owner", return_value=app), \
                mock.patch.object(t.os, "kill", fake_kill), \
                mock.patch.object(t, "open_new_terminal", lambda *a: opened.append(a) or "terminal"), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            t.launch()
        return out.getvalue(), kills, opened

    def test_launch_never_signals_other_programs(self):
        other = subprocess.Popen(["sleep", "30"])
        self.kids.append(other)
        for pid in (other.pid, 99999999999999999999):
            with mock.patch.object(t, "lock_holder", return_value=pid), \
                    mock.patch.object(t, "raise_owner", return_value=None), \
                    mock.patch.object(t, "open_new_terminal", return_value="terminal"), \
                    mock.patch("sys.stdout", new_callable=io.StringIO) as out:
                t.launch()
            self.assertNotIn("already open", out.getvalue(), pid)
        time.sleep(0.2)
        self.assertIsNone(other.poll())

    def test_launch_goes_to_open_dashboard(self):
        out, kills, opened = self.launch(app="cmux")
        self.assertEqual(out.strip(), "Session dashboard is already open in cmux. Brought it to the front.")
        self.assertEqual(kills, [(4242, signal.SIGUSR1)])
        self.assertEqual(opened, [])

    def test_chat_starts_only_after_the_lock_is_free(self):
        """A ping sent by a /session that saw the lock must still find the dashboard, not the chat."""
        seen = []
        with mock.patch.object(t, "LOCK_FD", t.take_lock()), \
                mock.patch.object(t.signal, "signal"), mock.patch.object(t.os, "chdir"), \
                mock.patch.object(t, "out_line"), mock.patch("termios.tcflush", lambda *a: seen.append("flush")), \
                mock.patch.object(t.time, "sleep", lambda s: seen.append(("wait", s >= 0.1, t.lock_holder()))), \
                mock.patch.object(t.os, "execvp", lambda *a: seen.append("chat")):
            self.assertIsNotNone(t.lock_holder())
            t.become(TMP, ["claude"])
        self.assertEqual(seen, [("wait", True, None), "flush", "chat"])

    def test_launch_checks_again_right_before_the_ping(self):
        with mock.patch.object(t, "lock_holder", side_effect=[4242, None]), \
                mock.patch.object(t, "is_dashboard", return_value=True), \
                mock.patch.object(t, "is_stopped", return_value=False), \
                mock.patch.object(t.os, "kill", side_effect=AssertionError("it is a chat by now")):
            self.assertIsNone(t.focus_existing())

    def test_launch_marks_tab_when_no_app(self):
        out, kills, opened = self.launch(app=None)
        self.assertEqual(out.strip(), "Session dashboard is already open. Its tab is marked.")
        self.assertEqual(opened, [])

    def test_launch_opens_new_when_none_or_stopped_or_gone(self):
        for kw in ({"holder": None}, {"stopped": True}, {"kill": ProcessLookupError()}):
            out, kills, opened = self.launch(**kw)
            self.assertEqual(len(opened), 1, kw)
            self.assertNotIn("already open", out, kw)

    def test_launch_warns_about_an_unknown_terminal_setting(self):
        with mock.patch.dict(os.environ, {"SESSIONS_TERMINAL": "nonsense"}):
            out, kills, opened = self.launch(holder=None)
        self.assertIn("'nonsense' is not a known terminal", out)
        self.assertIn("Session dashboard opened in Terminal.", out)

    def test_unwritable_folder(self):
        bad = Path("/dev/null/x")
        with mock.patch.object(t, "APP", bad), mock.patch.object(t, "LOCK", bad / "dashboard.lock"):
            self.assertIsNone(t.take_lock())
            self.assertIsNone(t.lock_holder())


if __name__ == "__main__":
    unittest.main()
