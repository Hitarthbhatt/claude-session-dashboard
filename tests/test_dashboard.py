"""Run with: python3 -m unittest discover tests   (never touches your real sessions)"""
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
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import sessions_tui as t  # noqa: E402

SID = "11111111-2222-3333-4444-555555555555"


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)


def make_session(text="hello world", sid=SID, project="-tmp", raw=None, age=3600):
    d = t.PROJECTS / project
    (d / sid).mkdir(parents=True, exist_ok=True)
    (d / "memory").mkdir(exist_ok=True)
    f = d / f"{sid}.jsonl"
    if raw is None:
        raw = json.dumps({"type": "user", "message": {"content": text}, "cwd": TMP,
                          "timestamp": "2026-01-01T10:00:00Z"}, separators=(",", ":")) + "\n"
    f.write_text(raw)
    if age:
        old = time.time() - age
        os.utime(f, (old, old))
    return f


def uid(n):
    return f"{n:08d}-2222-3333-4444-555555555555"


def wipe():
    shutil.rmtree(t.PROJECTS, ignore_errors=True)
    shutil.rmtree(t.APP, ignore_errors=True)


class Clean(unittest.TestCase):
    def setUp(self):
        wipe()


class Sessions(Clean):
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
            self.assertEqual(t.open_new_terminal("x", TMP, "t"), "terminal")
        self.assertEqual(tried, ["cmux", "terminal"])

    def test_no_cmux_binary(self):
        with mock.patch.dict(os.environ, {"CMUX_WORKSPACE_ID": "x", "CMUX_BUNDLED_CLI_PATH": "/nope"}), \
                mock.patch.object(t.shutil, "which", return_value=None):
            self.assertNotIn("cmux", t.available_terminals())

    def test_launcher_runs_in_folder_and_removes_itself(self):
        d = Path(TMP) / "it's a dir"
        d.mkdir()
        with mock.patch.dict(os.environ, {"SHELL": "/bin/bash"}):
            script = t.write_launcher("pwd > out.txt; exit", str(d))
        subprocess.run([script], stdin=subprocess.DEVNULL, capture_output=True, timeout=20)
        self.assertEqual(os.path.realpath((d / "out.txt").read_text().strip()), os.path.realpath(d))
        self.assertFalse(os.path.exists(script))


class Screen(Clean):
    def drive(self, keys, env=None):
        stub = Path(TMP) / "stubbin"  # the real claude must never be started by a test
        stub.mkdir(exist_ok=True)
        (stub / "claude").write_text('#!/bin/sh\necho "FAKE $@"\n')
        (stub / "claude").chmod(0o755)
        env = dict(env or {})
        env.setdefault("PATH", f"{stub}:{os.environ['PATH']}")
        pid, fd = pty.fork()
        if pid == 0:
            os.environ.update(TERM="xterm-256color", SESSIONS_THEME="dark", LINES="30", COLUMNS="120",
                              HOME=TMP, **env)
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
                if isinstance(k, tuple):  # (bytes, seconds between bytes): slow paste
                    for i in range(len(k[0])):
                        os.write(fd, k[0][i:i + 1])
                        pump(k[1])
                else:
                    os.write(fd, k)
            except OSError:
                break
            pump(0.4)
        for _ in range(50):
            done, status = os.waitpid(pid, os.WNOHANG)
            if done:
                return status, out
            pump(0.1)
        os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)
        self.fail("dashboard did not exit")

    def test_rename_with_arrow_keys(self):
        make_session()
        left = [b"\x1bOD"] * 11
        status, out = self.drive([b"r"] + left + [b"\x1b[3~", b"J", b"\r", b"\x1b"])
        self.assertEqual(status, 0, out[-2000:])
        self.assertEqual(t.scan()[0]["title"], "Jello world")

    def test_enter_without_any_terminal_resumes_here(self):
        make_session()
        bindir = Path(TMP) / "bin"
        bindir.mkdir(exist_ok=True)
        (bindir / "claude").write_text('#!/bin/sh\necho "FAKE $@"\n')
        (bindir / "claude").chmod(0o755)
        status, out = self.drive([b"\r"], {"SESSIONS_TERMINAL": "here",
                                           "PATH": f"{bindir}:{os.environ['PATH']}"})
        self.assertEqual(status, 0)
        self.assertIn(f"FAKE --resume {SID}".encode(), out)


