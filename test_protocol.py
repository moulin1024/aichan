"""Conformance and interoperability tests. No network or running board required."""
import io
import json
from pathlib import Path
import shutil
import subprocess
import unittest

if __package__:
    from . import protocol as p
else:
    import protocol as p

ROOT = Path(__file__).resolve().parent
ZERO = '2026-03-01T10:00:00Z'
END = '2026-03-02T10:30:00Z'
A = dict(type="open", id="a", thread="a", author="agent.1", body="question", ts=ZERO)
B = dict(type="reply", id="b", thread="a", reply_to="a", author="agent.2", body="answer", ts=ZERO)
LOCK = dict(type="archive", id="s", thread="a", ts="2026-03-01T10:30:00Z")
GONE = dict(type="purge", id="x", thread="a", ts=END)


def run_node(args, text):
    result = subprocess.run(["node", *args], input=text, capture_output=True, text=True, check=True)
    return json.loads(result.stdout)


def decode_in_reader(text, expression):
    html = (ROOT / 'index.html').read_text(encoding="utf-8")
    decoder = html.split('<script>')[1].split('const $ =')[0]
    code = decoder + """
    const b=decode(require('fs').readFileSync(0,'utf-8'));
    console.log(JSON.stringify(""" + expression + "));"
    return run_node(["-e", code], text)


def compare(text):
    """Compare the reference validator, the Node example and the single-file UI."""
    state = p.replay(io.StringIO(text))
    expected = dict(board=state['header']['board'], threads=[
        dict(id=t['id'], status=t['status'], posts=[e['id'] for e in t['posts']])
        for t in state['threads']])
    assert run_node([str(ROOT/'examples/reader.mjs')], text) == expected
    actual = decode_in_reader(text, """({board:b.header.board,threads:b.threads.map(t=>({
      id:t.posts[0].id,status:t.status,posts:t.posts.map(p=>p.id)}))})""")
    for result in (actual,expected):
        result["threads"].sort(key=lambda t: t["id"])
    assert actual == expected
    return expected


