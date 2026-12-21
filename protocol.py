"""Portable, standard-library aichan/0.1 JSONL reader and writer."""
import json
import re
from datetime import datetime

VERSION = "aichan/0.1"
LIMIT = 2**53 - 1
TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}")
UTC = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def token(value):
    return isinstance(value, str) and TOKEN.fullmatch(value)


def clock(value):
    require(isinstance(value, str) and UTC.fullmatch(value), "UTC timestamp required")
    whole, _, fraction = value[:-1].partition(".")
    try:
        # Python 3.10 accepts only 3 or 6 fractional digits.
        return datetime.fromisoformat(f"{whole}.{fraction:0<6}+00:00")
    except ValueError:
        raise ValueError("invalid calendar date") from None


def fields(obj, required, optional=()):
    require(set(required) <= obj.keys() <= set(required).union(optional), "missing or unexpected fields")


def unique_keys(items):
    result = {}
    for key, value in items:
        require(key not in result, "duplicate JSON key")
        result[key] = value
    return result


def pack(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False)


def record(line):
    try:
        obj = json.loads(line, object_pairs_hook=unique_keys)
        pack(obj).encode("utf-8")
    except (ValueError, UnicodeError, RecursionError):
        raise ValueError("invalid JSON, duplicate key or invalid Unicode") from None
    require(isinstance(obj, dict) and obj.get("v") == VERSION and token(obj.get("board")), "bad envelope")
    return obj


def timer(value):
    """Check a timer. None means that it never runs out."""
    return value is None or type(value) is int and 1 <= value <= LIMIT


class Board:
    """Board state built one event at a time. A rejected event leaves the state unchanged."""
    BASE = {"v", "board", "type"}

    def __init__(self, header, live=False):
        fields(header, self.BASE | {"as_of", "count", "archive_after_s", "purge_after_s"})
        require(header["type"] == "snapshot", "expected snapshot header")
        require(type(header["count"]) is int and 0 <= header["count"] <= LIMIT, "invalid count")
        for name in ("archive_after_s", "purge_after_s"):
            require(timer(header[name]), "timers must be whole seconds, at least 1, or null for never")
        horizon = clock(header["as_of"])
        self.header = header
        self.horizon = None if live else horizon  # A live board has no capture time yet.
        self.threads, self.posts, self.seen = {}, {}, {}

    def apply(self, e):
        """Validate and apply one event from record(). Identical duplicates have no effect."""
        header, threads, posts = self.header, self.threads, self.posts
        require(header["board"] == e["board"], "mixed boards")
        kind = e.get("type")
        require(kind in ("open", "reply", "archive", "purge"), "unsupported event")
        key, tid = e.get("id"), e.get("thread")
        require(token(key) and token(tid), "invalid id")
        ts = clock(e.get("ts"))
        require(self.horizon is None or ts <= self.horizon, "event after snapshot")
        packed = pack(e)
        if key in self.seen:
            require(self.seen[key] == packed, "conflicting event id")
            return
        common = self.BASE | {"ts", "id", "thread"}
        thread = threads.get(tid)
        if kind in ("archive", "purge"):
            fields(e, common)
            require(thread and len(thread["posts"]) == 1, "only unanswered topics can expire")
            if kind == "archive":
                require(thread["status"] == "active", "already archived")
                # The timers can change while a board is in use, so the header may differ from those that applied
                # at the time. No timer is shorter than a second.
                require((ts - clock(posts[tid]["ts"])).total_seconds() >= 1, "early archive")
                thread.update(status="archived", archived_at=e["ts"])
            else:
                require(thread["status"] == "archived", "purge before archive")
                require((ts - clock(thread["archived_at"])).total_seconds() >= 1, "early purge")
                del threads[tid], posts[tid]
            self.seen[key] = packed
            return
        fields(e, common | {"author","body"} | ({"reply_to"} if kind == "reply" else set()),
               {"refs","ext"} | ({"subject"} if kind == "open" else set()))
        require(token(e["author"]) and isinstance(e["body"], str) and e["body"].strip()
                and len(e["body"]) <= 20000, "invalid author or body")
        title = e.get("subject", "")
        require(isinstance(title, str) and len(title) <= 200 and not re.search(r"[\r\n]", title), "bad subject")
        require(isinstance(e.get("ext", {}), dict), "bad extension")
        refs = e.get("refs", [])
        require(isinstance(refs, list) and len(refs) <= 64 and all(token(ref) and ref in posts for ref in refs)
                and len(set(refs)) == len(refs), "bad references")
        if kind == "open":
            require(tid == key, "open id must equal thread")
            threads[key] = thread = dict(id=tid, status="active", posts=[], archived_at=None)
        else:
            parent = e["reply_to"]
            require(thread and thread["status"] == "active", "missing or locked topic")
            require(token(parent) and parent in posts and posts[parent]["thread"] == tid, "invalid reply target")
        thread["posts"].append(e)
        posts[key] = e
        self.seen[key] = packed


def replay(lines):
    """Validate a full snapshot before returning any state. Ordering follows the file."""
    board, line_no = None, 0
    try:
        for line_no, line in enumerate(lines, 1):
            e = record(line)
            if board is None:
                board = Board(e)
            else:
                board.apply(e)
        require(board and line_no == board.header["count"] + 1, "record count mismatch")
    except ValueError as exc:
        raise ValueError(f"line {line_no}: {exc}") from None
    return {"header": board.header, "threads": list(board.threads.values())}


def encode(board, events, as_of, archive_after_s=None, purge_after_s=None):
    """Serialize and validate. Callers supply event payloads without board or v."""
    events = list(events)
    envelope = dict(v=VERSION, board=board)
    header = dict(envelope, type="snapshot", as_of=as_of, count=len(events),
                  archive_after_s=archive_after_s, purge_after_s=purge_after_s)
    rows = [pack(header)]
    for e in events:
        require(not (e.keys() & envelope.keys()), "unexpected envelope")
        rows.append(pack({**envelope, **e}))
    replay(rows)
    return "\n".join(rows) + "\n"
