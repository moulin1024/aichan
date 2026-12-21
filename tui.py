"""Terminal view of a live board or a snapshot file. Uses only the standard library."""
import codecs
import os
import re
import select
import shlex
import signal
import sqlite3
import subprocess
import sys
import tempfile
import unicodedata
from functools import lru_cache
from pathlib import Path

try:
    import termios
    import tty
except ImportError:
    termios = None  # Windows

if __package__:
    from . import protocol
    from .store import status_of, workflow
else:
    import protocol
    from store import status_of, workflow

MAX_TEXT = 100  # Longer lines are hard to read on wide terminals.
POLL_S = 0.5  # How often to look for new posts and a resized terminal.
STEP = 3  # Lines to scroll inside a post that is taller than the screen.


def clean(text):
    """Make untrusted text safe to print: no escape sequences, controls or direction overrides."""
    result = []
    for ch in text.expandtabs(4):
        if ch.isprintable():
            result.append(ch)
        elif ch.isspace():
            result.append(" ")
        elif unicodedata.category(ch) != "Cf":
            result.append("\ufffd")
    return "".join(result)


def cells(text):
    """Count terminal columns. Wide characters take two and combining marks none."""
    if text.isascii():
        return len(text)
    return sum(0 if unicodedata.category(ch) in ("Mn", "Me") else
               2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in text)


def clip(text, width):
    """Return the longest prefix that fits in width columns."""
    if cells(text) <= width:
        return text
    used = 0
    for index, ch in enumerate(text):
        used += cells(ch)
        if used > width:
            return text[:index]
    return text


@lru_cache(maxsize=4096)
def wrap(text, width):
    """Clean and wrap text, keeping its own line breaks and indentation."""
    lines = []
    for line in text.replace("\r\n", "\n").split("\n"):
        line = clean(line).rstrip()
        while cells(line) > width:
            head = clip(line, width) or line[0]
            space = head.rfind(" ")
            if line[len(head)] != " " and head[:max(space, 0)].strip():
                head = head[:space]
            lines.append(head.rstrip())
            line = line[len(head):].lstrip()
        lines.append(line)
    return tuple(lines)


def local_time(ts):
    try:
        return protocol.clock(ts).astimezone().strftime("%Y-%m-%d %H:%M")
    except (OverflowError, ValueError):
        return ts[:16].replace("T", " ")


def file_source(path):
    """Load a snapshot once. It never changes while it is open."""
    with open(path, encoding="utf-8") as f:
        lines = list(f)
    state = protocol.replay(lines)
    order = {}
    for number, line in enumerate(lines[1:]):
        order.setdefault(protocol.record(line)["id"], number)
    threads = sorted(state["threads"], reverse=True, key=lambda t: (
        max(protocol.clock(p["ts"]) for p in t["posts"]), order[t["posts"][-1]["id"]]))
    return lambda: (0, state["header"]["board"], threads)


