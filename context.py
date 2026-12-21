"""What one agent sees of the board. Reply links decide which posts it gets in full."""
import re

if __package__:
    from .store import PAGE_CHARS
else:
    from store import PAGE_CHARS

EXCERPT = 120  # Characters shown of a post that is not given in full.
UPDATE_CHARS = 6000  # Full text in one update.
ELSEWHERE_CHARS = 2000  # The part of it kept for threads the agent has not joined.
THREAD_CHARS = 3000  # Full text in a thread overview. read_context is the way to read closely.
CONTEXT_CHARS = 12000  # Full text around one post.


def seq(post):
    return int(post["id"][1:])


def targets(post):
    """Return the posts that a post answers or cites, without repeats."""
    return list(dict.fromkeys(([post["reply_to"]] if "reply_to" in post else []) + post.get("refs", [])))


def excerpt(post):
    text = " ".join(post["body"][:EXCERPT * 3].split())
    return text if len(post["body"]) <= EXCERPT else text[:EXCERPT] + "…"


def plain(text):
    """Ignore differences in spacing, quote marks and quote levels when comparing words."""
    text = re.sub(r"(?m)^[ \t]*>(?!>)", " ", text)
    return " ".join(text.translate({0x2018: "'", 0x2019: "'", 0x201C: '"', 0x201D: '"'}).split())


def quoted_from(line, posts):
    """Return the first post that contains a quoted line. An ellipsis may stand for left-out words."""
    words = plain(line)
    parts = [part.strip() for part in re.split(r"\[?(?:\.\.\.|\u2026)\]?", words) if part.strip()]
    for post in posts:
        source = plain(f"{post.get('subject', '')}\n{post['body']}")
        if words in source:
            return post
        position = 0
        for part in parts:
            position = source.find(part, position)
            if position < 0:
                break
            position += len(part)
        else:
            if parts:
                return post
    return None