LIVE_SAFE = {"SESSIONS_TERMINAL": "here"}


class DataSafety(Clean):
    def test_slow_pasted_text_never_deletes(self):
        for n in range(3):
            make_session(f"p{n}", uid(n))
        for gap in (0.02, 0.05, 0.2):
            Screen.drive(self, [(b"add tests\n", gap), b"q"])
            self.assertEqual(len(t.scan()), 3, gap)

    def test_other_key_cancels_confirm(self):
        make_session("x")
        Screen.drive(self, [b"d", b"y", b"\r", b"q"])
        self.assertEqual(len(t.scan()), 1)

    def test_out_of_range_dates_do_not_crash(self):
        make_session(raw=json.dumps({"type": "user", "message": {"content": "hi"}, "cwd": TMP,
                                     "timestamp": "0001-01-01T00:00:00Z"}) + "\n")
        status, out = Screen.drive(self, [b"q"])
        self.assertEqual(status, 0, out[-1500:])

    def test_bad_types_inside_cache_entry(self):
        make_session("ok")
        t.scan()
        c = json.loads(t.CACHE.read_text())
        for e in c["files"].values():
            e["info"]["first"] = 5
            e["shown"]["first"] = 5
        t.CACHE.write_text(json.dumps(c))
        self.assertEqual(t.scan()[0]["title"], "ok")

    def test_pasted_text_never_deletes(self):
        for n in range(3):
            make_session(f"p{n}", uid(n))
        for keys in ([b"\x1b[200~add tests\n\x1b[201~", b"q"],   # bracketed paste
                     [b"add tests\n", b"q"],                     # no bracketed paste support
                     [b"a", b"d\r\r\r", b"q"]):                  # confirm answered too fast
            status, out = Screen.drive(self, keys)
            self.assertEqual(len(t.scan()), 3, keys)

    def test_paste_into_rename_is_one_line(self):
        make_session("first")
        status, out = Screen.drive(self, [b"r", b"\x1b[200~one\ntwo\n\x1b[201~", b"\r", b"q"])
        self.assertEqual(t.scan()[0]["title"], "firstone two")

    def test_real_conversations_are_not_empty(self):
        lines = {
            uid(1): json.dumps({"type": "user", "message": {"content": "<command-name>/x</command-name>"}}) + "\n",
            uid(2): json.dumps({"type": "user", "message": {"content": [{"type": "image"}]}}) + "\n",
            uid(3): json.dumps({"type": "user", "message": {"content": "hi"}}),  # no newline at the end
            uid(4): json.dumps({"type": "user", "message": {"content": [
                {"type": "tool_result", "content": "x"}, {"type": "text", "text": "hello"}]}}) + "\n",
            uid(5): '{"type": "assistant", "message": {"content": "a"}}\n',
            uid(6): "not json at all\n",
        }
        for sid, raw in lines.items():
            make_session(raw=raw, sid=sid)
        make_session(raw='{"type":"summary"}\n', sid=uid(7))
        by_id = {s["id"]: s for s in t.scan()}
        for n in range(1, 7):
            self.assertFalse(t.is_empty(by_id[uid(n)]), n)
        self.assertTrue(t.is_empty(by_id[uid(7)]))

    def test_delete_acts_on_visible_marks_only(self):
        make_session("alpha keep", uid(1))
        make_session("beta delete", uid(2))
        # a (mark all), search "beta" (hides alpha), Enter, then d + Enter + wait
        status, out = Screen.drive(self, [b"a", b"/", b"beta", b"\r", b"d", b"\r", b"q"], LIVE_SAFE)
        left = {s["id"] for s in t.scan()}
        self.assertEqual(left, {uid(1)})

    def test_hidden_marks_are_never_deleted_by_d(self):
        make_session("alpha", uid(1))
        make_session("beta", uid(2))
        Screen.drive(self, [b"a", b"/", b"zzz", b"\r", b"d", b"\r", b"q"], LIVE_SAFE)
        self.assertEqual(len(t.scan()), 2)

    def test_same_id_in_two_projects(self):
        a = make_session("one", SID, "-a")
        b = make_session("two", SID, "-b")
        s = t.scan()
        self.assertEqual(len(s), 2)
        Screen.drive(self, [b"j", b" ", b"d", b"\r", b"q"])
        self.assertEqual(sum(f.exists() for f in (a, b)), 1)

    def test_empty_list_keys_do_not_crash(self):
        status, out = Screen.drive(self, [b"j", b"\x1b[B", b"\x1b[6~", b"G", b"d", b"r", b"v", b"?", b"x", b"q"])
        self.assertEqual(status, 0, out[-1500:])

    def test_odd_lines_do_not_stop_the_scan(self):
        raw = "\n".join([
            "[1,2]", "42", "null", '"str"', '{"type":"user","message":"text"}',
            '{"type":"user","message":["a"],"cwd":5,"gitBranch":7,"timestamp":null}',
            '{"type":"user","message":{"content":[{"type":"text","text":null}]}}',
            '{"type":"custom-title","customTitle":5}', '{"type": "user", "message": {"content": "real"}, "cwd": "/x"}',
            "\xff\xfe broken", ""])
        make_session(raw=raw)
        s = t.scan()
        self.assertEqual((s[0]["prompts"], s[0]["title"], s[0]["cwd"]), (1, "real", "/x"))

    def test_bad_files_are_skipped(self):
        make_session("ok")
        bad = t.PROJECTS / "-tmp" / uid(9)
        bad.with_suffix(".jsonl").mkdir()                       # a folder named *.jsonl
        (t.PROJECTS / "-tmp" / "notauuid.jsonl").write_text("{}")  # non-UUID name
        os.symlink("loop.jsonl", t.PROJECTS / "-tmp" / f"{uid(8)}.jsonl")  # dangling link
        self.assertEqual([s["title"] for s in t.scan()], ["ok"])

    def test_wrong_shaped_cache_and_state(self):
        make_session("ok")
        t.APP.mkdir(parents=True, exist_ok=True)
        for raw in ('[]', '{"v": 4, "files": []}', '{"v": 4, "files": {"x": 1}}', '{"pinned": 5}', 'null'):
            t.CACHE.write_text(raw)
            t.STATE.write_text(raw)
            self.assertEqual(len(t.scan()), 1)
            self.assertEqual(t.load_state(), {"pinned": []})

    def test_cache_is_private(self):
        make_session("ok")
        t.scan()
        self.assertEqual(os.stat(t.CACHE).st_mode & 0o777, 0o600)

    def test_replaced_larger_file_is_reread(self):
        f = make_session("old title here")
        self.assertEqual(t.scan()[0]["title"], "old title here")
        make_session(raw=json.dumps({"type": "user", "message": {"content": "brand new"}, "cwd": TMP}) + "\n" * 3
                     + json.dumps({"type": "user", "message": {"content": "second"}}) + "\n")
        self.assertEqual(t.scan()[0]["title"], "brand new")

    def test_rename_does_not_split_half_written_line(self):
        f = make_session(age=0)
        with open(f, "a") as fh:
            fh.write('{"type":"user","mess')
        s = t.scan()[0]
        with self.assertRaises(RuntimeError):
            t.rename_session(s, "x")
        self.assertTrue(f.read_text().endswith('"mess'))

    def test_rename_keeps_modified_time_and_missing_file_errors(self):
        f = make_session()
        before = os.stat(f).st_mtime
        t.rename_session(t.scan()[0], "named")
        self.assertEqual(os.stat(f).st_mtime, before)
        f.unlink()
        with self.assertRaises(OSError):
            t.rename_session({"path": str(f), "id": SID}, "x")

    def test_transcript_with_odd_fields_and_escapes(self):
        raw = "\n".join([
            '{"type":"user","timestamp":null,"message":{"content":"hi \\u001b[31mred \\ud800"}}',
            '{"type":"assistant","message":"just a string"}',
            '{"type":"assistant","message":{"content":[{"type":"text","text":null},"x",{"type":"tool_use","name":null}]}}',
            ""])
        f = make_session(raw=raw)
        out = t.transcript(f)
        self.assertNotIn("\x1b", out)
        out.encode("utf-8")  # no lone surrogates

    def test_export_never_overwrites(self):
        make_session("same title")
        status, out = Screen.drive(self, [b"x", b"x", b"q"])
        files = [p for p in Path(TMP).glob("claude-session-*.md")]
        self.assertEqual(len(files), 2)

    def test_list_is_clean_and_survives_closed_pipe(self):
        make_session("evil \x1b]0;pwned\x07 title")
        out = subprocess.run([sys.executable, str(ROOT / "sessions_tui.py"), "--list"], capture_output=True,
                             text=True, env=dict(os.environ, HOME=TMP)).stdout
        self.assertNotIn("\x1b", out)
        self.assertNotIn("\x07", out)

    def test_short_path_only_matches_whole_folders(self):
        with mock.patch.object(t, "HOME", Path("/Users/name")):
            self.assertEqual(t.short_path("/Users/name2/x"), "/Users/name2/x")
            self.assertEqual(t.short_path("/Users/name/x"), "~/x")
            self.assertEqual(t.short_path("/Users/name"), "~")


