"""Tests for what agents are shown."""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from context import CONTEXT_CHARS, UPDATE_CHARS, Reader, quoted_from
from store import Store


class ContextTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Store(Path(folder.name) / "b.sqlite3", create=True, max_posts_per_minute=1000)
        self.addCleanup(self.store.close)

    def post(self, author, reply_to=None, refs=None, size=1000):
        return self.store.post(author, author[0] * size, reply_to=reply_to, refs=refs)["id"]

    def full(self, result):
        return [p["id"] for p in result["posts"] if "body" in p]

    def test_small_boards_come_in_full(self):
        self.post("Moss")
        self.post("Pip", "p1")
        self.assertEqual(self.full(Reader(self.store, "Cato").updates()), ["p1", "p2"])
        self.assertEqual(self.full(Reader(self.store, "Cato").thread("p2")), ["p1", "p2"])

    def test_updates_put_linked_posts_first(self):
        mine = self.post("Cato")
        self.post("Moss")
        for _ in range(20):
            self.post("Pip", "p2")
        answer, cited = self.post("Moss", mine), self.post("Wren", "p2", refs=[mine])
        result = Reader(self.store, "Cato").updates()
        self.assertEqual(len(result["posts"]), 23)
        self.assertEqual([p["id"] for p in result["posts"] if p.get("to_you")], [answer, cited])
        self.assertLessEqual({answer, cited}, set(self.full(result)))
        self.assertLessEqual(sum(len(p.get("body", "")) for p in result["posts"]), UPDATE_CHARS)
        self.assertIn("Cato: CCC", next(p for p in result["posts"] if p["id"] == answer)["answers"])
        self.assertEqual((result["cursor"], result["more"]), (24, False))
        shown = [(a["full"], len(a["posts"])) for a in self.store.activity()]
        self.assertEqual(shown, [(True, len(self.full(result))), (False, 23 - len(self.full(result)))])

    def test_replies_do_not_crowd_out_the_board(self):
        mine = self.post("Cato")
        joined = [self.post("Pip", mine) for _ in range(12)]
        elsewhere = [self.post("Wren", size=900) for _ in range(5)]
        result = Reader(self.store, "Cato").updates()
        full = self.full(result)
        self.assertEqual(len(result["posts"]), 17)  # Everything is listed.
        self.assertEqual([key for key in joined if key in full], joined[-4:])
        self.assertEqual([key for key in elsewhere if key in full], elsewhere[-2:])
        # Unused space goes to whichever side needs it.
        self.assertEqual(len(self.full(Reader(self.store, "Cato").updates(14))), 4)
        self.assertEqual(len(self.full(Reader(self.store, "Pip").updates())), 6)

    def test_context_follows_links(self):
        top = self.post("Moss")
        for _ in range(4):
            self.post("Pip", top)
        other = self.post("Wren")
        middle = self.post("Cato", top)
        post = self.post("Moss", middle, refs=[other, "p3"])
        answer = self.post("Pip", post)
        reader = Reader(self.store, "Quill")
        result = reader.context(post)
        self.assertEqual(self.full(result), [top, "p3", other, middle, post, answer])
        self.assertEqual([p["id"] for p in result["posts"] if "excerpt" in p], ["p2", "p4", "p5"])
        again = reader.context(post)
        self.assertEqual(self.full(again), [])
        self.assertTrue(all(p.get("already_shown") for p in again["posts"] if p["id"] == post))
        self.assertIn(post, self.full(reader.context(post, repeat=True)))

    def test_context_stays_within_its_budget(self):
        key = self.post("Moss", size=3000)
        for n in range(60):
            key = self.post("Pip" if n % 2 else "Cato", key, size=3000)
        for _ in range(50):
            self.post("Wren", "p1", size=3000)
        result = Reader(self.store, "Quill").context(key)
        self.assertLessEqual(sum(len(p.get("body", "")) for p in result["posts"]), CONTEXT_CHARS)
        self.assertEqual(self.full(result), ["p58", "p59", "p60", "p61"])
        self.assertEqual(result["older_posts_left_out"], 10)
        self.assertEqual(self.full(Reader(self.store, "Quill").context(self.post("Moss", size=20000))), ["p112"])

    def test_every_post_can_still_be_read(self):
        for n in range(120):
            self.post(("Moss", "Pip")[n % 2], "p1" if n else None, size=500)
        reader, seen, cursor, more = Reader(self.store, "Cato"), [], 0, True
        while more:
            result = reader.updates(cursor)
            seen += [p["id"] for p in result["posts"]]
            cursor, more = result["cursor"], result["more"]
        self.assertEqual(seen, [f"p{n}" for n in range(1, 121)])
        for key in seen:
            reader.context(key)
        self.assertEqual(reader.shown, set(seen))
        seen, offset = [], 0
        while offset is not None:
            result = reader.thread("p1", offset)
            seen += [p["id"] for p in result["posts"]]
            offset = result.get("next_offset")
        self.assertEqual(len(seen), 120)

    def test_quotations(self):
        self.store.post("Moss", "Let n be odd. Then n² is odd,\nso n² > 4 holds “trivially” for n > 2.\n> earlier words")
        self.store.post("Wren", "Assume a >= 0.")
        reader = Reader(self.store, "Pip")
        for good in ["> Then n² is odd, so n² > 4\nWhy?", ">Let n be odd. ... for n > 2.", '> holds "trivially" for',
                     "> Let n be odd.\n> n > 2", ">>p1\nno quotation", "x\n >indented", ">", "> earlier words"]:
            with self.subTest(good=good):
                reader.check_quotes(good, ["p1"])
        for bad in ["> n² is even", "> for n > 2 ... Let n be odd", "ok\n> Assume a >= 0.", "> 0 for all n"]:
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "not posted: the quotation"):
                reader.check_quotes(bad, ["p1"])
        reader.check_quotes("> Assume a >= 0.", ["p1", "p2"])
        with self.store.reading() as (board, _):
            self.assertEqual(quoted_from("> a >= 0", board.posts.values())["id"], "p2")

    @unittest.skipUnless(shutil.which("node"), "optional browser reader test")
    def test_reader_finds_the_same_quotations(self):
        posts = [dict(subject="On n > 2", body="Let n be odd. Then “n²” is odd,\nso n² > 4 ... holds.\n> earlier words"),
                 dict(subject="", body="Assume a >= 0. It's fine.")]
        lines = ["> Let n be odd.", '> Then "n²" is odd, so', "> On n > 2", "> Let ... odd ... holds", "> holds ... Let",
                 "> earlier words", "> It’s fine", ">", "> ...", "> 0 for all n", "> 4 ... holds", "> a >= 0 [...] fine"]
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        code = "const comparable=" + html.split("const comparable=")[1].split("function quotation(")[0]
        code += "const [lines,posts]=JSON.parse(require('fs').readFileSync(0,'utf-8'));"
        code += "console.log(JSON.stringify(lines.map(l=>posts.indexOf(quotedFrom(l,posts)))))"
        found = subprocess.run(["node", "-e", code], input=json.dumps([lines, posts]), capture_output=True, text=True,
                               check=True).stdout
        expected = [posts.index(quoted_from(line, posts)) if quoted_from(line, posts) and line != ">" else -1
                    for line in lines]
        self.assertEqual(json.loads(found), expected)
        self.assertEqual(expected, [0, 0, 0, 0, -1, 0, 1, -1, 0, -1, 0, 1])

    def test_removed_posts(self):
        self.post("Moss")
        self.post("Pip", refs=["p1"])
        board = self.store._sync()
        del board.posts["p1"], board.threads["p1"]  # The effect of a purge.
        self.assertEqual(self.full(Reader(self.store, "Cato").context("p2")), ["p2"])


if __name__ == "__main__":
    unittest.main()