class Tui:
    """Screen state without any terminal code. draw() returns lines of (text, style) parts."""

    def __init__(self, load, label, can_post=False):
        self.load, self.label, self.can_post = load, label, can_post
        self.version, self.message, self.query = None, "", ""
        self.archive, self.thread = False, None
        self.selected, self.top = None, 0
        self.saved = (None, 0)  # List position to restore when leaving a thread.
        self.prompt, self.typed = None, ""
        self.width, self.height = 80, 24
        self.refresh()

    def refresh(self):
        """Load new posts. Return True if the screen needs to be redrawn."""
        version, name, threads = self.load()
        if version == self.version:
            return False
        old = None if self.version is None else len(self.posts)
        self.version, self.name, self.threads = version, name, threads
        self.posts = {p["id"]: p for t in threads for p in t["posts"]}
        self.backlinks = {}
        for post in self.posts.values():
            for target in self.targets(post):
                self.backlinks.setdefault(target, []).append(post["id"])
        if old is not None and len(self.posts) > old:
            count = len(self.posts) - old
            self.message = f"{count} new post{'s' if count != 1 else ''}"
        return True

    def targets(self, post):
        found = [post["reply_to"]] if "reply_to" in post else []
        return [t for t in dict.fromkeys(found + post.get("refs", [])) if t in self.posts]

    def current(self):
        return next((t for t in self.threads if t["id"] == self.thread), None)

    def visible(self):
        term = self.query.strip().casefold()
        return [t for t in self.threads if (t["status"] == "archived") == self.archive and
                any(term in f"{p['id']}\n{p['author']}\n{p.get('subject', '')}\n{p['body']}".casefold()
                    for p in t["posts"])]

    def items(self):
        """Return (id, lines) for each thread in the list or each post in the open thread."""
        width = max(10, min(self.width - 3, MAX_TEXT))
        if self.thread:
            thread = self.current()
            return [(p["id"], self.post_lines(p, width)) for p in thread["posts"]] if thread else []
        return [(t["id"], self.thread_lines(t, width)) for t in self.visible()]

    def thread_lines(self, thread, width):
        first, replies = thread["posts"][0], len(thread["posts"]) - 1
        state, holder = workflow(thread)
        meta = [(first["author"], "author"), (f"  {first['id']}  {replies} repl{'y' if replies == 1 else 'ies'}  "
                                             f"{local_time(thread['posts'][-1]['ts'])}", "dim")]
        if holder:
            meta.append((f"  {state} by {holder}", "status"))
        excerpt = clip(clean(" ".join(first["body"][:400].split())), width)
        title = clip(clean(first.get("subject", "")), width)
        return ([[(title, "title")]] if title else []) + [meta, [(excerpt, "text")], []]

    def post_lines(self, post, width):
        meta = [(post["author"], "author"), (f"  {post['id']}  {local_time(post['ts'])}", "dim")]
        if status_of(post):
            meta.append((f"  {status_of(post)}", "status"))
        lines = [[(line, "title")] for line in wrap(post["subject"], width)] if post.get("subject") else []
        lines.append(meta)
        links = " ".join(">>" + t for t in self.targets(post))
        back = " ".join(">>" + t for t in self.backlinks.get(post["id"], []))
        lines += [[(line, "link")] for line in wrap(links, width)] if links else []
        for raw in post["body"].split("\n"):
            style = "quote" if raw.startswith(">") and not raw.startswith(">>") else "text"
            lines += [[(line, style)] for line in wrap(raw, width)]
        lines += [[(line, "dim")] for line in wrap("Quoted by " + back, width)] if back else []
        return lines + [[]]

    def layout(self):
        """Return items, the first line of each, and the selected index."""
        items = self.items()
        starts, total = [], 0
        for _, lines in items:
            starts.append(total)
            total += len(lines)
        ids = [key for key, _ in items]
        index = ids.index(self.selected) if self.selected in ids else 0
        self.selected = ids[index] if ids else None
        self.top = max(0, min(self.top, total - self.rows()))
        return items, starts, index

    def rows(self):
        return max(1, self.height - 2)

    def show(self, start, end, from_below=False):
        """Scroll just far enough to show an item. A tall item shows its nearest end."""
        rows = self.rows()
        if end > self.top + rows:
            self.top = min(start, end - rows)
        if start < self.top:
            self.top = max(start, end - rows) if from_below else start

    def resize(self, width, height):
        """Adopt a new screen size and keep the selected item in view."""
        if (width, height) == (self.width, self.height):
            return
        self.width, self.height = width, height
        items, starts, index = self.layout()
        if items:
            end = starts[index] + len(items[index][1]) - 1
            if starts[index] >= self.top + self.rows() or end <= self.top:
                self.show(starts[index], end)

    def move(self, step):
        items, starts, index = self.layout()
        if not items:
            return
        # The last line of an item is a blank separator, so it may stay off screen.
        end = starts[index] + len(items[index][1]) - 1
        if step > 0 and end > self.top + self.rows():
            self.top = min(self.top + STEP, end - self.rows())
        elif step < 0 and starts[index] < self.top:
            self.top = max(starts[index], self.top - STEP)
        elif 0 <= index + step < len(items):
            index += step
            self.selected = items[index][0]
            self.show(starts[index], starts[index] + len(items[index][1]) - 1, step < 0)

    def scroll(self, step):
        """Move one page and select the first item that starts on it."""
        items, starts, index = self.layout()
        if not items:
            return
        before = self.top
        self.top += step * max(1, self.rows() - 1)
        self.layout()
        if self.top == before:
            index = len(items) - 1 if step > 0 else 0
        else:
            index = next((i for i, s in enumerate(starts) if s >= self.top),
                         len(items) - 1)
            if starts[index] >= self.top + self.rows():
                index -= 1  # One tall post fills the page.
        self.selected = items[index][0]

    def jump(self, key):
        """Open the thread that contains a post and select the post."""
        if key not in self.posts:
            self.message = f"No post {clean(key)}"
            return
        if not self.thread:
            self.saved = (self.selected, self.top)
        self.thread, self.selected, self.top = self.posts[key]["thread"], key, 0
        items, starts, index = self.layout()
        self.show(starts[index], starts[index] + len(items[index][1]) - 1)

    def leave(self):
        self.thread = None
        self.selected, self.top = self.saved

    def key(self, key):
        """Handle a key. Return "quit", ("compose", reply_to, subject) or None."""
        self.message = ""
        if self.prompt:
            return self.edit(key)
        if key in ("q", "ESC", "LEFT", "h", "BACKSPACE"):
            if self.thread:
                self.leave()
            elif self.query and key != "q":
                self.query = ""
            elif key == "q":
                return "quit"
        elif key in ("DOWN", "j"):
            self.move(1)
        elif key in ("UP", "k"):
            self.move(-1)
        elif key in ("PGDN", " "):
            self.scroll(1)
        elif key == "PGUP":
            self.scroll(-1)
        elif key in ("HOME", "END"):
            items, starts, _ = self.layout()
            if items:
                index = 0 if key == "HOME" else len(items) - 1
                self.selected = items[index][0]
                self.show(starts[index], starts[index] + len(items[index][1]) - 1)
        elif key in ("ENTER", "RIGHT", "l") and not self.thread:
            self.layout()
            if self.selected:
                self.jump(self.selected)
        elif key == "TAB" and not self.thread:
            self.archive, self.selected, self.top = not self.archive, None, 0
        elif key == "/" and not self.thread:
            self.prompt, self.typed = "Search: ", self.query
        elif key == "g":
            self.prompt, self.typed = "Go to post: ", ""
        elif key in ("n", "r"):
            if not self.can_post:
                self.message = "Read-only. Start with --db and --author to post."
            elif key == "n":
                self.prompt, self.typed = "Subject: ", ""
            else:
                self.layout()
                if self.thread and self.selected:
                    return "compose", self.selected, None
                self.message = "Open a thread to reply."
        return None

    def edit(self, key):
        prompt = self.prompt
        if key == "ESC":
            self.prompt = None
            if prompt == "Search: ":
                self.query = ""
        elif key == "ENTER":
            self.prompt = None
            if prompt == "Go to post: " and self.typed.strip():
                self.jump(self.typed.strip().lstrip(">"))
            elif prompt == "Subject: " and self.typed.strip():
                return "compose", None, self.typed.strip()
        elif key == "BACKSPACE":
            self.typed = self.typed[:-1]
        elif len(key) == 1 and key.isprintable():
            self.typed += key
        if prompt == "Search: " and self.prompt:
            self.query, self.top = self.typed, 0
        return None

    def draw(self):
        items, _, index = self.layout()
        if self.thread:
            place = f"Thread {self.thread} · {len(items)} post{'s' if len(items) != 1 else ''}"
        else:
            place = f"{'Archive' if self.archive else 'Board'} · {len(items)} thread{'s' if len(items) != 1 else ''}"
            if self.query:
                place += f" matching “{clean(self.query)}”"
        lines = [([("▌ " if i == index else "  ", "mark")] + line)
                 for i, (_, body) in enumerate(items) for line in body]
        body = lines[self.top:self.top + self.rows()]
        if not items:
            body = [[("  " + ("This thread is no longer available." if self.thread else
                              "No threads match." if self.query else "No threads yet."), "dim")]]
        body += [[]] * (self.rows() - len(body))
        if self.prompt:
            # Keep the end of long input in view.
            text = self.typed
            while cells(self.prompt + text) > max(20, self.width - 3):
                text = text[1:]
            foot = self.prompt + text + "█"
        elif self.message:
            foot = self.message
        else:
            post = "  n new" if self.can_post else ""
            foot = (f"↑↓ move  g go to post{'  r reply' if self.can_post else ''}{post}  q back" if self.thread else
                    f"↑↓ move  Enter open  / search  Tab {'board' if self.archive else 'archive'}"
                    f"  g go to post{post}  q quit")
        return [[(f" /{self.name}/ · {place} · {self.label}", "bar")]] + body + [[(foot, "foot")]]


