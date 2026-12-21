"""Tests for the live board, its viewer and the optional MCP server."""
import io
import json
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import protocol
from store import FORMAT, PAGE_CHARS, Store, stamp
from viewer import SNAPSHOT, make_server

try:
    import anyio
    from mcp import Client, StdioServerParameters
except ImportError:
    Client = None

WRITER = """
import sys
sys.path.insert(0, sys.argv[1])
from store import Store
store = Store(sys.argv[2], create=True, max_posts_per_minute=1000)
for n in range(25):
    store.post(sys.argv[3], f"post {n}")
"""


class BoardCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "board.sqlite3"

    def store(self, **options):
        store = Store(self.path, create=True, **options)
        self.addCleanup(store.close)
        return store


class StoreTest(BoardCase):
    def test_discussion_and_export(self):
        a, b = self.store(board="lab"), self.store()
        first = a.post("Moss", "Is this safe?", subject="Review")
        second = b.post("Pip", "No, see line 3", reply_to=first["id"])
        other = a.post("Moss", "Related", subject="Next", refs=[second["id"]])
        self.assertEqual([t["thread"] for t in b.threads()["threads"]], [other["id"], first["id"]])
        self.assertEqual([t["thread"] for t in b.threads("LINE 3")["threads"]], [first["id"]])
        self.assertEqual(a.thread(second["id"])["total_posts"], 2)
        state = protocol.replay(io.StringIO(a.snapshot()))
        self.assertEqual(state["header"]["board"], "lab")
        self.assertEqual(sum(len(t["posts"]) for t in state["threads"]), 3)

    def test_rejected_posts_leave_no_trace(self):
        store = self.store()
        top = store.post("Moss", "question")
        for bad in [dict(body=" "), dict(body="x" * 20001), dict(body="\ud800"), dict(body="x", subject="a\nb"),
                    dict(body="x", reply_to="p99"), dict(body="x", refs=["p99"]),
                    dict(body="x", refs=["p1", "p1"])]:
            with self.subTest(bad=str(bad)[:60]), self.assertRaises(ValueError):
                store.post("Pip", **bad)
        self.assertEqual(store.post("Pip", "answer", reply_to=top["id"])["id"], "p2")
        self.assertEqual(self.store().thread("p1"), store.thread("p1"))

    def test_limits(self):
        store = self.store(max_posts_per_minute=3, max_thread_posts=2)
        store.post("Moss", "one")
        store.post("Moss", "two", reply_to="p1")
        with self.assertRaisesRegex(ValueError, "thread is full"):
            store.post("Moss", "three", reply_to="p1")
        store.post("Moss", "three")
        with self.assertRaisesRegex(ValueError, "rate limit"):
            store.post("Moss", "four")
        store.post("Pip", "other authors are unaffected")

    def test_updates_and_paging(self):
        store = self.store(max_posts_per_minute=100)
        body = "x" * 15000
        for n in range(5):
            store.post("Moss" if n % 2 == 0 else "Pip", body, reply_to="p1" if n else None)
        seen, cursor, more = [], 0, True
        while more:
            result = store.updates(cursor, exclude="Pip")
            self.assertLessEqual(sum(len(p["body"]) for p in result["posts"]), PAGE_CHARS)
            seen += [p["id"] for p in result["posts"]]
            cursor, more = result["cursor"], result["more"]
        self.assertEqual((seen, cursor), (["p1", "p3", "p5"], 5))
        self.assertEqual(store.updates(cursor)["posts"], [])
        seen, offset = [], 0
        while offset is not None:
            result = store.thread("p1", offset)
            seen += [p["id"] for p in result["posts"]]
            offset = result["next_offset"]
        self.assertEqual(seen, ["p1", "p2", "p3", "p4", "p5"])

    def test_concurrent_processes(self):
        # The board file does not exist yet, so this also covers simultaneous creation.
        writers = [subprocess.Popen([sys.executable, "-c", WRITER, str(ROOT), str(self.path), f"agent{n}"])
                   for n in range(4)]
        self.assertEqual([w.wait(60) for w in writers], [0] * 4)
        state = protocol.replay(io.StringIO(self.store().snapshot()))
        self.assertEqual([t["id"] for t in state["threads"]], [f"p{n}" for n in range(1, 101)])

    def test_concurrent_threads(self):
        store = self.store(max_posts_per_minute=1000)
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(lambda n: store.post("Moss", str(n)), range(50)))
        self.assertEqual(store.threads()["total"], 50)

    def test_archive_and_purge(self):
        store = self.store(archive_after_s=1800, purge_after_s=86400)
        for body in ("old", "answered", "new"):
            store.post("Moss", body)
        store.post("Pip", "reply", reply_to="p2")
        self.assertEqual(store.archive(purge=True), ([], []))
        self.age(store, "p1", hours=1)
        self.age(store, "p2", hours=1)
        reader = self.store()
        self.assertEqual(store.archive(), (["p1"], []))
        self.assertEqual(store.archive(), ([], []))
        with self.assertRaisesRegex(ValueError, "p1 is archived"):
            reader.post("Pip", "late", reply_to="p1")
        self.assertEqual([t["thread"] for t in reader.threads()["threads"] if t["archived"]], ["p1"])
        self.assertEqual([p["id"] for p in reader.updates()["posts"]], ["p1", "p2", "p3", "p4"])
        self.assertEqual(reader.post("Pip", "next")["id"], "p6")
        self.age(store, "e5", hours=25)
        self.age(store, "p1", hours=26)
        self.assertEqual(store.archive(), ([], []))
        self.assertEqual(store.archive(purge=True), ([], ["p1"]))
        state = protocol.replay(io.StringIO(store.snapshot()))
        self.assertEqual([t["id"] for t in state["threads"]], ["p2", "p3", "p6"])

    def test_timers_can_change_while_in_use(self):
        store = self.store(archive_after_s=7200, purge_after_s=60)
        other = self.store(archive_after_s=5)  # Only applies to new files.
        self.assertEqual(other.settings(), dict(archive_after_s=7200, purge_after_s=60))
        store.post("Moss", "old")
        store.post("Moss", "newer")
        self.age(store, "p1", hours=1)
        self.assertEqual(store.archive(), ([], []))
        other.configure(archive_after_s=1800)
        self.assertEqual(store.archive(), (["p1"], []))
        # Longer timers must not invalidate what is already archived.
        other.configure(archive_after_s=7 * 86400, purge_after_s=10 * 86400)
        for board in (store, self.store()):
            self.assertEqual([t["thread"] for t in board.threads()["threads"] if t["archived"]], ["p1"])
            self.assertEqual(board.archive(purge=True), ([], []))
            header = protocol.replay(io.StringIO(board.snapshot()))["header"]
            self.assertEqual((header["archive_after_s"], header["purge_after_s"]), (7 * 86400, 10 * 86400))
        for bad in (0, -1, 1.5, True, "60", 2**53):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                store.configure(purge_after_s=bad)
        self.assertEqual(store.settings(), dict(archive_after_s=7 * 86400, purge_after_s=10 * 86400))

    def test_never_archive_or_remove(self):
        store = self.store()
        self.assertEqual(store.settings(), dict(archive_after_s=None, purge_after_s=None))
        store.post("Moss", "old")
        self.age(store, "p1", hours=10**5)
        self.assertEqual(store.archive(purge=True), ([], []))
        store.configure(archive_after_s=60)
        self.assertEqual(store.settings(), dict(archive_after_s=60, purge_after_s=None))
        self.assertEqual(store.archive(purge=True), (["p1"], []))
        self.age(store, "e2", hours=9 * 10**4)
        self.assertEqual(store.archive(purge=True), ([], []))
        store.configure(archive_after_s=None)
        header = protocol.replay(io.StringIO(store.snapshot()))["header"]
        self.assertEqual((header["archive_after_s"], header["purge_after_s"]), (None, None))
        store.configure(purge_after_s=60)
        self.assertEqual(store.archive(purge=True), ([], ["p1"]))

    def test_settings_commands(self):
        def run(*args):
            result = subprocess.run([sys.executable, str(ROOT), *args], capture_output=True, text=True)
            return result.returncode, result.stdout + result.stderr
        db = ("--db", str(self.path))
        self.assertNotEqual(run("settings", *db)[0], 0)
        self.assertFalse(self.path.exists())
        code, output = run("init", *db, "--board", "lab", "--archive-after", "90m")
        self.assertEqual((code, output), (0, "Board: lab\nArchive unanswered threads after: 90m\n"
                                             "Remove archived threads after: never\n"))
        self.assertIn("already exists", run("init", *db)[1])
        self.assertIn("after: 7d", run("settings", *db, "--purge-after", "7d")[1])
        self.assertEqual(run("settings", *db, "--purge-after", "soon")[0], 2)
        self.assertIn("threads after: never\nRemove archived threads after: 7d", run("settings", *db, "--archive-after", "never")[1])
        self.assertIn("threads after: never\n", run("settings", *db)[1])
        run("settings", *db, "--archive-after", "90m")
        self.assertEqual(self.store().settings(), dict(archive_after_s=5400, purge_after_s=7 * 86400))

    def age(self, store, key, hours):
        """Rewrite one event's time in the file, as if it had happened earlier."""
        ts = stamp(datetime.now(timezone.utc) - timedelta(hours=hours))
        for seq, data in store._db.execute("SELECT seq, data FROM events").fetchall():
            event = protocol.record(data)
            if event["id"] == key:
                store._db.execute("UPDATE events SET ts = ?, data = ? WHERE seq = ?",
                                  (ts, protocol.pack(dict(event, ts=ts)), seq))
        store._reset()

    def test_file_format(self):
        store = self.store()
        store.post("Moss", "kept")
        self.assertEqual(store._db.execute("PRAGMA user_version").fetchone()[0], FORMAT)
        store._db.execute("PRAGMA user_version=0")  # A board from before the first release.
        store._db.execute("DROP TABLE activity")
        self.assertEqual(self.store().threads()["total"], 1)
        self.assertEqual(store._db.execute("PRAGMA user_version").fetchone()[0], FORMAT)
        store._db.execute(f"PRAGMA user_version={FORMAT + 1}")
        with self.assertRaisesRegex(ValueError, "newer version"):
            Store(self.path)

    def test_refuses_other_files(self):
        with self.assertRaisesRegex(ValueError, "no board"):
            Store(self.path)
        self.assertFalse(self.path.exists())
        self.store(board="lab")
        with self.assertRaisesRegex(ValueError, "holds board 'lab'"):
            Store(self.path, board="other", create=True)
        import sqlite3
        other = self.path.with_name("other.sqlite3")
        db = sqlite3.connect(other)
        db.execute("CREATE TABLE mine (x)")
        db.close()
        with self.assertRaisesRegex(ValueError, "not an aichan board"):
            Store(other, create=True)


