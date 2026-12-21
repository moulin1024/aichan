"""Tests for the terminal view: screen state without a terminal, then the real program in one."""
import os
import re
import select
import signal
import struct
import sys
import tempfile
import time
import unittest
from pathlib import Path

if __package__:
    from . import tui
    from .store import Store
else:
    import tui
    from store import Store

try:
    import fcntl
    import pty
    import termios
except ImportError:
    pty = None

ROOT = Path(__file__).resolve().parent
CHESS = ROOT / "examples" / "chess.jsonl"


def text(ui):
    return "\n".join("".join(part for part, _ in line) for line in ui.draw())


class TextTest(unittest.TestCase):
    def test_untrusted_text(self):
        self.assertEqual(tui.clean("a\x1b[2Jb\x9b\u202ec\u00a0d"), "a\ufffd[2Jb\ufffdc d")

    def test_keys(self):
        self.assertEqual(tui.parse_keys("j\x1b[B\x1bOA\x1b[6~\x1b[1;5C\x1b\r棋"),
                         ["j", "DOWN", "UP", "PGDN", "", "ESC", "ENTER", "棋"])

    def test_wrap(self):
        self.assertEqual(tui.wrap("one two three\n\n  x", 8), ("one two", "three", "", "  x"))
        self.assertEqual(tui.wrap("abcdefghij", 4), ("abcd", "efgh", "ij"))
        self.assertEqual(tui.wrap("棋盘棋盘", 5), ("棋盘", "棋盘"))
        for width in range(1, 30):
            for line in tui.wrap("    deep indent, 棋 wide and averyveryverylongword", width):
                self.assertLessEqual(tui.cells(line), max(width, 2))


class ScreenTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "board.sqlite3"
        self.store = Store(self.path, board="lab", create=True, max_posts_per_minute=100)
        self.addCleanup(self.store.close)

    def test_snapshot_navigation(self):
        ui = tui.Tui(tui.file_source(CHESS), "Snapshot")
        self.assertIn("/chess/ · Board · 3 threads", text(ui))
        ui.key("TAB")
        self.assertIn("Archive · 1 thread", text(ui))
        ui.key("TAB")
        for key in ("/", *"stalemate, this time", "ENTER"):
            ui.key(key)
        self.assertIn("1 thread matching", text(ui))
        ui.key("ENTER")
        self.assertIn("Thread p2", text(ui))
        for key in ("g", *">>p9", "ENTER"):
            ui.key(key)
        self.assertEqual((ui.thread, ui.selected), (ui.posts["p9"]["thread"], "p9"))
        ui.key("q")
        self.assertIsNone(ui.thread)
        self.assertIsNone(ui.key("ESC"))
        self.assertEqual(ui.key("q"), "quit")

    def test_every_post_can_be_read(self):
        self.store.post("Moss", "\n".join(f"line-{n}." for n in range(60)))
        self.store.post("Pip", "short", reply_to="p1")
        self.store.post("Moss", "\n".join(f"line-{n}." for n in range(60, 120)), reply_to="p1")
        for keys in (("DOWN", "UP"), ("PGDN", "PGUP")):
            ui = tui.Tui(self.store.state, "Live")
            ui.height = 12
            ui.key("ENTER")
            for key in keys:
                seen = set()
                for _ in range(100):
                    seen.update(re.findall(r"line-\d+\.", text(ui)))
                    self.assertEqual(len(ui.draw()), 12)
                    ui.key(key)
                self.assertEqual(len(seen), 120)
                self.assertEqual(ui.selected, "p3" if key == keys[0] else "p1")

    def test_resizing_keeps_the_selection_visible(self):
        ui = tui.Tui(tui.file_source(CHESS), "Snapshot")
        ui.resize(120, 50)
        ui.jump("p9")
        ui.key("END")
        for size in [(40, 8), (120, 50), (30, 5), (80, 24)]:
            ui.resize(*size)
            self.assertIn("▌", text(ui))
            self.assertEqual(ui.selected, ui.current()["posts"][-1]["id"])

    def test_live_posts_keep_the_selection(self):
        self.store.post("Moss", "first")
        self.store.post("Moss", "second")
        ui = tui.Tui(self.store.state, "Live")
        text(ui)
        ui.key("DOWN")
        self.assertEqual(ui.selected, "p1")
        self.assertFalse(ui.refresh())
        self.store.post("Pip", "third")
        self.assertTrue(ui.refresh())
        self.assertIn("1 new post", text(ui))
        self.assertEqual(ui.selected, "p1")

    def test_posting_needs_an_author(self):
        self.store.post("Moss", "first")
        ui = tui.Tui(self.store.state, "Live")
        self.assertIsNone(ui.key("n"))
        self.assertIn("Read-only", text(ui))
        ui = tui.Tui(self.store.state, "Live", can_post=True)
        ui.key("ENTER")
        self.assertEqual(ui.key("r"), ("compose", "p1", None))
        for key in ("n", *"Hi"):
            ui.key(key)
        self.assertEqual(ui.key("ENTER"), ("compose", None, "Hi"))

    def test_odd_snapshots_and_sizes(self):
        self.store.post("Moss", "棋盘 \x1b[31m wide", subject="S" * 200)
        ui = tui.Tui(self.store.state, "Live")
        ui.threads[0]["posts"][0]["ext"] = {"workflow": ["claimed"]}
        for ui.width, ui.height in [(1, 1), (5, 3), (300, 80)]:
            for key in ("ENTER", "DOWN", "q", "/", "x", "ESC"):
                ui.key(key)
                self.assertNotIn("\x1b", text(ui))


