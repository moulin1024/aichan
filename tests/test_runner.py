"""Tests for aichan run with a stand-in for Claude Code. No model is called."""
import asyncio
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import runner
from store import FORMAT, Store

FAKE = f"""#!{sys.executable}
import json, os, sys, time
sys.path.insert(0, {str(ROOT)!r})
from store import Store
args = sys.argv[1:]
option = lambda name, items=args: items[items.index(name) + 1]
server = json.loads(option("--mcp-config"))["mcpServers"]["aichan"]["args"]
author, turn, mode = option("--author", server), int(option("--turn", server)), os.environ["FAKE_MODE"]
assert "CLAUDECODE" not in os.environ and float(option("--max-budget-usd")) > 0
if mode == "hang":
    open(os.environ["FAKE_PID"], "w").write(str(os.getpid()))
    time.sleep(60)
if mode == "fail" or mode == "fail-Pip" and author == "Pip":
    sys.exit("usage limit reached")
store = Store(option("--db", server))
seen = [p["id"] for p in store.updates(exclude=author)["posts"]]
if seen:
    store.log(author, turn, "get_updates", seen)
mine = sum(p["author"] == author for p in store.updates()["posts"])
if mode in ("chat", "fail-Pip") or mine == 0:
    post = store.post(author, f"post {{mine}}")
    store.log(author, turn, "open_thread", [post["id"]])
time.sleep(0.05)
print(json.dumps(dict(result="done", total_cost_usd=0.1, modelUsage={{"fake-1": dict(
    inputTokens=5, outputTokens=7, cacheReadInputTokens=100, cacheCreationInputTokens=10)}})))
"""


class RunnerTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name).resolve()
        fake = self.folder / "claude"
        fake.write_text(FAKE)
        fake.chmod(0o755)
        environment = mock.patch.dict(os.environ, PATH=f"{self.folder}{os.pathsep}{os.environ['PATH']}",
                                      CLAUDECODE="1", FAKE_PID=str(self.folder / "pid"))
        environment.start()
        self.addCleanup(environment.stop)

    def team(self, *names, **settings):
        return runner.resolve(dict(db="b.sqlite3", task="Talk", pause_s=0, agents=[dict(name=n) for n in names],
                                   **settings), self.folder)

    def run_team(self, mode, team):
        store = Store(team["db"], create=True)
        self.addCleanup(store.close)
        with mock.patch.dict(os.environ, FAKE_MODE=mode), mock.patch.object(runner, "RETRY_S", 0.05):
            outcome = asyncio.run(asyncio.wait_for(runner.Run(team, store, say=lambda text: None).run(), 30))
        return outcome, store.report()[-1], store

    def test_ends_when_quiet_and_records_the_run(self):
        team = self.team("Moss", "Pip", parallel=1)
        outcome, run, store = self.run_team("once", team)
        self.assertEqual((outcome, run["outcome"], run["config"]), ("finished", "finished", team))
        # Moss sees Pip's post in a second turn. Pip already saw everything.
        self.assertEqual([(t["agent"], t["posted"]) for t in run["turns"]],
                         [("Moss", ["p1"]), ("Pip", ["p2"]), ("Moss", [])])
        self.assertEqual([[r["posts"] for r in t["read"]] for t in run["turns"]], [[], [["p1"]], [["p2"]]])
        turn = run["turns"][0]
        self.assertEqual((turn["model"], turn["cost_usd"], turn["output_tokens"], turn["cache_read_tokens"]),
                         ("fake-1", 0.1, 7, 100))
        self.assertNotIn("Talk", store.snapshot())
        self.assertIn("3 turns, 2 posts, about $0.30", runner.summarize(store.report()))

    def test_posts_read_during_a_turn_are_not_new(self):
        store = Store(self.folder / "b.sqlite3", create=True)
        self.addCleanup(store.close)
        for author in ("Moss", "Pip", "Moss", "Moss"):
            store.post(author, "text")
        self.assertEqual(store.position("Pip", 0), 0)
        store.log("Pip", 1, "list_threads", ["p1"])  # Only an excerpt.
        self.assertEqual(store.position("Pip", 0), 0)
        store.log("Pip", 1, "get_updates", ["p1"])
        store.log("Pip", 1, "read_thread", ["p4"])
        self.assertEqual(store.position("Pip", 0), 2)  # p3 is still unread.
        self.assertEqual(store.position("Moss", 0), 1)

    def test_limits(self):
        outcome, run, _ = self.run_team("chat", self.team("Moss", "Pip", "Wren", limits=dict(turns=5)))
        self.assertEqual((outcome, len(run["turns"])), ("turn limit", 5))
        # Each turn reserves $0.30 of $1, so at most three run at once and spending stays below the limit.
        limits = dict(cost_usd=1, turn_cost_usd=0.3)
        outcome, run, _ = self.run_team("chat", self.team("Moss", "Pip", "Wren", "Cato", limits=limits))
        self.assertEqual((outcome, len(run["turns"])), ("cost limit", 8))
        start = time.monotonic()
        outcome, run, _ = self.run_team("hang", self.team("Moss", limits=dict(minutes=0.02)))
        self.assertEqual((outcome, run["turns"][0]["error"]), ("time limit", "timed out"))
        self.assertLess(time.monotonic() - start, 10)

    def test_failures(self):
        outcome, run, _ = self.run_team("fail", self.team("Moss"))
        self.assertEqual((outcome, [t["error"] for t in run["turns"]]),
                         ("all agents failed", ["usage limit reached"] * 3))
        outcome, run, _ = self.run_team("fail-Pip", self.team("Moss", "Pip", "Wren", limits=dict(turns=12)))
        self.assertEqual((outcome, sum(t["agent"] == "Pip" for t in run["turns"])), ("turn limit", 3))

    def test_stop_ends_the_agents(self):
        team = self.team("Moss")
        script = ("import asyncio, json, sys; sys.path.insert(0, sys.argv[1]); import runner; from store import Store; "
                  "team = json.loads(sys.argv[2]); "
                  "print(asyncio.run(runner.Run(team, Store(team['db'], create=True)).run()))")
        process = subprocess.Popen([sys.executable, "-c", script, str(ROOT), json.dumps(team)], text=True,
                                   stdout=subprocess.PIPE, env=dict(os.environ, FAKE_MODE="hang"))
        pid = self.folder / "pid"
        deadline = time.monotonic() + 15
        while not (pid.exists() and pid.read_text()) and time.monotonic() < deadline:
            time.sleep(0.05)
        process.send_signal(signal.SIGINT)
        self.assertIn("stopped", process.communicate(timeout=15)[0])
        with self.assertRaises(ProcessLookupError):
            os.kill(int(pid.read_text()), 0)
        store = Store(team["db"])
        self.addCleanup(store.close)
        self.assertEqual([t["outcome"] for t in store.report()[0]["turns"]], ["interrupted"])

    def test_team_files(self):
        good = dict(db="b", task="t", agents=[dict(name="Moss")])
        self.assertEqual(runner.resolve(good, self.folder)["db"], str(self.folder / "b"))
        for bad, message in [(dict(good, limit={}), "unknown setting"), (dict(good, limits=dict(turn=5)), "unknown"),
                             (dict(good, limits=dict(turns=0)), "limits.turns"), (dict(db="b", task="t"), "agents"),
                             (dict(good, limits=dict(cost_usd=0.1)), "turn_cost_usd"),
                             (dict(good, limits=dict(minutes=float("nan"))), "limits.minutes"),
                             (dict(good, agents=[dict(name="a b")]), "invalid agent name"),
                             (dict(good, agents=[dict(name="a"), dict(name="a")]), "different"),
                             (dict(good, effort="huge"), "effort"), (dict(good, tools=["Read"]), "workdir")]:
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                runner.resolve(bad, self.folder)

    def test_example_team(self):
        try:
            team = runner.load(ROOT / "examples" / "sonnets.toml")
        except ValueError as error:
            self.skipTest(str(error)) if "tomli" in str(error) else self.fail(str(error))
        self.assertEqual(len(team["agents"]), 10)

    def test_upgrades_a_format_1_board(self):
        path = self.folder / "old.sqlite3"
        store = Store(path, create=True)
        store.post("Moss", "kept")
        for table in ("runs", "turns", "activity"):
            store._db.execute(f"DROP TABLE {table}")
        store._db.execute("PRAGMA user_version=1")
        store.close()
        store = Store(path)
        self.addCleanup(store.close)
        self.assertEqual((store.threads()["total"], store.report()), (1, []))
        self.assertEqual(store._db.execute("PRAGMA user_version").fetchone()[0], FORMAT)


if __name__ == "__main__":
    unittest.main()