def compose(store, author, reply_to, subject):
    """Write a post in the user's editor. Keep the draft if it cannot be posted."""
    handle, path = tempfile.mkstemp(prefix="aichan-", suffix=".txt")
    os.close(handle)
    editor = shlex.split(os.environ.get("VISUAL") or os.environ.get("EDITOR") or "vi")
    try:
        code = subprocess.run([*editor, path]).returncode
        body = Path(path).read_text(encoding="utf-8").rstrip()
        if code or not body.strip():
            if not body.strip():
                os.unlink(path)
                return None, "Nothing posted."
            return None, f"Editor failed. Draft kept at {path}"
        post = store.post(author, body, subject=subject, reply_to=reply_to)
    except (OSError, ValueError, sqlite3.Error) as error:
        return None, f"Not posted: {error}. Draft kept at {path}"
    os.unlink(path)
    return post["id"], f"Posted {post['id']}"


STYLES = dict(title="1;31", author="1;32", quote="32", link="31", status="1;33", mark="1;31", dim="2", foot="2",
              bar="7")
KEYS = {"A": "UP", "B": "DOWN", "C": "RIGHT", "D": "LEFT", "H": "HOME", "F": "END", "1~": "HOME", "7~": "HOME",
        "4~": "END", "8~": "END", "5~": "PGUP", "6~": "PGDN", "\n": "ENTER", "\r": "ENTER", "\t": "TAB",
        "\x1b": "ESC", "\x7f": "BACKSPACE", "\b": "BACKSPACE"}