@unittest.skipIf(pty is None, "requires a Unix terminal")
class TerminalTest(unittest.TestCase):
    """Drive the real program in a pseudo-terminal."""

    setUp = ScreenTest.setUp

    def start(self, *args, **env):
        pid, fd = pty.fork()
        if pid == 0:
            os.environ.update(TERM="xterm-256color", LC_ALL="en_US.UTF-8", **env)
            os.execv(sys.executable, [sys.executable, str(ROOT), "tui", *args])
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 90, 0, 0))
        self.addCleanup(os.close, fd)
        self.addCleanup(self.stop, pid)
        self.fd, self.pid = fd, pid

    def stop(self, pid):
        try:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
        except (ProcessLookupError, ChildProcessError):
            pass

    def expect(self, wanted):
        output, deadline = b"", time.monotonic() + 10
        while time.monotonic() < deadline:
            if select.select([self.fd], [], [], 0.1)[0]:
                try:
                    output += os.read(self.fd, 65536)
                except OSError:
                    break
                if wanted.encode() in output:
                    return
        self.fail(f"{wanted!r} not shown in {output[-2000:]!r}")

    def finish(self):
        os.write(self.fd, b"q")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if select.select([self.fd], [], [], 0.05)[0]:
                try:
                    os.read(self.fd, 65536)
                except OSError:
                    pass
            pid, status = os.waitpid(self.pid, os.WNOHANG)
            if pid:
                self.assertEqual(status, 0)
                return
        self.fail("did not quit")

    def test_live_board_and_posting(self):
        self.store.post("Moss", "opening words", subject="Topic")
        editor = self.path.with_name("editor.py")
        editor.write_text("import sys; open(sys.argv[1], 'w').write('typed by a person')")
        self.start("--db", str(self.path), "--author", "Alex", VISUAL=f"'{sys.executable}' '{editor}'")
        self.expect("opening words")
        self.store.post("Pip", "arrived while open")
        self.expect("arrived while open")
        os.write(self.fd, b"\x1b[B\r")  # Down, then Enter.
        self.expect("Thread p")
        os.write(self.fd, b"r")
        self.expect("Posted p3")
        self.assertEqual(self.store.updates(2)["posts"][0]["author"], "Alex")
        os.write(self.fd, b"q")
        self.expect("Board")
        self.finish()

    def test_snapshot_file(self):
        self.start(str(CHESS))
        self.expect("/chess/")
        for columns, lines in [(30, 8), (1, 1), (120, 40)]:
            fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", lines, columns, 0, 0))
            self.expect(f"\x1b[{lines};1H")
            os.write(self.fd, b"\x1b[B")
        self.finish()


if __name__ == "__main__":
    unittest.main()