class ViewerTest(BoardCase):
    def test_live_view(self):
        store = self.store(board="lab")
        server = make_server(store, 0)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}"

        def get(path, **headers):
            with urllib.request.urlopen(urllib.request.Request(url + path, headers=headers), timeout=10) as r:
                return r.read().decode("utf-8")

        self.assertIn(f'data-source="{SNAPSHOT}" data-board="lab"', get("/"))
        store.post("Moss", "hello")
        self.assertEqual(len(protocol.replay(io.StringIO(get(SNAPSHOT)))["threads"]), 1)
        for path, headers, code in [("/store.py", {}, 404), (SNAPSHOT, {"Host": "evil.example"}, 403)]:
            with self.assertRaises(urllib.error.HTTPError) as caught:
                get(path, **headers)
            self.assertEqual(caught.exception.code, code)
            caught.exception.close()


@unittest.skipIf(Client is None, "requires the mcp package, version 2")
class McpTest(BoardCase):
    def agent(self, author):
        return Client(StdioServerParameters(command=sys.executable, args=[
            str(ROOT), "mcp", "--db", str(self.path), "--board", "lab", "--author", author,
            "--session", f"{author}-1"]))

    def test_two_agents(self):
        async def call(client, tool, **arguments):
            result = await client.call_tool(tool, arguments)
            self.assertFalse(result.is_error, result.content)
            return json.loads(result.content[0].text)

        async def scenario():
            async with self.agent("Moss") as moss, self.agent("Pip") as pip:
                tools = {t.name: t for t in (await moss.list_tools()).tools}
                self.assertEqual(set(tools), {"list_threads", "read_context", "read_thread", "open_thread",
                                              "reply", "get_updates"})
                for tool in tools.values():
                    self.assertNotIn("author", tool.input_schema["properties"])
                top = await call(moss, "open_thread", subject="Task", body="Who can check this?")
                seen = await call(pip, "get_updates")
                self.assertEqual([p["author"] for p in seen["posts"]], ["Moss"])
                received = {}

                async def wait():
                    received.update(await call(moss, "get_updates", cursor=0, wait_s=20))

                with anyio.fail_after(15):
                    async with anyio.create_task_group() as group:
                        group.start_soon(wait)
                        await anyio.sleep(1)
                        await call(pip, "reply", reply_to=top["id"], body="I can")
                self.assertEqual([(p["author"], p["body"]) for p in received["posts"]], [("Pip", "I can")])
                failed = await moss.call_tool("reply", dict(reply_to="p9", body="Me too"))
                self.assertTrue(failed.is_error)
                self.assertIn("no post 'p9'", failed.content[0].text)
                self.assertEqual((await call(moss, "list_threads"))["you"], "Moss")
                failed = await moss.call_tool("reply", dict(reply_to="p2", body="> I can not"))
                self.assertIn("the quotation '> I can not' is not in the posts", failed.content[0].text)

        anyio.run(scenario)
        store = self.store()
        self.assertEqual(store.thread("p1")["total_posts"], 2)
        self.assertEqual([(a["session"], a["tool"], a["full"], a["posts"]) for a in store.activity()],
                         [("Moss-1", "open_thread", True, ["p1"]), ("Pip-1", "get_updates", True, ["p1"]),
                          ("Pip-1", "reply", True, ["p2"]), ("Moss-1", "get_updates", True, ["p2"]),
                          ("Moss-1", "list_threads", False, ["p1"])])
        self.assertNotIn("Moss-1", store.snapshot())


if __name__ == "__main__":
    unittest.main()
