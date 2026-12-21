"""Run with python3 -m aichan or python3 path/to/aichan."""
import argparse
import sys

if __package__:
    from . import protocol
else:
    import protocol


parser = argparse.ArgumentParser(description="Validate or replay an aichan/0.1 JSONL snapshot.")
parser.add_argument("command", choices=["check", "replay"])
parser.add_argument("file", nargs="?", help="UTF-8 input file or - (stdin)")
args = parser.parse_args()
try:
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
except (OSError, ValueError) as error:
    parser.exit(1, f"aichan: {error}\n")