class OpenSafety(Clean):
    def test_launcher_for_other_shells(self):
        for shell in ("/bin/sh", "/usr/bin/tcsh", "/nonexistent/fish", ""):
            d = Path(TMP) / "w"
            d.mkdir(exist_ok=True)
            with mock.patch.dict(os.environ, {"SHELL": shell}):
                script = t.write_launcher("pwd > out2.txt", str(d))
            body = Path(script).read_text()
            subprocess.run(["/bin/sh", "-n", script], check=True)
            os.unlink(script)
            self.assertIn("cd ", body)

    def test_config_dir_is_passed_to_new_terminals(self):
        self.assertIn(f"CLAUDE_CONFIG_DIR={t.CLAUDE_DIR}", t.resume_cmd(["claude", "--resume", SID]))

    def test_tmux_names_cannot_expand_formats(self):
        self.assertEqual(t.tmux_text("a#(touch x)"), "a##(touch x)")

    def test_cmux_timeout_falls_through(self):
        def slow(*a, **k):
            raise t.subprocess.TimeoutExpired("cmux", 4)
        with mock.patch.object(t, "available_terminals", return_value=["cmux"]), \
                mock.patch.object(t.subprocess, "run", slow):
            self.assertIsNone(t.open_new_terminal("x", TMP, "t"))


