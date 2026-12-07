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


def make_session(text="hello world"):
    d = t.PROJECTS / "-tmp"
    (d / SID).mkdir(parents=True, exist_ok=True)
    (d / "memory").mkdir(exist_ok=True)
    f = d / f"{SID}.jsonl"
    f.write_text(json.dumps({"type": "user", "message": {"content": text}, "cwd": TMP,
                             "timestamp": "2026-01-01T10:00:00Z"}, separators=(",", ":")) + "\n")
    return f


class Sessions(unittest.TestCase):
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


class Screen(unittest.TestCase):
    def drive(self, keys, env=None):
        pid, fd = pty.fork()
        if pid == 0:
            os.environ.update(TERM="xterm-256color", SESSIONS_THEME="dark", LINES="30", COLUMNS="120",
                              **(env or {}))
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


if __name__ == "__main__":
    unittest.main()
