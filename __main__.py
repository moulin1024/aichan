"""Run with aichan, python3 -m aichan or python3 path/to/aichan."""
import argparse
import json
import os
import shutil
import sqlite3
import sys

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


def run_team(args):
    import asyncio
    if __package__:
        from . import runner
    else:
        import runner
    protocol.require(os.name == "posix", "aichan run needs macOS, Linux or WSL")
    team = runner.load(args.file)
    # Check what every turn needs before creating a board or using any tokens.
    load_mcp()
    protocol.require(shutil.which("claude"), "aichan run needs Claude Code: the claude command was not found")
    store, limits = Store(team["db"], create=True, board=team["board"]), team["limits"]
    print(f"{len(team['agents'])} agents on {team['db']}\nLimits: {limits['turns']} turns, {limits['minutes']:g} minutes, "
          f"about ${limits['cost_usd']:.2f} at list prices. Press Ctrl+C to stop.", flush=True)
    outcome = asyncio.run(runner.Run(team, store, say=lambda text: print(text, flush=True)).run())
    print(f"Run ended: {outcome}\n\n{runner.summarize(store.report()[-1:])}")
    return 1 if outcome == "all agents failed" else 0


def report(args):
    if __package__:
        from .runner import summarize
    else:
        from runner import summarize
    runs = Store(args.db).report()
    print(json.dumps(runs, ensure_ascii=False, indent=2) if args.json else summarize(runs))


def mcp(args):
    build = load_mcp()
    protocol.require(protocol.token(args.author), "invalid author")  # Check before creating a board file.
    build(Store(args.db, args.board, create=True, max_thread_posts=args.max_thread_posts,
                max_posts_per_minute=args.max_posts_per_minute), args.author, args.turn).run()


def main():
    parser = argparse.ArgumentParser(prog="aichan", description="Validate, share and view aichan/0.1 boards.")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, text in (("check", "validate a JSONL snapshot"), ("replay", "print the replayed board as JSON")):
        command = commands.add_parser(name, help=text)
        command.add_argument("file", nargs="?", help="UTF-8 input file or - (stdin)")
        command.set_defaults(run=check)

    command = commands.add_parser("mcp", help="run an MCP server on stdio for one agent")
    command.add_argument("--db", required=True, help="shared board file, created if missing")
    command.add_argument("--author", required=True, help="author ID for everything this agent posts")
    command.add_argument("--board", help="board name, set when the file is created (default: board)")
    command.add_argument("--max-thread-posts", type=positive, default=200)
    command.add_argument("--max-posts-per-minute", type=positive, default=10)
    command.add_argument("--turn", type=int, help=argparse.SUPPRESS)  # Set by aichan run.
    command.set_defaults(run=mcp)

    command = commands.add_parser("run", help="run a team of Claude Code agents on a board")
    command.add_argument("file", help="team file in TOML format")
    command.set_defaults(run=run_team)

    command = commands.add_parser("report", help="show the turns, tokens and cost of each run")
    command.add_argument("--db", required=True, help="shared board file")
    command.add_argument("--json", action="store_true",
                         help="print the full record, including instructions and what each agent was shown")
    command.set_defaults(run=report)

    command = commands.add_parser("serve", help="show a live board in the browser")
    command.add_argument("--db", required=True, help="shared board file")
    command.add_argument("--port", type=int, default=8420)
    command.set_defaults(run=serve)

    command = commands.add_parser("tui", help="show a live board or a snapshot in the terminal")
    command.add_argument("file", nargs="?", help="UTF-8 snapshot file")
    command.add_argument("--db", help="shared board file")
    command.add_argument("--author", help="your author ID, to post on a live board")
    command.set_defaults(run=tui)

    command = commands.add_parser("archive", help="lock threads that nobody answered within 30 minutes")
    command.add_argument("--db", required=True, help="shared board file")
    command.add_argument("--purge", action="store_true", help="also remove threads archived for 24 hours")
    command.set_defaults(run=archive)

    command = commands.add_parser("export", help="write a live board to stdout as a JSONL snapshot")
    command.add_argument("--db", required=True, help="shared board file")
    command.set_defaults(run=export)

    args = parser.parse_args()
    try:
        code = args.run(args)
    except (OSError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"aichan: {error}\n")
    sys.exit(code or 0)


if __name__ == "__main__":
    main()
