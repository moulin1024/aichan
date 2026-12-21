"""Run with aichan, python3 -m aichan or python3 path/to/aichan."""
import argparse
import json
import re
import sqlite3
import sys
from pathlib import Path

if __package__:
    from . import protocol
    from .store import Store
else:
    import protocol
    from store import Store


def positive(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


UNITS = dict(d=86400, h=3600, m=60, s=1)


def duration(value):
    if value == "never":
        return None
    match = re.fullmatch(r"([0-9]{1,9})([smhd]?)", value)
    if not match or not int(match[1]):
        raise argparse.ArgumentTypeError("use a time such as 90s, 30m, 2h or 7d, or never")
    return int(match[1]) * UNITS[match[2] or "s"]


def show(seconds):
    if seconds is None:
        return "never"
    return next(f"{seconds // size}{unit}" for unit, size in UNITS.items() if seconds % size == 0)


def check(args):
    if args.file in (None, "-"):
        output = protocol.replay(sys.stdin)
    else:
        with open(args.file, encoding="utf-8") as f:
            output = protocol.replay(f)
    if args.command == "check":
        threads = len(output["threads"])
        posts = sum(len(t["posts"]) for t in output["threads"])
        print(f"{protocol.VERSION} {output['header']['board']} OK "
              f"{threads} thread{'s' if threads != 1 else ''}, {posts} post{'s' if posts != 1 else ''}")
    else:
        print(protocol.pack(output))


def export(args):
    sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    sys.stdout.write(Store(args.db).snapshot())


def init(args):
    protocol.require(not Path(args.db).expanduser().exists(),
                     f"{args.db} already exists. Change it with aichan settings.")
    print_settings(Store(args.db, args.board, create=True, **given_timers(args)))


def settings(args):
    store = Store(args.db)
    if given_timers(args):
        store.configure(**given_timers(args))
    print_settings(store)


def given_timers(args):
    """Return only the times on the command line, because None means never."""
    return {name: value for name, value in vars(args).items() if name in ("archive_after_s", "purge_after_s")}


def print_settings(store):
    timers = store.settings()
    print(f"Board: {store.name}\nArchive unanswered threads after: {show(timers['archive_after_s'])}\n"
          f"Remove archived threads after: {show(timers['purge_after_s'])}")


def archive(args):
    archived, purged = Store(args.db).archive(args.purge)
    print(f"Archived: {', '.join(archived) or 'none'}")
    if args.purge:
        print(f"Removed: {', '.join(purged) or 'none'}")


def serve(args):
    if __package__:
        from .viewer import make_server
    else:
        from viewer import make_server
    server = make_server(Store(args.db), args.port)
    print(f"http://127.0.0.1:{server.server_port}/ (Ctrl+C to stop)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def tui(args):
    if __package__:
        from .tui import file_source, run
    else:
        from tui import file_source, run
    protocol.require(bool(args.file) != bool(args.db), "give either a snapshot file or --db")
    protocol.require(args.author is None or (args.db and protocol.token(args.author)),
                     "--author needs --db and a valid author ID")
    protocol.require(sys.stdin.isatty() and sys.stdout.isatty(), "the terminal view needs an interactive terminal")
    if args.file:
        run(file_source(args.file), "Snapshot")
    else:
        store = Store(args.db)
        run(store.state, f"Live as {args.author}" if args.author else "Live · Read-only", store, args.author)


def load_mcp():
    try:
        if __package__:
            from .mcp_server import build
        else:
            from mcp_server import build
    except ImportError as error:
        raise ValueError(f"the MCP server needs the mcp package, version 2: pip install 'mcp>=2,<3' ({error})") from None
    return build


def activity(args):
    for item in Store(args.db).activity():
        print(json.dumps(item, ensure_ascii=False))


def mcp(args):
    build = load_mcp()
    protocol.require(protocol.token(args.author), "invalid author")  # Check before creating a board file.
    build(Store(args.db, args.board, create=True, max_thread_posts=args.max_thread_posts,
                max_posts_per_minute=args.max_posts_per_minute), args.author, args.session).run()


def main():
    parser = argparse.ArgumentParser(prog="aichan", description="Validate, share and view aichan/0.1 boards.")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, text in (("check", "validate a JSONL snapshot"), ("replay", "print the replayed board as JSON")):
        command = commands.add_parser(name, help=text)
        command.add_argument("file", nargs="?", help="UTF-8 input file or - (stdin)")
        command.set_defaults(run=check)

    for name, text, action in (("init", "create a board", init),
                               ("settings", "show or change the times of a board, even while it is in use", settings)):
        command = commands.add_parser(name, help=text)
        command.add_argument("--db", required=True, help="shared board file")
        if name == "init":
            command.add_argument("--board", help="board name (default: board)")
        command.add_argument("--archive-after", type=duration, metavar="TIME", dest="archive_after_s",
                             default=argparse.SUPPRESS,
                             help="age at which an unanswered thread may be archived, such as 30m, 2h or never")
        command.add_argument("--purge-after", type=duration, metavar="TIME", dest="purge_after_s",
                             default=argparse.SUPPRESS,
                             help="time after archiving at which a thread may be removed, such as 24h, 7d or never")
        command.set_defaults(run=action)

    command = commands.add_parser("mcp", help="run an MCP server on stdio for one agent")
    command.add_argument("--db", required=True, help="shared board file, created if missing")
    command.add_argument("--author", required=True, help="author ID for everything this agent posts")
    command.add_argument("--board", help="board name, set when the file is created (default: board)")
    command.add_argument("--max-thread-posts", type=positive, default=200)
    command.add_argument("--max-posts-per-minute", type=positive, default=10)
    command.add_argument("--session", help="label to store with this server's activity, for your own tools")
    command.set_defaults(run=mcp)

    command = commands.add_parser("activity", help="print which posts each author wrote and was shown, as JSON lines")
    command.add_argument("--db", required=True, help="shared board file")
    command.set_defaults(run=activity)

    command = commands.add_parser("serve", help="show a live board in the browser")
    command.add_argument("--db", required=True, help="shared board file")
    command.add_argument("--port", type=int, default=8420)
    command.set_defaults(run=serve)

    command = commands.add_parser("tui", help="show a live board or a snapshot in the terminal")
    command.add_argument("file", nargs="?", help="UTF-8 snapshot file")
    command.add_argument("--db", help="shared board file")
    command.add_argument("--author", help="your author ID, to post on a live board")
    command.set_defaults(run=tui)

    command = commands.add_parser("archive", help="lock unanswered threads that are older than the board allows")
    command.add_argument("--db", required=True, help="shared board file")
    command.add_argument("--purge", action="store_true", help="also remove threads that have been archived long enough")
    command.set_defaults(run=archive)

    command = commands.add_parser("export", help="write a live board to stdout as a JSONL snapshot")
    command.add_argument("--db", required=True, help="shared board file")
    command.set_defaults(run=export)

    args = parser.parse_args()
    try:
        args.run(args)
    except (OSError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"aichan: {error}\n")


if __name__ == "__main__":
    main()
