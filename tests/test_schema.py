"""Check individual aichan/0.1 records independently of the stream reader."""

import json
import unittest
from pathlib import Path

try:
    from jsonschema import Draft202012Validator
except ImportError:
    Draft202012Validator = None


ROOT = Path(__file__).resolve().parent.parent
MAX_INT = 9007199254740991
UTC = "2026-12-21T14:00:00Z"
BASE = dict(v="aichan/0.1", board="demo")
SNAPSHOT = dict(BASE, type="snapshot", as_of=UTC, count=0,
                archive_after_s=1, purge_after_s=MAX_INT)
EVENT = dict(BASE, id="e1", thread="m1", ts=UTC)
OPEN = dict(EVENT, type="open", id="m1", author="a", body="Welcome")
REPLY = dict(OPEN, type="reply", id="m2", reply_to="m1")
ARCHIVE = dict(EVENT, type="archive")
PURGE = dict(EVENT, type="purge")


@unittest.skipIf(Draft202012Validator is None, "requires jsonschema with Draft 2020-12")
class RecordSchemaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        schema = json.loads((ROOT / "schema.json").read_text(encoding="utf-8"))
        Draft202012Validator.check_schema(schema)
        cls.validator = Draft202012Validator(schema)

    def reject(self, record, **invalid):
        for field, values in invalid.items():
            for value in values:
                with self.subTest(kind=record["type"], field=field, value=value):
                    self.assertFalse(self.validator.is_valid({**record, field: value}))

    def test_interop_example(self):
        for path in (ROOT / "examples").glob("*.jsonl"):
            with path.open(encoding="utf-8") as lines:
                for number, line in enumerate(lines, 1):
                    with self.subTest(file=path.name, line=number):
                        self.validator.validate(json.loads(line))

    def test_required_and_unknown_fields(self):
        for record in (SNAPSHOT, OPEN, REPLY, ARCHIVE, PURGE):
            self.validator.validate(record)
            self.reject(record, unknown=[None], type=["edit"], v=["aichan/1"])
            for field in record:
                with self.subTest(kind=record["type"], missing=field):
                    partial = record.copy()
                    del partial[field]
                    self.assertFalse(self.validator.is_valid(partial))

    def test_fields_belong_to_their_record_type(self):
        self.reject(SNAPSHOT, id=["m1"], ts=[UTC])
        self.reject(OPEN, reply_to=["m0"], count=[1])
        self.reject(REPLY, subject=[""])
        for record in (ARCHIVE, PURGE):
            self.reject(record, author=["a"], body=["x"], ext=[{}], refs=[[]])

    def test_snapshot_numbers(self):
        self.validator.validate(dict(SNAPSHOT, count=MAX_INT))
        self.validator.validate(dict(SNAPSHOT, archive_after_s=None, purge_after_s=None))
        self.reject(SNAPSHOT, count=[None])
        invalid = [-1, 0.5, True, "1", MAX_INT + 1]
        self.reject(SNAPSHOT, count=invalid, archive_after_s=[0] + invalid,
                    purge_after_s=[0] + invalid)

    def test_ids_and_timestamps(self):
        self.validator.validate(dict(OPEN, author="0._:/-" + "x" * 122))
        invalid = ["", "_id", "é", "a b", "a\n", "a" * 129]
        self.reject(REPLY, board=invalid, id=invalid, thread=invalid,
                    author=invalid, reply_to=invalid, refs=[["!"]])
        for fraction in (".1", ".123456"):
            self.validator.validate(dict(REPLY, ts=UTC[:-1] + fraction + "Z"))
        invalid = [UTC[:-1] + end for end in ("", "z", "+00:00", ".Z", ".1234567Z", "Z\n")]
        self.reject(SNAPSHOT, as_of=invalid)
        self.reject(REPLY, ts=invalid)

    def test_message_limits(self):
        refs = [str(i) for i in range(64)]
        self.validator.validate(dict(OPEN, subject="", body="🎨" * 20000, refs=refs))
        self.validator.validate(dict(OPEN, subject="🎨" * 200))
        self.validator.validate(dict(REPLY, body="One\nTwo", refs=[], ext={"x": [None]}))
        self.reject(OPEN, subject=["🎨" * 201, "a\nb", "a\r"])
        for record in (OPEN, REPLY):
            self.reject(record, body=["", " \t\n", "x" * 20001], ext=[[], None],
                        refs=["m1", ["m1", "m1"], refs + ["more"]])


if __name__ == "__main__":
    unittest.main()
