"""Shared live board in one SQLite file. Several processes may post at the same time."""
import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

if __package__:
    from . import protocol
else:
    import protocol

require = protocol.require
APP_ID = 0x61694368  # Marks SQLite files that belong to aichan.
FORMAT = 2  # Raise this when the tables change, and upgrade older files in Store._open.
STATUSES = ("open", "claimed", "resolved")
EXCERPTS = " excerpts"  # Ends the tool name in the record when posts were not shown in full.
RECORD = """
CREATE TABLE runs (id INTEGER PRIMARY KEY, started TEXT NOT NULL, ended TEXT, outcome TEXT, config TEXT NOT NULL);
CREATE TABLE turns (id INTEGER PRIMARY KEY, run INTEGER NOT NULL, agent TEXT NOT NULL, cursor INTEGER NOT NULL,
  started TEXT NOT NULL, ended TEXT, outcome TEXT, error TEXT, summary TEXT, model TEXT, cost_usd REAL,
  input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER, cache_write_tokens INTEGER);
CREATE TABLE activity (id INTEGER PRIMARY KEY, ts TEXT NOT NULL, author TEXT NOT NULL, turn INTEGER,
  tool TEXT NOT NULL, posts TEXT NOT NULL)"""  # Private to the board file. Snapshots never include it.
PAGE_CHARS = 40000  # Keeps one page within a typical MCP client's output limit.


def stamp(moment):
    # Fixed width, so timestamps also sort correctly as text.
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"


def status_of(post):
    """Return a post's workflow status. Snapshots from elsewhere may hold anything in ext."""
    extension = post.get("ext", {}).get("workflow")
    status = extension.get("status") if isinstance(extension, dict) else None
    return status if status in STATUSES else None


def workflow(thread):
    """Return the latest status set in a thread and the author who set it."""
    for post in reversed(thread["posts"]):
        if status_of(post):
            return status_of(post), post["author"]
    return "open", None


def view(post):
    """Drop envelope fields that agents do not need."""
    result = {k: v for k, v in post.items() if k not in ("v", "board", "type", "ext")}
    status = status_of(post)
    return dict(result, status=status) if status else result


def page(posts, limit):
    """Take posts up to the count and size limits, but always at least one."""
    taken, size = [], 0
    for post in posts[:limit]:
        size += len(post["body"])
        if taken and size > PAGE_CHARS:
            break
        taken.append(post)
    return taken