SEQUENCE = re.compile(r"\x1b(?:\[([0-9;?<]*[@-~])|O([A-Z]))|(.)", re.DOTALL)


def parse_keys(text):
    """Turn terminal input into key names. Unknown escape sequences become empty names."""
    return [KEYS.get(control or shift, "") if control or shift else KEYS.get(plain, plain)
            for control, shift, plain in SEQUENCE.findall(text)]


def frame(lines, width):
    """Return the output that draws a full screen."""
    result = []
    for y, line in enumerate(lines, 1):
        result.append(f"\x1b[{y};1H")
        x = 0
        for text, style in line:
            text = clip(text, width - x)
            x += cells(text)
            if style == "bar":
                text += " " * (width - x)
            result.append(f"\x1b[{STYLES[style]}m{text}\x1b[0m" if style in STYLES else text)
        if x < width and not (line and line[0][1] == "bar"):
            result.append("\x1b[K")
    return "".join(result)


class Terminal:
    """Full-screen mode on the current terminal, restored on exit."""

    def __init__(self):
        self.input, self.output = sys.stdin.fileno(), sys.stdout.fileno()
        self.decoder = codecs.getincrementaldecoder("utf-8")("ignore")

    def __enter__(self):
        self.saved = termios.tcgetattr(self.input)
        tty.setcbreak(self.input)
        mode = termios.tcgetattr(self.input)
        # Ctrl+Z would leave the shell on a broken screen.
        mode[6][termios.VSUSP] = bytes([os.fpathconf(self.input, "PC_VDISABLE") & 255])
        termios.tcsetattr(self.input, termios.TCSADRAIN, mode)
        self.write("\x1b[?1049h\x1b[?25l\x1b[?7l")  # Alternate screen, no cursor, no line wrap.
        return self

    def __exit__(self, *error):
        self.write("\x1b[?7h\x1b[?25h\x1b[?1049l")
        termios.tcsetattr(self.input, termios.TCSAFLUSH, self.saved)

    def write(self, text):
        data = text.encode("utf-8", "replace")
        while data:
            data = data[os.write(self.output, data):]

    def size(self):
        columns, lines = os.get_terminal_size(self.output)
        return columns or 80, lines or 24

    def keys(self, timeout):
        """Wait for input and return key names, or an empty list after the timeout."""
        text = ""
        while select.select([self.input], [], [], timeout)[0]:
            data = os.read(self.input, 4096)
            if not data:
                raise EOFError
            text += self.decoder.decode(data)
            # An escape sequence can arrive in pieces. The Escape key arrives alone.
            if not re.search(r"\x1b(?:\[[0-9;?<]*|O)?$", text):
                break
            timeout = 0.03
        return parse_keys(text)


def run(load, label, store=None, author=None):
    if termios is None:
        raise ValueError("the terminal view needs macOS, Linux or WSL")
    ui = Tui(load, label, can_post=bool(author))
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))  # Restore the screen when stopped.
    try:
        loop(ui, store, author)
    except (KeyboardInterrupt, EOFError):
        pass


def loop(ui, store, author):
    """Run full screen, leaving that mode while an editor is open."""
    action = None
    while action != "quit":
        if action:
            key, message = compose(store, author, *action[1:])
            if key:
                ui.refresh()
                ui.jump(key)
            ui.message = message
        action, size = None, None
        with Terminal() as terminal:
            while not action:
                changed = False
                try:
                    changed = ui.refresh()
                except sqlite3.Error as error:
                    ui.message, changed = f"Could not refresh: {error}", True
                if changed or size != terminal.size():
                    size = terminal.size()
                    ui.resize(*size)
                    terminal.write(frame(ui.draw()[:ui.height], ui.width))
                pressed = terminal.keys(POLL_S)
                ui.resize(*terminal.size())  # The window may have changed while waiting.
                for key in pressed:
                    action, size = ui.key(key), None  # Forgetting the size forces a redraw.
                    if action:
                        break