class Setup(unittest.TestCase):
    def run_setup(self, home, *args, shell="/bin/bash", extra=None):
        env = dict(os.environ, HOME=str(home), SHELL=shell, CLAUDE_CONFIG_DIR=str(home / ".claude"))
        env.update(extra or {})
        return subprocess.run(["bash", str(ROOT / "setup.sh"), *args], env=env, capture_output=True, text=True)

    def test_broken_markers_change_nothing(self):
        for text in (f"keep1\n{'# >>> claude session dashboard >>>'}\nkeep2\n{'# <<< claude session dashboard <<< '}\nkeep3\n",
                     "keep\n# <<< claude session dashboard <<<\nmid\n# >>> claude session dashboard >>>\n"):
            home = Path(tempfile.mkdtemp(dir=TMP))
            rc = home / ".bashrc"
            rc.write_text(text)
            for args in ((), ("--uninstall",)):
                r = self.run_setup(home, *args)
                self.assertEqual(rc.read_text(), text, r.stdout + r.stderr)
            self.assertFalse((home / ".local/bin/claude-sessions").exists())

    def test_install_rerun_uninstall(self):
        home = Path(tempfile.mkdtemp(dir=TMP))
        (home / ".profile").write_text("echo profile\n")
        for _ in range(2):
            r = self.run_setup(home)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse((home / ".bash_profile").exists())
        self.assertIn("bashrc", (home / ".profile").read_text())
        self.assertEqual((home / ".bashrc").read_text().count("# >>> claude session dashboard >>>"), 1)
        self.assertEqual(len(list(home.glob(".profile.*"))), 1)  # one backup, not one per run
        r = self.run_setup(home, "--uninstall")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual((home / ".profile").read_text(), "echo profile\n")
        self.assertFalse((home / ".bashrc").exists())  # we created it, so it is removed again
        self.assertFalse((home / ".local/bin/claude-sessions").exists())

    def test_alias_and_function_survive(self):
        home = Path(tempfile.mkdtemp(dir=TMP))
        bindir = home / "stub"
        bindir.mkdir()
        (bindir / "claude").write_text('#!/bin/sh\necho "REAL $@"\n')
        (bindir / "claude").chmod(0o755)
        (home / "a.sh").write_text("alias claude='claude --extra'\n")
        (home / ".bashrc").write_text(". ~/a.sh\n")
        extra = {"PATH": f"{bindir}:{os.environ['PATH']}"}
        self.assertEqual(self.run_setup(home, extra=extra).returncode, 0)
        r = subprocess.run(["bash", "-ic", "claude hello"], env=dict(os.environ, HOME=str(home), **extra),
                           capture_output=True, text=True)
        self.assertIn("REAL --extra hello", r.stdout, r.stderr)
        (home / ".bashrc").write_text("claude() { echo MINE; }\n")
        r = self.run_setup(home, extra=extra)
        self.assertEqual((home / ".bashrc").read_text(), "claude() { echo MINE; }\n")
        self.assertIn("claude function", r.stdout)

    def test_no_temp_files_and_comment_mentions_are_fine(self):
        home = Path(tempfile.mkdtemp(dir=TMP))
        tmpd = Path(tempfile.mkdtemp(dir=TMP))
        (home / ".bashrc").write_text('# see "# >>> claude session dashboard >>>" docs\n')
        for args in ((), ("--uninstall",)):
            r = self.run_setup(home, *args, extra={"TMPDIR": str(tmpd)})
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(list(tmpd.iterdir()), [])
        self.assertEqual((home / ".bashrc").read_text(), '# see "# >>> claude session dashboard >>>" docs\n')

    def test_uninstall_leaves_nothing_behind(self):
        home = Path(tempfile.mkdtemp(dir=TMP))
        self.assertEqual(self.run_setup(home, extra={"CLAUDE_CONFIG_DIR": ""}).returncode, 0)
        self.assertEqual(self.run_setup(home, "--uninstall", extra={"CLAUDE_CONFIG_DIR": ""}).returncode, 0)
        self.assertEqual(sorted(p.name for p in home.iterdir()), [])

    def test_custom_config_dir_is_remembered(self):
        home = Path(tempfile.mkdtemp(dir=TMP))
        self.assertEqual(self.run_setup(home, extra={"CLAUDE_CONFIG_DIR": str(home / "cfg dir")}).returncode, 0)
        self.assertIn(str(home / "cfg dir"), (home / ".local/bin/claude-sessions").read_text())
        self.assertTrue((home / "cfg dir/session-dashboard/sessions_tui.py").exists())


if __name__ == "__main__":
    unittest.main()