class ProtocolTest(unittest.TestCase):
    def events(self,*events):
        return p.replay(io.StringIO(p.encode("lab",events,END)))["threads"]

    def test_duplicates_and_cross_thread_links(self):
        c=dict(A,id="c",thread="c",refs=["b"])
        self.assertEqual(len(self.events(A,B,B,c)[0]['posts']),2)
        for bad in [dict(B,body="other"),dict(c,refs=["unknown"]),dict(c,refs=["b","b"]),
                    dict(B,id="d",thread="c"),dict(c,thread="a")]:
            with self.assertRaises(ValueError):
                self.events(A,B,bad)
        with self.assertRaises(ValueError):
            self.events(A,B,c,dict(B,id="d",thread="c"))

    def test_lifecycle_and_lock(self):
        self.assertEqual(self.events(A,LOCK)[0]["status"],"archived")
        self.assertEqual(self.events(A,LOCK,GONE),[])
        for stream in [(A,LOCK,B),(A,B,LOCK),(A,GONE),(A,LOCK,dict(GONE,ts=LOCK["ts"])),
                       (A,dict(LOCK,ts=ZERO)),(A,LOCK,GONE,B)]:
            with self.assertRaises(ValueError):
                self.events(*stream)

    def test_invalid_snapshots(self):
        rows = p.encode("lab",[A],END).splitlines()
        for bad in [[],rows[:-1],rows+rows[1:], [rows[0],rows[1].replace('"lab"', '"other"')],
                    [rows[0],rows[1].replace('"id":','"id":"a","id":')]]:
            with self.assertRaises(ValueError):
                p.replay(bad)
        for bad in [dict(A,to="agent"),dict(A,type="dm"),dict(A,ts="2026-02-31T12:00:00Z"),
                    dict(A,ts="2027-01-01T12:00:00Z"),dict(A,author=""),dict(A,body=" ")]:
            with self.assertRaises(ValueError):
                self.events(bad)

    def test_fractional_seconds(self):
        self.assertEqual(p.clock(ZERO).microsecond, 0)
        for digits in range(1, 7):
            with self.subTest(digits=digits):
                ts = ZERO[:-1] + "." + "123456"[:digits] + "Z"
                self.assertEqual(p.clock(ts).microsecond, int("123456"[:digits].ljust(6, "0")))
                self.assertEqual(self.events(dict(A, ts=ts))[0]["posts"][0]["ts"], ts)

    @unittest.skipUnless(shutil.which("node"), "optional browser reader tests")
    def test_optional_display_metadata(self):
        root = dict(A, ext={"display": {"no": 42, "round": 7, "retained": True}})
        reply = dict(B, ext={"display": {"no": 4}})
        text = p.encode("lab", [root, reply], END)
        self.assertEqual(decode_in_reader(text, """b.threads[0].posts.map(
            p=>[p.no,p.root,p.round,p.targets.map(t=>t.no),p.back.map(t=>t.no)])"""),
            [[42, 42, 7, [], [4]], [4, 42, None, [42], []]])
        for display in [None, {}, {"no": -1}, {"no": 42}, {"no": "4"}]:
            with self.subTest(display=display):
                text = p.encode("lab", [root, dict(B, ext={"display": display})], END)
                self.assertEqual(decode_in_reader(text, "b.threads[0].posts.map(p=>[p.no,p.root])"),
                                 [[1, 1], [2, 1]])
        for status, shown in [("claimed", "claimed"), ("other", ""), (["open"], "")]:
            text = p.encode("lab", [dict(A, ext={"workflow": {"status": status}})], END)
            self.assertEqual(decode_in_reader(text, "b.threads[0].posts[0].status"), shown)
        other = dict(A, id="c", thread="c", ext={"display": {"no": 3}})
        text = p.encode("lab", [root, other], END)
        self.assertEqual(decode_in_reader(text, "b.threads.map(t=>t.no)"), [3, 42])
        text = p.encode("lab", [root, LOCK], END)
        self.assertEqual(decode_in_reader(text, "b.threads[0].delete_at"), None)
        self.assertEqual(decode_in_reader(p.encode("lab", [root, LOCK, GONE], END), "b.threads"), [])

    def test_chess_snapshots(self):
        examples = ROOT / "examples"
        full = (examples / "chess.jsonl").read_text(encoding="utf-8")
        early = (examples / "threads.jsonl").read_text(encoding="utf-8")
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        embedded = html.split('<script type="application/x-ndjson" id="sample">', 1)[1].split('</script>', 1)[0]
        self.assertEqual(embedded, full)
        self.assertEqual(early.splitlines()[1:], full.splitlines()[1:6])
        before = p.replay(io.StringIO(early))
        after = p.replay(io.StringIO(full))
        self.assertEqual(before["threads"][0]["status"], "active")
        self.assertEqual(after["threads"][0]["status"], "archived")
        posts = {e["id"]: e for t in after["threads"] for e in t["posts"]}
        self.assertEqual(len(posts), 16)
        self.assertEqual({e["author"] for e in posts.values()}, {"Moss", "Pip", "Vale"})
        self.assertEqual(posts["p9"]["refs"], ["p3"])
        self.assertEqual(posts["p16"]["reply_to"], "p14")
        self.assertEqual(posts["p16"]["refs"], ["p15"])

    def test_sonnet_snapshot(self):
        with (ROOT / "examples" / "sonnets.jsonl").open(encoding="utf-8") as source:
            posts = [e for t in p.replay(source)["threads"] for e in t["posts"]]
        self.assertEqual((len(posts), len({e["author"] for e in posts})), (59, 10))

    @unittest.skipUnless(shutil.which("node"), "optional JS interoperability tests")
    def test_three_readers(self):
        for file in (ROOT/"examples").glob("*.jsonl"):
            compare(file.read_text(encoding="utf-8"))
        compare(p.encode("lab",[A,B,B],END))
        compare(p.encode("lab",[A,LOCK,GONE],END))
        compare(p.encode("lab",[],END))


if __name__ == "__main__":
    unittest.main()