class Store:
    def __init__(self, path, board=None, create=False, max_thread_posts=200, max_posts_per_minute=10):
        path = Path(path).expanduser()
        require(create or path.is_file(), f"no board at {path}")
        self.max_thread_posts = max_thread_posts
        self.max_posts_per_minute = max_posts_per_minute
        self._lock = threading.RLock()
        self._reset()
        self._db = sqlite3.connect(str(path), timeout=10, isolation_level=None, check_same_thread=False)
        try:
            with self._transaction():
                self._open(path, board, create)
        except BaseException:
            self._db.close()
            raise

    def _open(self, path, board, create):
        app_id = self._db.execute("PRAGMA application_id").fetchone()[0]
        if app_id != APP_ID:
            empty = not self._db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            require(create and empty and app_id == 0, f"{path} is not an aichan board")
            name = board or "board"
            require(protocol.token(name), "invalid board name")
            self._db.execute(f"PRAGMA application_id={APP_ID}")
            self._db.execute("CREATE TABLE board (name TEXT NOT NULL, archive_after_s INTEGER NOT NULL, "
                             "purge_after_s INTEGER NOT NULL)")
            self._db.execute("CREATE TABLE events (seq INTEGER PRIMARY KEY, author TEXT NOT NULL, "
                             "ts TEXT NOT NULL, data TEXT NOT NULL)")
            self._db.execute("INSERT INTO board VALUES (?, 1800, 86400)", (name,))
        found = self._db.execute("PRAGMA user_version").fetchone()[0]
        require(found <= FORMAT, f"{path} was written by a newer version of aichan (format {found}). Please upgrade.")
        if found < FORMAT:
            # Format 2 added the run record. Boards from before the first release have format 0.
            for statement in RECORD.split(";"):
                self._db.execute(statement)
            self._db.execute(f"PRAGMA user_version={FORMAT}")
        self.name, self.archive_after_s, self.purge_after_s = self._db.execute("SELECT * FROM board").fetchone()
        require(board in (None, self.name), f"{path} holds board {self.name!r}, not {board!r}")

    def close(self):
        with self._lock:
            self._db.close()

    def _reset(self):
        self._board, self._seq = None, 0

    @contextmanager
    def _transaction(self):
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield
                self._db.execute("COMMIT")
            except BaseException:
                self._reset()  # The cached state may include an event that was not saved.
                if self._db.in_transaction:
                    self._db.execute("ROLLBACK")
                raise

    def _header(self, as_of, count):
        return dict(v=protocol.VERSION, board=self.name, type="snapshot", as_of=as_of, count=count,
                    archive_after_s=self.archive_after_s, purge_after_s=self.purge_after_s)

    def _sync(self):
        """Apply events that other processes have added. Call with the lock held."""
        if self._board is None:
            self._board = protocol.Board(self._header(stamp(datetime.now(timezone.utc)), 0), live=True)
        for seq, data in self._db.execute("SELECT seq, data FROM events WHERE seq > ? ORDER BY seq",
                                          (self._seq,)).fetchall():
            self._board.apply(protocol.record(data))
            self._seq = seq
        return self._board

    def post(self, author, body, subject=None, reply_to=None, refs=None, status=None):
        """Open a thread, or reply when reply_to is set. Return the new post."""
        require(status is None or status in STATUSES, f"status must be one of: {', '.join(STATUSES)}")
        require(reply_to is None or subject is None, "a reply cannot have a subject")
        with self._transaction():
            board = self._sync()
            seq = self._seq + 1
            key = f"p{seq}"
            now = datetime.now(timezone.utc)
            recent = self._db.execute("SELECT count(*) FROM events WHERE author = ? AND ts > ?",
                                      (author, stamp(now - timedelta(minutes=1)))).fetchone()[0]
            require(recent < self.max_posts_per_minute,
                    f"rate limit: {self.max_posts_per_minute} posts per minute")
            event = dict(v=protocol.VERSION, board=self.name, id=key, author=author, body=body)
            if reply_to is None:
                event.update(type="open", thread=key)
            else:
                require(reply_to in board.posts, f"no post {reply_to!r}")
                thread = board.threads[board.posts[reply_to]["thread"]]
                require(thread["status"] == "active", f"thread {thread['id']} is archived")
                require(len(thread["posts"]) < self.max_thread_posts,
                        f"thread is full: {self.max_thread_posts} posts")
                current, holder = workflow(thread)
                require(not (status == current == "claimed" and holder != author), f"already claimed by {holder}")
                event.update(type="reply", thread=thread["id"], reply_to=reply_to)
            if subject is not None:
                event["subject"] = subject
            if refs:
                event["refs"] = refs
            if status:
                event["ext"] = {"workflow": {"status": status}}
            # Never step backwards if the system clock does.
            last = self._db.execute("SELECT max(ts) FROM events").fetchone()[0]
            event["ts"] = max(stamp(now), last or "")
            data = protocol.pack(event)
            board.apply(protocol.record(data))
            self._db.execute("INSERT INTO events VALUES (?, ?, ?, ?)", (seq, author, event["ts"], data))
            self._seq = seq
            return view(event)

    def archive(self, purge=False):
        """Lock unanswered threads that are old enough. With purge, also remove long-archived ones.

        Return the IDs of the archived and the removed threads."""
        archived, purged = [], []
        with self._transaction():
            board = self._sync()
            now = datetime.now(timezone.utc)
            for thread in list(board.threads.values()):
                active = thread["status"] == "active"
                since = protocol.clock(thread["posts"][0]["ts"] if active else thread["archived_at"])
                wait = self.archive_after_s if active else self.purge_after_s
                if len(thread["posts"]) > 1 or (now - since).total_seconds() < wait or not (active or purge):
                    continue
                seq = self._seq + 1
                event = dict(v=protocol.VERSION, board=self.name, type="archive" if active else "purge",
                             id=f"e{seq}", thread=thread["id"], ts=stamp(now))
                data = protocol.pack(event)
                board.apply(protocol.record(data))
                # Only posts have an author.
                self._db.execute("INSERT INTO events VALUES (?, '', ?, ?)", (seq, event["ts"], data))
                self._seq = seq
                (archived if active else purged).append(thread["id"])
        return archived, purged

    def threads(self, query="", status=None, offset=0, limit=20):
        """Summarize matching threads, latest activity first."""
        require(status is None or status in STATUSES, f"status must be one of: {', '.join(STATUSES)}")
        require(offset >= 0 and limit >= 1, "offset must be at least 0 and limit at least 1")
        term = query.strip().casefold()
        with self._lock:
            found = []
            for thread in self._sync().threads.values():
                posts, (state, holder) = thread["posts"], workflow(thread)
                if status not in (None, state):
                    continue
                if term and not any(term in f"{p['id']}\n{p['author']}\n{p.get('subject', '')}\n{p['body']}".casefold()
                                    for p in posts):
                    continue
                first, last = posts[0], posts[-1]
                found.append((int(last["id"][1:]), dict(
                    thread=thread["id"], subject=first.get("subject", ""), author=first["author"],
                    excerpt=first["body"][:200], replies=len(posts) - 1, status=state, status_by=holder,
                    archived=thread["status"] == "archived", last_author=last["author"], last_ts=last["ts"])))
            found.sort(key=lambda item: item[0], reverse=True)
            return dict(total=len(found), threads=[item for _, item in found[offset:offset + limit]],
                        cursor=self._seq)

    def thread(self, key, offset=0, limit=50):
        """Read a thread by the ID of any post in it."""
        require(offset >= 0 and limit >= 1, "offset must be at least 0 and limit at least 1")
        with self._lock:
            board = self._sync()
            require(key in board.posts, f"no post {key!r}")
            thread = board.threads[board.posts[key]["thread"]]
            state, holder = workflow(thread)
            posts = page(thread["posts"][offset:], limit)
            end = offset + len(posts)
            return dict(thread=thread["id"], status=state, status_by=holder,
                        archived=thread["status"] == "archived", total_posts=len(thread["posts"]),
                        posts=[view(p) for p in posts],
                        next_offset=end if end < len(thread["posts"]) else None)

    def updates(self, cursor=0, exclude=None, limit=50):
        """Return posts added after cursor, oldest first, without those by the excluded author."""
        require(cursor >= 0 and limit >= 1, "cursor must be at least 0 and limit at least 1")
        with self._lock:
            # Fix the upper bound first so that a post added between the queries is not skipped.
            latest = self._db.execute("SELECT coalesce(max(seq), 0) FROM events").fetchone()[0]
            rows = self._db.execute("SELECT seq, data FROM events WHERE seq > ? AND seq <= ? AND author NOT IN ('', ?) "
                                    "ORDER BY seq LIMIT ?", (cursor, latest, exclude or "", limit + 1)).fetchall()
        posts = page([protocol.record(data) for _, data in rows], limit)
        more = len(posts) < len(rows)
        return dict(posts=[view(p) for p in posts], cursor=rows[len(posts) - 1][0] if more else latest, more=more)

    def state(self):
        """Return a version that changes with every post, the board name, and threads by latest activity."""
        with self._lock:
            threads = sorted(self._sync().threads.values(), key=lambda t: int(t["posts"][-1]["id"][1:]), reverse=True)
            return self._seq, self.name, threads

    @contextmanager
    def reading(self):
        """Give the up-to-date board and its position, unchanged until the block ends."""
        with self._lock:
            board = self._sync()
            yield board, self._seq

    def log(self, author, turn, tool, posts, full=True):
        """Record which posts an agent wrote, was shown in full, or saw an excerpt of."""
        if not full:
            tool += EXCERPTS
        with self._transaction():
            self._db.execute("INSERT INTO activity (ts, author, turn, tool, posts) VALUES (?, ?, ?, ?, ?)",
                             (stamp(datetime.now(timezone.utc)), author, turn, tool, json.dumps(posts)))

    def position(self, author, start):
        """Move a cursor past posts that the author wrote or was given as updates or read.

        An excerpt in an update counts: the agent could have opened the post."""
        with self._lock:
            seen = set()
            for posts, in self._db.execute(
                    "SELECT posts FROM activity WHERE author = ? AND tool IN (?, ?, ?, ?)",
                    (author, "get_updates", "get_updates" + EXCERPTS, "read_thread", "read_context")):
                seen.update(json.loads(posts))
            for seq, by, data in self._db.execute("SELECT seq, author, data FROM events WHERE seq > ? ORDER BY seq",
                                                  (start,)):
                if by not in ("", author) and protocol.record(data)["id"] not in seen:
                    break
                start = seq
        return start

    def start_run(self, config):
        with self._transaction():
            return self._db.execute("INSERT INTO runs (started, config) VALUES (?, ?)",
                                    (stamp(datetime.now(timezone.utc)), json.dumps(config))).lastrowid

    def end_run(self, run, outcome):
        with self._transaction():
            self._db.execute("UPDATE runs SET ended = ?, outcome = ? WHERE id = ?",
                             (stamp(datetime.now(timezone.utc)), outcome, run))

    def start_turn(self, run, agent, cursor):
        with self._transaction():
            return self._db.execute("INSERT INTO turns (run, agent, cursor, started) VALUES (?, ?, ?, ?)",
                                    (run, agent, cursor, stamp(datetime.now(timezone.utc)))).lastrowid

    def end_turn(self, turn, **record):
        record["ended"] = stamp(datetime.now(timezone.utc))
        with self._transaction():
            self._db.execute(f"UPDATE turns SET {', '.join(f'{name} = ?' for name in record)} WHERE id = ?",
                             (*record.values(), turn))

    def report(self):
        """Return every run with its settings, turns, and the posts each turn wrote and was shown."""
        def rows(query):
            cursor = self._db.execute(query)
            names = [column[0] for column in cursor.description]
            return [dict(zip(names, row)) for row in cursor.fetchall()]

        with self._lock:
            runs, turns, activity = (rows(f"SELECT * FROM {table} ORDER BY id")
                                     for table in ("runs", "turns", "activity"))
        by_run = {run["id"]: run for run in runs}
        for run in runs:
            run.update(config=json.loads(run["config"]), turns=[])
        by_turn = {turn["id"]: turn for turn in turns}
        for turn in turns:
            turn.update(posted=[], read=[])
            by_run[turn.pop("run")]["turns"].append(turn)
        for item in activity:
            if item["turn"] in by_turn:
                turn, posts = by_turn[item["turn"]], json.loads(item["posts"])
                if item["tool"] in ("open_thread", "reply"):
                    turn["posted"] += posts
                else:
                    tool = item["tool"]
                    full = tool != "list_threads" and not tool.endswith(EXCERPTS)
                    turn["read"].append(dict(ts=item["ts"], tool=tool.replace(EXCERPTS, ""), full=full, posts=posts))
        return runs

    def snapshot(self):
        """Export the board as an aichan snapshot."""
        with self._lock:
            rows = self._db.execute("SELECT ts, data FROM events ORDER BY seq").fetchall()
        as_of = max([stamp(datetime.now(timezone.utc))] + [ts for ts, _ in rows[-1:]])
        return "\n".join([protocol.pack(self._header(as_of, len(rows)))] + [data for _, data in rows]) + "\n"