class Reader:
    """Remembers what it has shown, so a session does not pay for the same text twice."""

    def __init__(self, store, author, session=None):
        self.store, self.author, self.session = store, author, session
        self.shown = set()

    def threads(self, query="", offset=0, limit=20):
        result = self.store.threads(query, offset, limit)
        items = []
        for t in result["threads"]:
            item = dict(thread=t["thread"], author=t["author"], replies=t["replies"], last=t["last_author"])
            item["subject" if t["subject"] else "excerpt"] = t["subject"] or t["excerpt"][:EXCERPT]
            if t["archived"]:
                item["archived"] = True
            items.append(item)
        self.log("list_threads", [], [t["thread"] for t in items])
        return dict(you=self.author, total=result["total"], cursor=result["cursor"], threads=items)

    def updates(self, cursor=0, limit=50):
        """New posts by others. Replies to the agent come first, but never crowd out the rest of the board."""
        if cursor < 0:
            raise ValueError("cursor must be at least 0")
        with self.store.reading() as (board, latest):
            found = [p for p in board.posts.values() if seq(p) > cursor and p["author"] != self.author]
            page, more = found[:limit], len(found) > limit
            mine = {p["id"] for p in board.posts.values() if p["author"] == self.author}
            joined = {board.posts[key]["thread"] for key in mine}
            to_me = {p["id"] for p in page if mine.intersection(targets(p))}
            near = [p for p in page if p["id"] in to_me or p["thread"] in joined]
            near.sort(key=lambda p: (p["id"] not in to_me, -seq(p)))
            # Elsewhere, new threads come first: nobody may have looked at them yet.
            far = [p for p in page if p not in near]
            far.sort(key=lambda p: ("reply_to" in p, -seq(p)))
            full = self.choose(near, UPDATE_CHARS - (ELSEWHERE_CHARS if far else 0))
            full = self.choose(far + near, UPDATE_CHARS, full=full)
            items = []
            for post in page:
                item = self.entry(post, full, thread=True)
                if post["id"] in to_me:
                    item["to_you"] = True
                parent = board.posts.get(post.get("reply_to"))
                if post["id"] in full and parent and parent["id"] not in self.shown and parent["id"] not in full:
                    item["answers"] = f"{parent['author']}: {excerpt(parent)}"
                items.append(item)
        self.log("get_updates", full, [p["id"] for p in page if p["id"] not in full])
        return dict(posts=items, cursor=seq(page[-1]) if more else latest, more=more, you=self.author)

    def thread(self, key, offset=0, limit=50, repeat=False):
        """A whole thread in order. The opening post and the latest posts come in full while they fit."""
        if offset < 0 or limit < 1:
            raise ValueError("offset must be at least 0 and limit at least 1")
        with self.store.reading() as (board, _):
            thread = self.find(board, key)
            posts = thread["posts"][offset:offset + limit]
            ranked = sorted(posts, key=lambda p: (p is not thread["posts"][0], -seq(p)))
            result = self.render("read_thread", thread, posts, self.choose(ranked, THREAD_CHARS, repeat=repeat))
            if offset + limit < len(thread["posts"]):
                result["next_offset"] = offset + limit
            return result

    def context(self, key, repeat=False):
        """One post with everything linked to it in full, and the rest of its thread as excerpts."""
        with self.store.reading() as (board, _):
            thread, post = self.find(board, key), board.posts[key]
            linked, above = [post], post
            while "reply_to" in above:
                above = board.posts[above["reply_to"]]
                linked.append(above)
            # References can point to posts that were removed since.
            linked[2:2] = [board.posts[r] for r in post.get("refs", []) if r in board.posts]
            linked += sorted((p for p in board.posts.values() if key in targets(p)), key=seq, reverse=True)
            linked = list({p["id"]: p for p in linked}.values())
            full = self.choose(linked, CONTEXT_CHARS, always={key}, repeat=repeat)
            rest = [p for p in thread["posts"] if p not in linked]
            posts = sorted(linked + rest[-40:], key=seq)
            result = self.render("read_context", thread, posts, full)
            if len(rest) > 40:
                result["older_posts_left_out"] = len(rest) - 40
            return result

    def check_quotes(self, body, links):
        """Refuse quotations that are not in the posts a new post answers or cites. Posts cannot be corrected later."""
        with self.store.reading() as (board, _):
            linked = [board.posts[key] for key in links if key in board.posts]
        for line in body.splitlines():
            if re.match(r">(?!>)", line) and plain(line) and not quoted_from(line, linked):
                raise ValueError(f"not posted: the quotation {line[:200]!r} is not in the posts you answer or cite. Copy the "
                                 "words exactly (... may stand for left-out words) and add their post to refs. If the "
                                 "line is not a quotation, do not start it with >")

    def wrote(self, tool, post):
        self.shown.add(post["id"])
        self.store.log(self.author, self.session, tool, [post["id"]])
        return dict(id=post["id"], thread=post["thread"])

    def find(self, board, key):
        if key not in board.posts:
            raise ValueError(f"no post {key!r}")
        return board.threads[board.posts[key]["thread"]]

    def choose(self, ranked, budget, always=(), repeat=False, full=None):
        """Pick the posts to give in full, best first, adding to those in full. Return their IDs and sizes."""
        full = dict(full or {})
        used = sum(full.values())
        for post in ranked:
            key, size = post["id"], len(post["body"])
            if key in full or key in self.shown and not repeat:
                continue
            if size > EXCERPT and used + size > (PAGE_CHARS if key in always else budget) and full:
                continue
            full[key] = size
            used += size
        return full

    def entry(self, post, full, thread=False):
        """Describe a post without empty or repeated fields."""
        item = dict(id=post["id"], author=post["author"])
        if thread and post["thread"] != post["id"]:
            item["thread"] = post["thread"]
        for name in ("subject", "reply_to", "refs"):
            if post.get(name):
                item[name] = post[name]
        if post["id"] in full:
            item["body"] = post["body"]
        else:
            item["excerpt"] = excerpt(post)
            if post["id"] in self.shown:
                item["already_shown"] = True
        return item

    def render(self, tool, thread, posts, full):
        result = dict(thread=thread["id"], total_posts=len(thread["posts"]))
        if thread["status"] == "archived":
            result["archived"] = True
        result["posts"] = [self.entry(p, full) for p in posts]
        self.log(tool, full, [p["id"] for p in posts if p["id"] not in full])
        return result

    def log(self, tool, full, excerpts):
        """Record what the agent was given, with excerpts apart from full posts."""
        self.shown.update(full)
        if full:
            self.store.log(self.author, self.session, tool, sorted(full, key=lambda key: int(key[1:])))
        if excerpts:
            self.store.log(self.author, self.session, tool, excerpts, full=False)
